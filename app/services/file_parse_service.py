"""上传文件即时解析服务。

上传接口收到文件后立即返回，由本服务在后台完成解析并写入 upload_files 表：
- 图片/文档/pdf/表格 → MinerU（提交 + 轮询，逻辑迁移自原 tools/mineru_tools.py）
- 音频 → OpenAI 兼容 /v1/chat/completions（音频 base64 data URI 传入，默认 Qwen3-ASR-1.7B）
- 纯文本 → 直接解码
- .doc / .xls / .ppt 旧版 Office → 先经宿主 LibreOffice 升级为新格式
  （.docx/.xlsx/.pptx）再走 MinerU；LibreOffice 不可用或转换失败时回退
  旧口径：原件落工作区 uploads_raw/，由 ReadDoc/ReadXls 工具读取
- 其余 → 只入库不解析（不注入提示词）

成功与失败都写 parsed_content：失败/超时写入提示文案，
问答注入时 agent 能诚实告知用户该文件解析失败。
"""
import asyncio
import base64
import logging
import uuid
from pathlib import Path
from typing import Optional

import httpx

from app.config import (
    MINERU_API_KEY,
    MINERU_BASE_URL,
    UPLOAD_PARSE_CONCURRENCY,
    UPLOAD_MAX_INFLIGHT,
    UPLOAD_PARSE_TIMEOUT,
)

logger = logging.getLogger(__name__)

# 后台解析并发信号量：模块级单例，超出上限的任务排队等待
_PARSE_SEMAPHORE = asyncio.Semaphore(UPLOAD_PARSE_CONCURRENCY)


class UploadAdmission:
    """事件循环内无 await 的接纳计数；读取正文前拒绝超量请求。"""

    def __init__(self, capacity: int):
        if capacity < 1:
            raise ValueError("上传接纳容量必须大于 0")
        self.capacity = capacity
        self.active = 0

    def acquire(self):
        from fastapi import HTTPException
        if self.active >= self.capacity:
            raise HTTPException(status_code=429, detail="文件解析繁忙，请稍后重试", headers={"Retry-After": "5"})
        self.active += 1
        return _UploadLease(self)


class _UploadLease:
    def __init__(self, owner):
        self.owner = owner
        self.released = False

    def release(self):
        if not self.released:
            self.released = True
            self.owner.active -= 1


_UPLOAD_ADMISSION = UploadAdmission(UPLOAD_MAX_INFLIGHT)
_PARSE_TASKS: set[asyncio.Task] = set()


def acquire_upload_slot():
    return _UPLOAD_ADMISSION.acquire()

# 音频扩展名（media_type 可能缺失或不规范，扩展名兜底）
_AUDIO_EXTENSIONS = {".m4a", ".mp3", ".wav", ".webm", ".aac", ".ogg", ".flac", ".wma"}

# 纯文本代码/配置扩展名：直接按文本解码，不走 MinerU
_TEXT_CODE_EXTENSIONS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".vue", ".css", ".scss", ".less",
    ".html", ".htm", ".java", ".go", ".rs", ".c", ".cpp", ".h", ".hpp",
    ".sql", ".sh", ".bat", ".ps1", ".json", ".xml", ".yml", ".yaml",
    ".toml", ".ini", ".conf",
}

# 扩展名 → data URI 的 mime（chat 接口按 base64 data URI 传音频）
_AUDIO_MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".wma": "audio/x-ms-wma",
}

# MinerU 支持的文档/图片扩展名（与原 tools/mineru_tools.SUPPORTED_EXTENSIONS 一致）
_MINERU_EXTENSIONS = {
    ".pdf", ".doc", ".docx",
    ".xls", ".xlsx",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pptx",
}

_MINERU_POLL_INTERVAL = 2  # 秒
_MINERU_POLL_MAX_RETRIES = 2  # 单次结果查询断连后最多重试两次，不重新提交任务

# 统一超时/失败文案（诚实入库，问答时注入给 agent）
_MINERU_TIMEOUT_MSG = "解析超时，MinerU服务暂时无法解析该文件"
_ASR_TIMEOUT_MSG = "解析超时，音频解析服务暂时无法解析该文件"


# 旧版 Office 二进制格式 → 升级目标格式（宿主 LibreOffice 转换后走 MinerU）
_LEGACY_UPGRADE = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}


def classify_parse_type(media_type: str, filename: str) -> str:
    """按 media_type（优先）与扩展名（兜底）判定解析方式。

    Returns:
        "mineru" | "asr" | "plain_text" | "legacy" | "none"
    """
    ext = Path(filename or "").suffix.lower()
    # 旧版 Office 二进制格式：先经 LibreOffice 升级为新格式再走 MinerU；
    # 升级失败时回退 ReadDoc / ReadXls 读取原件（见 _parse_and_store）。
    if ext in _LEGACY_UPGRADE:
        return "legacy"
    if (media_type or "").startswith("audio/") or ext in _AUDIO_EXTENSIONS:
        return "asr"
    if (media_type or "").startswith("image/"):
        return "mineru"
    if (
        ext in _TEXT_CODE_EXTENSIONS
        or ext in {".txt", ".md", ".csv"}
        or (media_type or "").startswith("text/")
        or (media_type or "") in {"application/json", "application/xml"}
    ):
        return "plain_text"
    if ext in _MINERU_EXTENSIONS:
        return "mineru"
    # 常见文档类型按 media_type 兜底（扩展名缺失时）
    doc_media_types = {
        "application/pdf",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    if (media_type or "") in doc_media_types:
        return "mineru"
    return "none"


async def parse_document_with_mineru(content: bytes, filename: str) -> str:
    """调 MinerU 解析文档 bytes，返回 Markdown；失败/超时返回提示文案。

    提交 POST {base}/tasks（multipart，鉴权头 x-api-key），
    轮询 GET {base}/tasks/{id}/result，总超时 UPLOAD_PARSE_TIMEOUT 秒。
    """
    if not MINERU_API_KEY or not MINERU_BASE_URL:
        return "解析失败，MinerU服务未配置（缺少 MINERU_API_KEY / MINERU_BASE_URL）"

    headers = {"x-api-key": MINERU_API_KEY}
    base = MINERU_BASE_URL.rstrip("/")

    try:
        # 1) 提交任务
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{base}/tasks",
                headers=headers,
                files={"file": (filename, content)},
                data={"output_formats": "md"},
            )
            if resp.status_code != 201:
                logger.warning(
                    "[upload-parse] MinerU 提交失败 HTTP %s body=%s (%s)",
                    resp.status_code, resp.text[:500], filename,
                )
                try:
                    detail = (resp.json() or {}).get("detail", "")
                except Exception:
                    detail = ""
                suffix = f"：{detail}" if detail else ""
                return f"解析失败，MinerU服务暂时无法解析该文件（HTTP {resp.status_code}{suffix}）"
            task_id = resp.json().get("id")
            if not task_id:
                return "解析失败，MinerU服务暂时无法解析该文件（提交响应缺少 task id）"
            logger.info(f"[upload-parse] MinerU 任务已提交: {task_id} ({filename})")

        # 2) 轮询结果（总超时 UPLOAD_PARSE_TIMEOUT 秒）
        elapsed = 0
        async with httpx.AsyncClient(timeout=30.0) as client:
            while elapsed < UPLOAD_PARSE_TIMEOUT:
                for attempt in range(_MINERU_POLL_MAX_RETRIES + 1):
                    try:
                        r = await client.get(
                            f"{base}/tasks/{task_id}/result", headers=headers
                        )
                        break
                    except httpx.TransportError:
                        if attempt >= _MINERU_POLL_MAX_RETRIES:
                            raise
                        logger.warning(
                            "[upload-parse] MinerU 查询结果连接中断，重试原任务 "
                            "task_id=%s retry=%s/%s",
                            task_id, attempt + 1, _MINERU_POLL_MAX_RETRIES,
                        )
                        await asyncio.sleep(_MINERU_POLL_INTERVAL)
                        elapsed += _MINERU_POLL_INTERVAL
                        if elapsed >= UPLOAD_PARSE_TIMEOUT:
                            return _MINERU_TIMEOUT_MSG
                if r.status_code != 200:
                    logger.warning(
                        "[upload-parse] MinerU 查询失败 HTTP %s body=%s task=%s",
                        r.status_code, r.text[:500], task_id,
                    )
                    return f"解析失败，MinerU服务暂时无法解析该文件（HTTP {r.status_code}）"
                data = r.json()
                status = data.get("status")
                if status == "completed":
                    md = (data.get("result") or {}).get("md_content")
                    if not md:
                        logger.warning(
                            "[upload-parse] MinerU 解析完成但内容为空 data=%s task=%s",
                            str(data)[:500], task_id,
                        )
                        return "解析失败，MinerU 解析完成但内容为空"
                    return md
                if status == "failed":
                    err = data.get("error_message", "未知错误")
                    return f"解析失败，MinerU任务失败：{err}"
                # pending / running → 继续等
                await asyncio.sleep(_MINERU_POLL_INTERVAL)
                elapsed += _MINERU_POLL_INTERVAL

        return _MINERU_TIMEOUT_MSG
    except Exception as e:
        logger.exception("[upload-parse] MinerU 解析异常")
        return f"解析失败，MinerU服务暂时无法解析该文件（{e}）"


async def transcribe_audio(content: bytes, filename: str, file_id: int | None = None) -> str:
    """调音频转写模型（OpenAI 兼容 /v1/chat/completions），返回转写文本。

    接口与其他文本模型一致（chat completions 形态）：音频以 base64
    data URI 放在 messages[0].content 的 audio_url 分片。模型配置来自
    model_config.yml 的 models.audio_transcriber（默认 Qwen3-ASR-1.7B）。
    请求头带全局流水号 app_serial_number = OIA-AGENTSCOPE-UPLOAD-{file_id}
    （与业务对话 LLM 的 OIA-AGENTSCOPE-{message_pair_id} 同一绑定方式）。
    失败/超时返回提示文案。
    """
    # 延迟导入避免模块级连锁依赖
    from app.services.chat_service import load_model_config

    try:
        cfg = (load_model_config().get("models") or {}).get("audio_transcriber") or {}
    except Exception:
        logger.exception("[upload-parse] 读取 audio_transcriber 配置失败")
        cfg = {}

    base_url = (cfg.get("base_url") or "").rstrip("/")
    api_key = cfg.get("api_key") or ""
    model_name = cfg.get("model_name") or "Qwen3-ASR-1.7B"
    params = cfg.get("parameters") or {}

    if not base_url:
        return "解析失败，音频解析模型未配置（model_config.yml 缺少 audio_transcriber.base_url）"

    timeout = int(params.get("timeout") or UPLOAD_PARSE_TIMEOUT)
    # 接口与其他文本模型同一约定：base_url 含 /v1；漏写时自动补齐，
    # 避免拼出 .../v1/v1/... 双 /v1 导致 404
    if not base_url.endswith("/v1"):
        base_url = f"{base_url}/v1"
    url = f"{base_url}/chat/completions"
    ext = Path(filename).suffix.lower()
    mime = _AUDIO_MIME_BY_EXT.get(ext, "audio/mpeg")
    audio_uri = "data:" + mime + ";base64," + base64.b64encode(content).decode("ascii")
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "audio_url", "audio_url": {"url": audio_uri}},
                ],
            }
        ],
    }
    try:
        # 全局流水号：与业务对话 LLM 调用同一绑定方式（请求头注入）；
        # 上传解析无 message_pair_id，用 file_id 关联 upload_files 行，
        # 缺省回退 uuid
        pair = file_id if file_id is not None else uuid.uuid4().hex
        headers = {
            "Authorization": f"Bearer {api_key}",
            "app_serial_number": f"OIA-AGENTSCOPE-UPLOAD-{pair}",
        }
        async with httpx.AsyncClient(timeout=float(timeout)) as client:
            resp = await client.post(
                url,
                headers=headers,
                json=payload,
            )
        if resp.status_code != 200:
            logger.warning(
                "[upload-parse] ASR HTTP %s url=%s body=%s",
                resp.status_code, url, resp.text[:500],
            )
            return f"解析失败，音频解析服务暂时无法解析该文件（HTTP {resp.status_code}）"
        choices = (resp.json() or {}).get("choices") or []
        message = (choices[0].get("message") or {}) if choices else {}
        text = message.get("content") or ""
        if not text:
            return "解析失败，音频解析服务返回空转写结果"
        return text
    except httpx.TimeoutException:
        return _ASR_TIMEOUT_MSG
    except Exception as e:
        logger.exception("[upload-parse] 音频转写异常")
        return f"解析失败，音频解析服务暂时无法解析该文件（{e}）"


async def _try_upgrade_legacy(content: bytes, filename: str) -> tuple[bytes, str] | None:
    """旧版 Office（.doc/.xls/.ppt）经宿主 LibreOffice 升级为新格式。

    Returns:
        (新格式 bytes, 新文件名) ；LibreOffice 不可用或转换失败时返回 None
        （异常只告警，由调用方回退旧口径）。
    """
    ext = Path(filename or "").suffix.lower()
    target = _LEGACY_UPGRADE.get(ext)
    if not target or not content:
        return None
    try:
        from app.services.soffice_service import aconvert_bytes

        modern = await aconvert_bytes(content, target, f"source{ext}")
    except Exception:
        logger.warning(
            "[upload-parse] 旧版 Office 升级转换失败，回退原件读取 %s",
            filename, exc_info=True,
        )
        return None
    new_name = str(Path(filename).with_suffix(target))
    logger.info(
        "[upload-parse] 旧版 Office 已升级 %s → %s (%d → %d 字节)",
        filename, new_name, len(content), len(modern),
    )
    return modern, new_name


async def _parse_and_store(
    dao, file_id: int, content: bytes, filename: str, parse_type: str,
    session_id: Optional[str] = None,
) -> None:
    """后台解析并写库（含 Langfuse 埋点）。任何异常都收敛为入库的失败文案。"""
    # 原件落本地持久化目录，供 uploads_raw/ 沙箱同步与 .doc/.xls 工具读取。
    # 音频（asr）只需转写文本，不保留大体积原件。
    if session_id and parse_type != "asr":
        from app.services.upload_original_store import save_original
        await save_original(session_id, file_id, filename, content)

    if parse_type == "legacy":
        upgraded = await _try_upgrade_legacy(content, filename)
        if upgraded is not None:
            # 升级成功：改走 MinerU 常规解析（提交文件名用新扩展名，
            # 解析结果仍写回原上传记录；原件已按原格式保存到持久化目录）
            content, filename = upgraded
            parse_type = "mineru"
        else:
            ext = Path(filename or "").suffix.lower()
            tool = {"doc": "ReadDoc", "xls": "ReadXls"}.get(ext.lstrip("."))
            if tool:
                hint = (
                    f"该文件为旧版 Office 格式（{ext}），无法直接解析为 Markdown。"
                    f"原件已保存到工作区 uploads_raw/ 下，请调用 {tool} 工具读取原件内容。"
                )
            else:
                hint = (
                    f"该文件为旧版 PowerPoint 格式（{ext}），暂时无法解析。"
                    "请让用户将其另存为 .pptx 后重新上传。"
                )
            await dao.update_parse_result(file_id, "completed", hint)
            return

    from app.services.langfuse_service import derive_trace_id, get_current_langfuse

    langfuse_service = get_current_langfuse()
    # 后台任务运行在请求上下文之外，upload-parse 是裸根 span：
    # 传确定性 trace_id（从 file_id 派生）让 SDK 标 AS_ROOT，span 直接
    # 映射为 trace 记录本体，不依赖服务端对裸根 span 的推断（对齐
    # kb_search 模式，避免部分环境退化成 unnamed trace）
    span_ctx = (
        langfuse_service.start_span(
            "upload-parse",
            input={
                "filename": filename,
                "parse_type": parse_type,
                "size": len(content),
            },
            trace_id=derive_trace_id(f"upload-{file_id}"),
        )
        if langfuse_service and getattr(langfuse_service, "enabled", False)
        else None
    )
    span = None
    try:
        if span_ctx is not None:
            span = span_ctx.__enter__()

        await dao.mark_parsing(file_id)

        if not content:
            # 0 字节空文件：不调用 MinerU/ASR，直接按空文件入库，
            # 让问答时模型如实告知用户文件为空
            parsed = "该文件为空（0 字节），无任何内容可解析。"
            logger.info("[upload-parse] 空文件跳过解析 file_id=%s filename=%s", file_id, filename)
        elif parse_type == "mineru":
            parsed = await parse_document_with_mineru(content, filename)
        elif parse_type == "asr":
            parsed = await transcribe_audio(content, filename, file_id)
        elif parse_type == "plain_text":
            try:
                parsed = content.decode("utf-8")
            except UnicodeDecodeError:
                parsed = content.decode("gbk", errors="replace")
        else:
            parsed = None

        if parsed is None:
            # none 类型：不解析、不注入
            await dao.update_parse_result(file_id, "completed", None)
        elif parsed.startswith(("解析失败", "解析超时")):
            # 诚实入库：失败/超时文案同样写入 parsed_content，问答时 agent 可告知用户
            await dao.update_parse_result(file_id, "failed", parsed, error_message=parsed[:1000])
        else:
            await dao.update_parse_result(file_id, "completed", parsed)

        if span:
            try:
                preview = (parsed or "")[:200]
                span.update(output={
                    "status": "completed" if (parsed and not parsed.startswith(("解析失败", "解析超时"))) else "failed",
                    "content_len": len(parsed or ""),
                    "preview": preview,
                })
            except Exception:
                pass
        logger.info(
            "[upload-parse] 完成 file_id=%s filename=%s type=%s content_len=%s",
            file_id, filename, parse_type, len(parsed or ""),
        )
    except Exception:
        logger.exception("[upload-parse] 后台解析异常 file_id=%s", file_id)
        try:
            await dao.update_parse_result(
                file_id, "failed", "解析失败，服务内部异常", error_message="internal error"
            )
        except Exception:
            logger.exception("[upload-parse] 失败状态回写也失败 file_id=%s", file_id)
    finally:
        if span_ctx is not None:
            try:
                span_ctx.__exit__(None, None, None)
            except Exception:
                pass


async def _parse_and_store_limited(
    dao, file_id: int, content: bytes, filename: str, parse_type: str,
    session_id: Optional[str] = None,
) -> None:
    """信号量限流后执行解析：超出并发上限的任务在后台排队，不影响上传响应。"""
    async with _PARSE_SEMAPHORE:
        await _parse_and_store(
            dao, file_id, content, filename, parse_type, session_id
        )


async def start_background_parse(
    request, session_id: str, user_id: str, filename: str, media_type: str, content: bytes,
    *, admission=None,
) -> int:
    """插入 pending 记录并启动后台解析任务，立即返回 file_id。

    Args:
        request: FastAPI Request（取 app.state.upload_file_dao）
        user_id: 上传者（写入 upload_files.user_id，供按用户查询）
    """
    dao = getattr(request.app.state, "upload_file_dao", None)
    if dao is None:
        raise RuntimeError("upload_file_dao 未初始化（app.state.upload_file_dao 缺失）")

    owns_admission = admission is None
    admission = admission or acquire_upload_slot()
    try:
        parse_type = classify_parse_type(media_type, filename)
        file_id = await dao.insert(
            session_id, user_id, filename, media_type, parse_type, len(content)
        )
        # 原件落盘放在后台解析任务内，避免阻塞上传响应；取消窗口也与原来一致。
        task = asyncio.create_task(
            _parse_and_store_limited(
                dao, file_id, content, filename, parse_type, session_id
            ),
            name=f"upload-parse-{file_id}",
        )
        _PARSE_TASKS.add(task)
        # done 回调也覆盖任务尚未开始执行就被取消的情况。
        def finished(completed):
            _PARSE_TASKS.discard(completed)
            admission.release()
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(finished)
        return file_id
    except BaseException:
        # admission 由上传路由传入时由路由 finally 统一释放，避免双重释放
        if owns_admission:
            admission.release()
        raise
