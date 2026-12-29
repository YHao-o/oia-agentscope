"""聊天服务：模型创建 + 编排服务适配层。

重构后的职责：
- 保留 create_model_from_config / load_model_config（被 orchestrator_service 依赖）
- generate_response 作为适配层：转调 OrchestratorService.run()，
  并集成 session 历史持久化、Langfuse 追踪、CUSTOM_COMPONENT 事件检测

多智能体编排的核心逻辑下沉到 app.services.orchestrator_service。
"""
import io
import json
import zipfile
import logging
import os
import asyncio
import re
import time
import uuid
from contextlib import AsyncExitStack, aclosing, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncGenerator, Dict, Iterator, List, Optional, Tuple

import yaml
from agentscope.credential import OpenAICredential
from agentscope.model import OpenAIChatModel

from app.config import (
    LLM_INPUT_PROBE_ENABLED,
    MODEL_CONFIG_PATH,
    SESSION_FILES_PERSIST_DIR,
    SKILL_CONFIG_PATH,
)
from app.services.trace_serial import get_serial, set_serial
from app.services.user_config_service import load_config_bundle
from app.services.file_change_detector import diff, filter_allowed, resolve_allowed_extensions
from app.services.langfuse_service import LangfuseService, derive_trace_id
from app.services.agent_state_store import persist_agent_state
from app.services.round_state import RoundState
from app.services.session_title_service import (
    cancel_title_prefetch,
    settle_session_title,
    start_title_prefetch,
)
from app.services.sensitive_service import (
    SENSITIVE_BLOCK_MESSAGE,
    build_message_replace_event,
    check_sensitive,
    dict_check_sensitive,
)
from app.intent.llm_client import chat_complete, extract_json
from app.utils.event_serialization import sanitize_text, sanitize_text_recursive
from tools.bocha_search_tools import merge_bocha_snapshots

logger = logging.getLogger(__name__)

# 东八区（Asia/Shanghai）：消息时间戳统一按北京时间生成
_BEIJING_TZ = timezone(timedelta(hours=8))


@contextmanager
def _noop_ctx() -> Iterator[None]:
    """空 context manager，langfuse 未启用时作为 span 占位，yield None。"""
    yield None


def _estimate_tokens(content: str) -> int:
    """按内容长度估算 token 数（deepseek-v4，中英文分别计系数，粗略估算）。

    经验值：中文 1 字 ≈ 1.5 token，英文 4 字符 ≈ 1 token（0.25/字符）。
    """
    if not content:
        return 0
    chinese_count = sum(1 for c in content if ord(c) > 127)
    ascii_count = len(content) - chinese_count
    return int(chinese_count * 1.5 + ascii_count * 0.25)


def _compute_ttft_marker(event_type: str) -> bool:
    """判断事件类型是否是首个模型输出（TTFT 终点）。

    优先取思考首块（THINKING_BLOCK_START），模型不产出思考块时
    退回到首个正文增量（TEXT_BLOCK_DELTA）。
    summary 是链路结束后的汇总事件，不是模型首 token，不纳入 TTFT。
    """
    return event_type in ("THINKING_BLOCK_START", "TEXT_BLOCK_DELTA")


# 编排链路 error 事件的统一前端兜底文案（原始错误信息只进日志）
_FRIENDLY_ERROR_MESSAGE = "抱歉，暂时无法生成回复。请重试并联系管理员"

# 纯文件轮默认提问：前端只传 data 块（text 为空）时编排层用它驱动本轮
# （仅作为 LLM 输入，不落库——历史里用户消息保持空文本"只发了文件"）
FILE_ONLY_DEFAULT_QUESTION = "请解析并分析我上传的文件。"

# 大模型 403 判定：推理引擎安全拦截时以 HTTP 状态码或业务 code 返回 403，
# 错误信息会内嵌在异常文本里（如 "Error code: 403 - ..."）。按词边界匹配，
# 避免误命中 4030 等数字串；误判代价仅为文案替换，无安全影响。
_LLM_403_PATTERN = re.compile(r"\b403\b", re.IGNORECASE)


def _is_llm_403_error(message: str) -> bool:
    """判断错误文本是否为大模型 403 拦截（状态码 403 或业务 code 403）。"""
    return bool(message) and bool(_LLM_403_PATTERN.search(message))


async def _probe_llm_input_403(orchestrator_service, text: str) -> bool:
    """输入围栏预检：用户输入直发围栏专用模型做最小探测，命中 403 返回 True。

    使用独立的 models.input_guard 配置段（orchestrator 上的
    _input_probe_client/_input_probe_model_cfg，与意图识别/汇总客户端
    完全独立），max_tokens 默认 1 —— 只关心请求能否通过推理引擎的
    内容安全检查，不消费模型输出。任何非 403 异常（超时/网络/5xx）
    一律放行（fail-open），生成阶段 error 事件层的 403 替换仍作兜底。

    403 复核（对照探测）：用户输入命中 403 后，再用固定无害文本
    （"你好"）探测一次。对照同样 403 → 判定为网关级故障（配额耗尽/
    鉴权失效等，此时 /health/llm 存活探测也会 403），本轮放行，
    避免全量用户被误拦；对照通过 → 才是真实的内容安全拦截。
    """
    if not LLM_INPUT_PROBE_ENABLED:
        return False
    client = getattr(orchestrator_service, "_input_probe_client", None)
    model_cfg = getattr(orchestrator_service, "_input_probe_model_cfg", None)
    if not client or not model_cfg or not (text or "").strip():
        return False
    parameters = model_cfg.get("parameters", {}) or {}

    async def _probe(content: str) -> bool:
        """单次探测：返回是否命中 403。非 403 异常视为未命中。"""
        try:
            await client.chat.completions.create(
                model=model_cfg.get("model_name", "deepseek-chat"),
                messages=[
                    {"role": "system", "content": "你是一个助手。"},
                    {"role": "user", "content": content},
                ],
                max_tokens=parameters.get("max_tokens", 1),
                temperature=parameters.get("temperature", 0.1),
                timeout=8.0,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                **({"extra_headers": {"app_serial_number": get_serial()}}
                   if get_serial() else {}),
            )
            return False
        except Exception as e:
            if _is_llm_403_error(str(e)):
                return True
            logger.warning(
                "[chat_service] 输入 403 预检异常（非 403，放行）: %s", e
            )
            return False

    if not await _probe(text):
        return False
    # 用户输入 403 → 对照复核，区分内容拦截与网关级故障
    if await _probe("你好"):
        logger.warning(
            "[chat_service] 输入 403 预检：对照探测同样 403，"
            "判定为网关级故障（配额/鉴权），本轮放行"
        )
        return False
    logger.warning("[chat_service] 输入 403 预检命中，本轮以敏感文案拦截")
    return True


def _block_stream_events(message: str, message_pair_id: str) -> List[str]:
    """构造输入拦截轮的标准流式事件序列（开始 → 正文 → 任务结束 → 收尾）。

    与正常编排流同构：orchestration_start → pipeline_intercept（拦截文案
    走该事件通道下发）→ task_end → summary → files_generated（空文件
    列表，携带 message_pair_id 供前端完成本轮收尾绑定）。前端无需专门
    实现 message_replace 解析，拦截文案即按普通流式正文渲染并正常收尾
    （message_replace 仅输出阶段拦截仍在使用，彼时正文已流出，
    替换语义不可少）。task_end 的 success=True 表示本轮已产出最终回答
    （拦截文案即答案），前端走正常完成态而非错误态。
    """
    events = [
        {"type": "orchestration_start", "mode": "sensitive_block"},
        {"type": "pipeline_intercept", "message": message},
        {
            "type": "task_end",
            "intent_id": "sensitive_block",
            "agent_id": "",
            "success": True,
        },
        {"type": "summary", "content": message},
        {
            "type": "files_generated",
            "files": [],
            "message_pair_id": message_pair_id,
        },
    ]
    return [
        f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events
    ]


async def _generate_recommended_questions(
    orchestrator_service,
    user_input: str,
    final_output: str,
) -> Tuple[List[str], dict]:
    """调用 LLM 根据本轮问答生成 3 个推荐问题。

    复用 orchestrator 的 _intent_client / _intent_model_cfg。
    任何异常都吞掉返回空列表，确保不影响主流程。

    Returns:
        (推荐问题列表, {"system_prompt": ..., "user_prompt": ...})；
        失败时返回 ([], {})。
    """
    try:
        client = getattr(orchestrator_service, "_intent_client", None)
        model_config = getattr(orchestrator_service, "_intent_model_cfg", None)
        if not client or not model_config or not final_output:
            return [], {}

        system_prompt = (
            "你是一个推荐问题生成助手。根据用户的提问和助手的回答，"
            "生成 3 个用户可能想继续追问的相关问题。"
            "只输出 JSON，格式为 {\"questions\": [\"问题1\", \"问题2\", \"问题3\"]}，"
            "不要有任何额外说明或 markdown 标记。"
        )
        user_prompt = f"用户提问：{user_input}\n\n助手回答：{final_output}"

        text = await chat_complete(client, model_config, system_prompt, user_prompt, stage="llm-recommended-questions")
        data = extract_json(text)
        if not isinstance(data, dict):
            return [], {}
        questions = data.get("questions", [])
        if not isinstance(questions, list):
            return [], {}
        # 最多 3 个，过滤空白与非字符串
        cleaned = [str(q).strip() for q in questions if q and str(q).strip()]
        return cleaned[:3], {"system_prompt": system_prompt, "user_prompt": user_prompt}
    except Exception:
        logger.debug("[chat_service] 生成推荐问题失败", exc_info=True)
        return [], {}


def _extract_user_input(messages: List[Dict[str, Any]]) -> str:
    """从 messages 提取最后一条 user 消息的文本（支持 str / content block 列表）。

    统一复用，消除推荐问题与持久化两处重复提取逻辑。
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, list):
                return "\n".join(
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            return str(content)
    return ""


def _safe_update_span(span: Any, output_dict: dict) -> None:
    """安全更新 span 的 output 字段，span 为 None 静默忽略，更新异常打告警日志。"""
    if not span:
        return
    try:
        span.update(output=output_dict)
    except Exception:
        # 根 span 的 output 回填失败会让 trace 缺 output，必须留下排查线索
        logger.warning("[chat_service] 更新 span output 失败", exc_info=True)


async def _load_history_messages(session_service: Any, session_id: Optional[str]) -> List[dict]:
    """从 session 加载历史消息，按 token 动态截断。

    至少保留 40 条消息（20 轮），总 token 不超过上下文的 60%（24K）。
    加载失败返回空列表，不影响主流程。
    """
    if not (session_service and session_id):
        return []
    try:
        saved = await session_service.load_messages(session_id)
        history = [
            {
                "role": m.get("role", "user"),
                "content": m.get("content", ""),
                # 保留 agent_ids 供 generate_response 记录智能体切换诊断
                # （不再用于推断缺省 agent_id，上下文由会话历史注入保证）
                "agent_ids": m.get("agent_ids", []) or [],
            }
            for m in saved
            if m.get("content")
        ]
        logger.info(
            "[chat_service] 加载会话历史 session=%s db_rows=%s filtered=%s",
            session_id, len(saved), len(history),
        )
        # 至少保留 40 条，再从前往后截断以控制 token 总量
        min_keep = 40
        max_tokens = 24000  # 40K 上下文的 60%
        if len(history) <= min_keep:
            return history
        kept = history[-min_keep:]
        total_tokens = sum(_estimate_tokens(m["content"]) for m in kept)
        # 从最旧的开始丢弃，直到 token 总量在限制内
        while total_tokens > max_tokens and len(kept) > 2:
            removed = kept.pop(0)
            total_tokens -= _estimate_tokens(removed["content"])
        return kept
    except Exception:
        logger.exception("[chat_service] 加载会话历史失败")
        return []


def _contains_data_blocks(messages: List[Dict[str, Any]]) -> bool:
    """messages 中是否存在 type="data" 的内容块（文件/图片等附件）。

    仅用于判定能否走"新建无附件会话"的空历史/空快照快路径：命中任一
    data 块即视为带附件，保留既有加载逻辑（文件解析内容依赖会话上下文）。
    """
    for msg in messages or []:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "data":
                    return True
    return False


async def _emit_recommended_questions(
    orchestrator_service,
    messages: List[Dict[str, Any]],
    final_output: str,
    langfuse_service: LangfuseService,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """编排流结束后立即生成推荐问题并 yield recommended_questions 事件。

    生成失败静默跳过，不影响后续持久化与 trace 收尾。
    独立成 trace（主 trace 已结束），user_id/session_id 同样上报，
    便于在 Langfuse UI 按用户/会话关联推荐问题链路。
    """
    try:
        user_input = _extract_user_input(messages)

        root_span_ctx = (
            langfuse_service.start_span(
                # 信息精简：reply 与根 span 输出重复，不重复上传
                "recommended-questions",
                input={"user_input": user_input},
                user_id=user_id,
                session_id=session_id,
            )
            if langfuse_service and langfuse_service.enabled
            else _noop_ctx()
        )
        with root_span_ctx as rec_obs:
            questions, rq_prompts = await _generate_recommended_questions(
                orchestrator_service, user_input, final_output
            )
            _safe_update_span(rec_obs, {"questions": questions, "prompts": rq_prompts})

        rec_event = json.dumps(
            {"type": "recommended_questions", "questions": questions},
            ensure_ascii=False,
        )
        yield f"data: {rec_event}\n\n"
    except Exception:
        logger.debug("[chat_service] 推荐问题事件发送失败", exc_info=True)


async def _persist_conversation_history(
    session_service: Any,
    session_id: Optional[str],
    user_id: Optional[str],
    messages: List[Dict[str, Any]],
    final_output: str,
    upload_file_dao: Any = None,
    message_pair_id: Optional[str] = None,
    citations: Optional[List[dict]] = None,
    bocha_sum: Optional[List[dict]] = None,
    content_parts: Optional[List[dict]] = None,
    round_state: Optional[RoundState] = None,
    round_start: Optional[str] = None,
    model_config: Optional[dict] = None,
    title_prefetch: Optional[asyncio.Task] = None,
) -> Optional[dict]:
    """持久化本轮对话历史（用户输入 + 智能体输出）。

    本轮参与的 agent_id 列表、成功标志、真实 token 与消费的上传文件 id
    均取自 round_state（每请求独立对象，见 round_state.py；替代原先挂在
    orchestrator 单例上的 last_* 属性——单例会被并发请求互相覆盖，典型
    症状是上传文件绑定被清零、旧文件下一轮重复注入），与 user/assistant
    消息一同写入 messages 表。任何异常均静默吞掉。
    message_pair_id 为本轮对话配对 id（user/assistant 共享）；
    citations 为制度问答引用、bocha_sum 为博查搜索来源摘要
    （均随 assistant 消息落库，空则不写）。
    落库成功后把本轮 user 消息 id 回填到本轮消费的上传文件
    （upload_files.message_id），避免下一轮重复注入解析内容。
    round_start 为本轮提问时刻（请求到达时的北京时间字面值，与 now_str 同格式），
    写入 user 行 timestamp；assistant 行仍取落库时刻 now_str（回答结束）。
    两行因此不再同值：user 行=提问时间，assistant 行=回答结束时间；
    未传 round_start 时 user 行回退 now_str（兼容调用方/测试）。

    Returns:
        {"user_message_id": int|None, "assistant_message_id": int|None,
         "name_backfilled": bool, "session_name": str}，失败为 None。
    """
    if not (session_service and session_id and user_id):
        missing = []
        if not session_service:
            missing.append("session_service")
        if not session_id:
            missing.append("session_id")
        if not user_id:
            missing.append("user_id")
        logger.warning(f"[chat_service] 跳过持久化：{', '.join(missing)} 为空")
        return None

    persist_result: Optional[dict] = None
    user_input = ""
    try:
        now_str = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        user_input = _extract_user_input(messages)
        # 纯文件轮：前端只传 data 块（text 为空），本轮消费了上传文件——
        # 仍落一条空文本 user 消息（前端按 message_pair_id 挂上传文件、
        # 渲染为"只发了文件"），保证轮末 bind_message_id 拿到
        # user_message_id 完成绑定（否则文件 message_id 恒为 NULL，
        # 前端历史无归属消息、文件不显示）
        file_only_round = bool(
            round_state and round_state.consumed_upload_ids
        ) and not user_input
        # 纯文件轮的 user 消息落空文本（前端按消息对挂文件展示），
        # 会话名回退用本轮消费的文件名，避免出现空名"未命名会话"
        name_hint = ""
        if file_only_round and upload_file_dao:
            try:
                names = await upload_file_dao.get_filenames_by_ids(
                    session_id, list(round_state.consumed_upload_ids)
                )
                if names:
                    shown = "、".join(names[:2])
                    if len(names) > 2:
                        shown += f" 等{len(names)}个文件"
                    name_hint = sanitize_text(shown)[:50]
            except Exception:
                logger.warning(
                    "[chat_service] 获取上传文件名构建会话名失败，跳过命名提示"
                )
        # 落库前全链路清洗：孤立代理（流式 emoji 被 chunk 切断）会导致
        # pymysql UTF-8 编码失败；控制字符（bash 输出的 null/ANSI/二进制片段）
        # 同样会破坏 MySQL/Redis 序列化。升级为 sanitize_text_recursive，
        # 两类问题一起兜住，防止整轮对话历史因编码失败丢失
        user_input = sanitize_text(user_input)
        final_output = sanitize_text(final_output)
        citations = sanitize_text_recursive(citations)
        bocha_sum = sanitize_text_recursive(bocha_sum)
        content_parts = sanitize_text_recursive(content_parts)
        # 剥离内部块标记：_bk（改判剔除用）、_rid（并行归组用）只在流内有效
        if content_parts:
            content_parts = [
                {k: v for k, v in p.items() if k not in ("_bk", "_rid")}
                for p in content_parts
            ]

        # tokens 口径：user 行 = 本地文本估算（非接口值）；assistant 行 = 本轮
        # 所有模型调用 input+output 之和（真实 usage）；表内不区分输入/输出。
        new_messages = []
        if user_input or file_only_round:
            new_messages.append({
                "role": "user", "content": user_input,
                "timestamp": round_start or now_str,
                "agent_ids": [],
                "user_id": user_id,
                "success": True,
                "tokens": _estimate_tokens(user_input),
                "message_pair_id": message_pair_id,
            })
        if final_output:
            # 取本轮参与的 agent_id 列表（单 agent 路径=[agent_id]，多 agent 路径=编排汇总）
            involved_agent_ids = (
                list(round_state.agent_ids) if round_state else []
            )
            # 取本轮编排是否成功（基于 TaskResult.success，异常/超时/失败为 False）
            last_success = round_state.success if round_state else True
            # 真实 token 消耗：MODEL_CALL_END 事件累积的 input+output 之和
            # （表内不区分输入/输出）；
            # 为 0（如自有 LLM 链路未发事件、异常降级）时回退文本估算
            real_tokens = (
                (int(round_state.input_tokens or 0) + int(round_state.output_tokens or 0))
                if round_state else 0
            )
            new_messages.append({
                "role": "assistant", "content": final_output, "timestamp": now_str,
                "agent_ids": involved_agent_ids,
                "user_id": user_id,
                "success": last_success,
                "tokens": real_tokens if real_tokens > 0 else _estimate_tokens(final_output),
                "message_pair_id": message_pair_id,
                "citations": citations if citations else None,
                "bocha_sum": bocha_sum if bocha_sum else None,
                "content_parts": content_parts if content_parts else None,
            })
        if new_messages:
            persist_result = await session_service.append_messages(
                session_id,
                user_id,
                new_messages,
                **({"name_hint": name_hint} if name_hint else {}),
            )
    except Exception:
        logger.exception("[chat_service] 持久化对话历史失败")

    # 会话标题写回：本轮补写了会话名（新会话首轮 / 存量空名）→ 内联写回预取
    # 已生成的标题（超时转异步兜底）；否则取消预取，不留孤儿任务
    if isinstance(persist_result, dict) and persist_result.get("name_backfilled"):
        await settle_session_title(
            session_service, session_id, user_id,
            rule_name=str(persist_result.get("session_name") or ""),
            user_input=user_input,
            assistant_output=final_output,
            title_prefetch=title_prefetch,
            model_config=model_config,
        )
    else:
        cancel_title_prefetch(title_prefetch)

    # 回填上传文件的 message_id（失败仅告警，不影响主流程）
    # isinstance 兜底：session_service 为 duck-typed 注入，非 dict 返回值不打断主流程
    user_message_id = (
        persist_result.get("user_message_id")
        if isinstance(persist_result, dict)
        else None
    )
    # 只绑定本轮实际消费过的文件（orchestrator 在 persist 阶段记录到
    # round_state）：解析中超时与流式期间新上传的文件不绑定，留给下一轮
    # 消费，避免绑定了却从未注入的"永久孤儿"（用户可见症状：模型说
    # 工作区没有该文件）
    consumed_ids = (
        list(round_state.consumed_upload_ids) if round_state else []
    )
    if user_message_id and upload_file_dao and consumed_ids:
        try:
            bound = await upload_file_dao.bind_message_id(
                session_id, user_message_id, message_pair_id, consumed_ids
            )
            if bound:
                logger.info(
                    "[chat_service] 已绑定 %s 个上传文件到消息 %s",
                    bound, user_message_id,
                )
        except Exception:
            logger.warning("[chat_service] 回填上传文件 message_id 失败", exc_info=True)

    return persist_result


def _persist_file_bytes(persist_dir: str, session_id: str, rel_path: str, content: bytes) -> bool:
    """把沙箱文件字节流写入持久化目录 {persist_dir}/{session_id}/{rel_path}。

    保留 rel_path 的子目录结构；任何异常记 warning 并返回 False（调用方回退沙箱 url）。
    """
    temporary = None
    try:
        full_path = os.path.join(persist_dir, session_id, rel_path)
        # 防御纵深：不依赖入口校验，最终路径必须同时落在归档根目录
        # 与当前会话目录内（防 session_id 与 rel_path 双向穿越）
        root = os.path.realpath(os.path.abspath(persist_dir))
        session_root = os.path.join(root, session_id)
        resolved = os.path.realpath(full_path)
        if not (
            resolved.startswith(root + os.sep)
            and resolved.startswith(session_root + os.sep)
        ):
            logger.warning(
                "[chat_service] 归档路径越界拒绝 session=%s rel=%s", session_id, rel_path,
            )
            return False
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        candidate = os.path.join(os.path.dirname(full_path), f".archive-{uuid.uuid4().hex}")
        with open(candidate, "xb") as f:
            temporary = candidate
            f.write(content)
        os.replace(temporary, full_path)
        temporary = None
        return True
    except Exception:
        logger.warning(
            "[chat_service] 写入持久化目录失败 session=%s rel=%s",
            session_id, rel_path, exc_info=True,
        )
        return False
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                logger.warning("[chat_service] 清理持久化临时文件失败", exc_info=True)


async def _persist_file_bytes_async(persist_dir: str, session_id: str, rel_path: str, content: bytes) -> bool:
    """Finish an atomic write before a cancelled round releases its lease."""
    writer = asyncio.create_task(asyncio.to_thread(
        _persist_file_bytes, persist_dir, session_id, rel_path, content,
    ))
    try:
        return await asyncio.shield(writer)
    except asyncio.CancelledError:
        await writer
        raise


def _finished_artifact(path: str, data: bytes) -> bool:
    """Reject truncated common document containers during interrupted-round recovery."""
    suffix = os.path.splitext(path)[1].lower()
    main = {".pptx": "ppt/presentation.xml", ".docx": "word/document.xml",
            ".xlsx": "xl/workbook.xml"}.get(suffix)
    if main:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return all(archive.getinfo(name).file_size > 0 for name in ("[Content_Types].xml", main))
        except (KeyError, ValueError, zipfile.BadZipFile):
            return False
    if suffix == ".pdf":
        return data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB`\x82")
    if suffix in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
    return bool(data)


async def _detect_and_emit_files(
    session_id: Optional[str],
    before_files: dict | set,
    session_service: Any,
    workspace_manager: Any = None,
    user_id: str = "",
    message_pair_id: Optional[str] = None,
    assistant_message_id: Optional[int] = None,
    restored_files: Optional[dict] = None,
    completed_files: Optional[dict] = None,
    allowed_extensions: Optional[frozenset] = None,
    delivered_files: Optional[list] = None,
) -> AsyncGenerator[str, None]:
    """检测本轮新文件并 yield files_generated 事件，随后持久化文件元信息。

    通过 workspace_manager.list_session_files/stat_session_file 读取沙箱内
    会话目录的文件列表与大小。检测出的新文件会把字节流搬运到
    SESSION_FILES_PERSIST_DIR/{session_id}/（配置了且成功时 url 用
    /persist-files/...，否则回退 /files/...）；files_payload 每项携带
    message_id（本轮 assistant 消息）与 message_pair_id。
    """
    import mimetypes

    files_payload = []
    try:
        if workspace_manager is not None and session_id:
            after_files = await workspace_manager.list_session_files(user_id, session_id)
            # 按需加载的旧产物不是本轮新产物。与恢复时签名一致时忽略，
            # 若随后被编辑则签名改变，仍进入现有变更检测和持久化链路。
            if restored_files:
                if isinstance(before_files, dict):
                    before_files = {**before_files, **restored_files}
                else:
                    before_files = set(before_files) | set(restored_files)
            # 白名单过滤：常规文档/表格/演示/图片及指定代码文件下发前端并落库，
            # svg/log 等过程文件不进入 files_generated 事件与 session_files；
            # allowed_extensions 非空时为按智能体收窄的白名单（如 PPT 只回
            # ppt/pptx/pdf/png），取代全局白名单。
            # .work/ 为中间产物目录约定：页面渲染图、抽取插图、临时转换件等
            # 只在沙箱内使用、不交付给用户的文件放此目录，排除在快照回传之外
            new_files = filter_allowed(
                diff(
                    before_files, after_files,
                    exclude_prefixes=("uploads/", "uploads_raw/", ".work/"),
                ),
                allowed_extensions,
            )
            # 申报收窄：模型经 deliver_files 申报交付物时，仅返回申报且确实
            # 生成（出现在快照差分与白名单内）的文件。申报为空或交集为空时
            # 回退默认全量行为——模型不调用该工具时行为与既往完全一致
            if delivered_files:
                declared = {
                    str(p).replace("\\", "/").lstrip("/") for p in delivered_files
                }
                kept = [p for p in new_files if p in declared]
                if kept:
                    new_files = kept
                    logger.info(
                        "[chat_service] 申报收窄生效 deliver=%r 返回=%r",
                        sorted(declared), kept,
                    )
            for rel_path in new_files:
                if completed_files is not None and (
                    not SESSION_FILES_PERSIST_DIR or rel_path not in completed_files
                    or completed_files[rel_path] != after_files[rel_path]
                ):
                    continue
                size = await workspace_manager.stat_session_file(user_id, session_id, rel_path)
                if size is None:
                    continue
                media_type = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
                # 字节流持久化：配置了持久化目录时读取沙箱文件并落盘，
                # url 指向持久化下载接口；未配置/失败回退沙箱下载地址
                url = f"/files/{session_id}/{rel_path}"
                if SESSION_FILES_PERSIST_DIR:
                    content = await workspace_manager.read_session_file(
                        user_id, session_id, rel_path
                    )
                    if completed_files is not None:
                        signature = completed_files[rel_path]
                        if (content is None or str(len(content)) != signature[1]
                                or len(content) != size or not _finished_artifact(rel_path, content)):
                            continue
                        verified = await workspace_manager.list_session_files(user_id, session_id)
                        if verified.get(rel_path) != signature:
                            continue
                    if content is not None and await _persist_file_bytes_async(
                        SESSION_FILES_PERSIST_DIR, session_id, rel_path, content
                    ):
                        url = f"/persist-files/{session_id}/{rel_path}"
                    elif completed_files is not None:
                        continue
                files_payload.append({
                    "name": os.path.basename(rel_path),
                    "path": rel_path,
                    "url": url,
                    "size": size,
                    "media_type": media_type,
                    "message_id": assistant_message_id,
                    "message_pair_id": message_pair_id,
                })
    except Exception:
        logger.warning("[chat_service] 检测新文件失败", exc_info=True)


    # 持久化本轮生成的文件元信息（供 /sessions/{session_id} 回看）
    if files_payload and session_service and session_id:
        try:
            await session_service.append_session_files(session_id, files_payload)
        except Exception:
            logger.warning("[chat_service] 持久化生成文件元信息失败", exc_info=True)
            if completed_files is not None:
                files_payload = []
    yield f"data: {json.dumps({'type': 'files_generated', 'files': files_payload, 'message_pair_id':message_pair_id}, ensure_ascii=False)}\n\n"



async def _finalize_trace(
    langfuse_service: LangfuseService,
    root_obs: Any,
    session_service: Any,
    session_id: Optional[str],
    already_emitted: bool = False,
) -> AsyncGenerator[str, None]:
    """Langfuse trace 收尾：flush + （可选）yield trace_ready + 保存 trace_id。

    在根 span context manager 之外执行，保证 span 已 end。
    already_emitted=True 时跳过 trace_ready 下发与 trace_id 保存（已在流首处理），
    但仍执行 flush。
    """
    if langfuse_service and langfuse_service.enabled:
        try:
            # flush 为同步上传，丢线程池执行避免阻塞事件循环影响并发用户
            await asyncio.to_thread(langfuse_service.flush)
        except Exception:
            pass

    if not already_emitted:
        trace_id = None
        try:
            trace_id = root_obs.trace_id if root_obs else None
        except Exception:
            pass
        trace_event = json.dumps({"type": "trace_ready", "trace_id": trace_id})
        yield f"data: {trace_event}\n\n"

        # 保存 trace_id 到 Redis 元信息
        if session_service and session_id and trace_id:
            await session_service.save_latest_trace_id(session_id, trace_id)


_ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env_placeholders(value):
    """递归展开配置中的 ${ENV_NAME} 占位符（从环境变量取值，未设置置空）。"""
    if isinstance(value, str):
        return _ENV_PLACEHOLDER.sub(lambda m: os.getenv(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand_env_placeholders(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env_placeholders(v) for v in value]
    return value


def load_model_config(config_path: str = MODEL_CONFIG_PATH) -> dict:
    """加载模型配置（api_key 等敏感项写 ${ENV_NAME} 占位符，从 .env/环境变量注入）"""
    with open(config_path, "r", encoding="utf-8") as f:
        return _expand_env_placeholders(yaml.safe_load(f))


class _PatchedOpenAIChatModel(OpenAIChatModel):
    """OpenAIChatModel 补丁：结构化输出降级名单纳入泛型 openai.APIError。

    私有推理引擎（SGLang/vLLM 系）对 forced tool_choice 的 JSON schema
    编译 grammar 失败时，可能以非标准形态（如 200 + error body）抛
    openai.APIError 而非标准 400 BadRequestError，导致 agentscope 内置
    的四级 structured-output 降级链在第一级即中断，上下文压缩等
    结构化调用硬失败。将 APIError（BadRequestError 的父类）纳入降级
    名单后，forced 级失败会自动降级到无 tool_choice 的 "none" 级
    （不触发引擎 grammar 编译，靠提示词输出 JSON），绕开引擎 bug。
    """

    @classmethod
    def _get_structured_output_fallback_exceptions(cls):
        import openai
        return (openai.APIError,)

    def _call_api(self, model_name, messages, tools=None, tool_choice=None, **kwargs):
        # 请求出口全链路清洗：上下文里可能混入 bash 工具输出的控制字符
        # （\x00 null、\x1b ESC、二进制片段）或流式 chunk 切断的孤立代理。
        # 这些字符在 Python 3.13 的 JSON 解析器下会触发 "Unterminated string"
        # 400 错误，导致整轮对话中断——OpenSandbox bash 输出是最常见来源。
        # 此处原地清洗 Msg.content 与文本块，既保住本轮请求也顺带清理内存
        # 上下文，后续轮次不再复发
        _total_changed = 0
        try:
            for msg in messages or []:
                content = getattr(msg, "content", None)
                if isinstance(content, str):
                    cleaned = sanitize_text(content)
                    if cleaned != content:
                        msg.content = cleaned
                        _total_changed += 1
                elif isinstance(content, list):
                    for block in content:
                        text = getattr(block, "text", None)
                        if isinstance(text, str):
                            cleaned = sanitize_text(text)
                            if cleaned != text:
                                block.text = cleaned
                                _total_changed += 1
        except Exception:
            logger.debug("[chat_service] 模型请求前文本清洗跳过", exc_info=True)
        if _total_changed > 0:
            logger.info(
                "[chat_service] _PatchedOpenAIChatModel 清洗 %d 处消息内容 "
                "(控制字符/代理移除) —— 防止 Python 3.13 JSON 400",
                _total_changed,
            )
        return super()._call_api(model_name, messages, tools, tool_choice, **kwargs)


def create_model_from_config(model_config: dict, message_pair_id: str = ""):
    """根据配置创建模型实例（业务智能体流式对话用）。

    被 AgentRegistry 的 create_model_fn 调用，每次返回新实例。
    message_pair_id 非空时通过 client_kwargs 注入请求头
    app_serial_number: OIA-AGENTSCOPE-{message_pair_id}（意图识别/改写/编排
    走独立 AsyncOpenAI 客户端，经 trace_serial ContextVar 在 chat_complete
    出口注入同一流水号）。
    """
    provider = model_config.get("provider", "openai")
    base_url = model_config.get("base_url", "https://api.deepseek.com/v1")
    model_name = model_config.get("model_name", "deepseek-chat")
    api_key = model_config.get("api_key", "OPENAI_API_KEY")
    # 必须拷贝：model_config 是全局共享 dict（启动时读一次），
    # 直接引用后 pop 会把 context_size 从全局配置里永久删掉，
    # 导致第二次创建 model 起全部走 max_tokens 回退（阈值错乱）
    parameters = dict(model_config.get("parameters", {}))

    if not api_key:
        raise ValueError("环境变量未设置")

    if provider == "openai":
        credential = OpenAICredential(api_key=api_key, base_url=base_url)
        # 上下文窗口独立配置：优先 context_size（模型真实窗口，决定压缩阈值），
        # 缺省回退 max_tokens（兼容旧配置）。两者语义不同：
        # max_tokens 是单次输出上限，会作为请求参数发给 API；
        # context_size 只用于本地 token 估算与压缩触发判断。
        raw_ctx = parameters.pop("context_size", None) or model_config.get(
            "context_size",
        )
        max_tokens = parameters.get("max_tokens", 0)
        context_size = (
            int(raw_ctx)
            if raw_ctx
            else (int(max_tokens) if max_tokens else None)
        )
        # 每轮对话附加请求头：app_serial_number = OIA-AGENTSCOPE-{message_pair_id}
        client_kwargs = (
            {"default_headers": {
                "app_serial_number": f"OIA-AGENTSCOPE-{message_pair_id}"
            }}
            if message_pair_id else None
        )
        model = _PatchedOpenAIChatModel(
            credential=credential,
            model=model_name,
            stream=True,
            parameters=OpenAIChatModel.Parameters(**parameters),
            context_size=context_size,
            # vLLM 部署的 Qwen3 等模型默认开启 thinking，显式关闭，
            # 通过 extra_body 透传 chat_template_kwargs 到请求体
            extra_body={"chat_template_kwargs": {"enable_thinking": True,"reasoning_effort":"low"}},
            **({"client_kwargs": client_kwargs} if client_kwargs else {}),
        )
    else:
        raise ValueError(f"不支持的 provider: {provider}")

    return model


# 需要拦截并转发为 CUSTOM_COMPONENT 事件的组件类型
_COMPONENT_TYPES = {"chart", "volume_chart", "selectable_list", "confirm_action","feedback_chart"}


# 本地技能 ID → 中文短标签的懒加载缓存（skill_config.yml description）
_SKILL_CN_NAMES: Optional[Dict[str, str]] = None


def _skill_desc_label(desc: str) -> str:
    """从技能 description 派生中文短标签。

    优先冒号前短语（如"翻译与本地化：…"→"翻译与本地化"），其次逗号前
    短语，再不行截前 20 字；截断落在括号中间时掐掉未闭合的残段
    （如"…（qwen-image-"）。本地与 mng 技能的 description 共用。
    """
    head = re.split(r"[:：]", desc, 1)[0]
    if not 2 <= len(head) <= 16:
        head = re.split(r"[,，]", desc, 1)[0]
    return re.sub(r"[（(][^）)]*$", "", head[:20]).strip()


def _skill_cn_label(
    skill_id: str,
    extra_labels: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """技能 ID → 中文短标签。

    extra_labels 优先（本用户 merged_skills 派生的 name→中文短标签，
    覆盖 mng 动态技能——mng 中文名存于 merged_skills[].description）；
    未命中再查本地静态表（config/skill_config.yml）。均未命中返回
    None，由调用方回退英文 ID。
    """
    if extra_labels:
        label = extra_labels.get(skill_id)
        if label:
            return label
    global _SKILL_CN_NAMES
    if _SKILL_CN_NAMES is None:
        mapping: Dict[str, str] = {}
        try:
            with open(SKILL_CONFIG_PATH, "r", encoding="utf-8") as f:
                for item in (yaml.safe_load(f) or {}).get("skills", []):
                    if not isinstance(item, dict):
                        continue
                    sid = str(item.get("name") or "")
                    desc = str(item.get("description") or "").strip()
                    if not sid or not desc:
                        continue
                    head = _skill_desc_label(desc)
                    if head:
                        mapping[sid] = head
        except Exception:
            # 读取失败不缓存，下次调用重试；技能标题回退英文 ID 不影响主流程
            logger.warning("[chat_service] 加载技能中文标签失败", exc_info=True)
            return None
        _SKILL_CN_NAMES = mapping
    return _SKILL_CN_NAMES.get(skill_id)


def _tool_display_description(
    tool_name: Any,
    args_json: str,
    skill_labels: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """从工具调用累积入参中提取展示描述。

    优先取模型在入参里写的 description（工具签名约定 ≤10 字，超长截断）；
    缺失时按已知字段合成短标签：Bash 取命令首行、Read/Write/Edit 取文件名、
    Glob/Grep 取 pattern、技能加载取中文短标签（本用户 merged_skills 优先，
    本地静态 skill_config.yml 兜底，均未命中回退英文 ID）、query 类参数取
    前缀——保证 TOOL_CALL_END 事件总能给前端一个可读的折叠区标题（含
    agentscope 内置 skill 工具与 MCP 工具等加不了 description 参数的场景）。
    """
    try:
        obj = json.loads(args_json or "{}")
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("raw_input"), dict):
        merged = dict(obj["raw_input"])
        merged.update(
            {k: v for k, v in obj.items() if k != "raw_input"}
        )
        obj = merged
    desc = str(obj.get("description") or "").strip()
    if desc:
        return desc[:30]
    name = str(tool_name or "")

    def _first_line(value) -> str:
        text = str(value or "").strip()
        return text.splitlines()[0].strip() if text else ""

    if name == "Bash":
        command = _first_line(obj.get("command"))
        return command[:40] if command else None
    path = obj.get("file_path") or obj.get("path")
    if path:
        base = os.path.basename(str(path)) or str(path)
        verb = {"Read": "读取", "Write": "写入", "Edit": "编辑"}.get(name)
        return f"{verb} {base}"[:40] if verb else base[:40]
    pattern = obj.get("pattern")
    if pattern:
        verb = "查找" if name == "Glob" else "搜索"
        return f"{verb} {str(pattern)[:30]}".strip()
    for key in ("skill_name", "skill"):
        value = obj.get(key)
        if value:
            sid = str(value)
            label = _skill_cn_label(sid, skill_labels) or sid[:30]
            return f"加载技能 {label}".strip()
    query = obj.get("query")
    if query:
        return f"搜索 {str(query)[:30]}".strip()
    return None


def _remove_text_narration(summary: str, narration_texts: List[str]) -> str:
    """从编排 summary 中精确剔除已判定为过程旁白的文本块。

    summary 通常由本轮 text block 顺序拼接而成（块间可能多一个换行），
    每段旁白只删除首次出现的位置，避免误删最终回答里的相同表述；
    summary 额外包含、但未在正文流中出现的内容完整保留。
    """
    filtered = summary
    matched = False
    for text in narration_texts:
        if text and text in filtered:
            filtered = filtered.replace(text, "", 1)
            matched = True
    if not matched:
        return summary
    return re.sub(r"\n{3,}", "\n\n", filtered).strip()


def _extract_components_from_delta(delta: str):
    """从 TOOL_RESULT_TEXT_DELTA 的 delta 文本中提取组件 JSON。

    沿用原有逻辑：通过花括号匹配提取嵌套 JSON 对象，
    若 type 属于 _COMPONENT_TYPES 则生成 CUSTOM_COMPONENT 事件。
    """
    if not delta:
        return
    i = 0
    while i < len(delta):
        if delta[i] == "{":
            depth = 1
            j = i + 1
            while j < len(delta) and depth > 0:
                if delta[j] == "{":
                    depth += 1
                elif delta[j] == "}":
                    depth -= 1
                j += 1
            if depth == 0:
                try:
                    data = json.loads(delta[i:j])
                    if isinstance(data, dict) and data.get("type") == "feedback_chart":
                        yield {
                            "type": "FEEDBACK_COMPONENT",
                            "component": data,
                        }
                    elif isinstance(data, dict) and data.get("type") in _COMPONENT_TYPES:
                        yield {
                            "type": "CUSTOM_COMPONENT",
                            "component": data,
                        }
                except json.JSONDecodeError:
                    pass
                i = j
            else:
                i += 1
        else:
            i += 1


def _abort_reason_of(cancel_event: Any, redis_stopped: bool = False) -> str:
    """判定本轮中断来源，避免把所有取消都记成“用户中断”。

    - 取消信号已置位：取其归因（user / lease_lost / redis_failure）；
      老版本或测试传入的普通 Event 无归因，按用户停止兜底。
    - Redis 停止标志命中（跨 Pod /chat/stop）：也是用户主动停止。
    - 其余（取消信号未置位仍被取消）：客户端断连/外部取消，非用户主动点击。
    """
    if cancel_event is not None and cancel_event.is_set():
        return getattr(cancel_event, "reason", None) or "user"
    if redis_stopped:
        return "user"
    return "client_disconnect"


async def generate_response(
    orchestrator_service,
    messages: List[Dict[str, Any]],
    session_id: str = None,
    user_id: str = None,
    session_service=None,
    langfuse_service: LangfuseService = None,
    agent_id: Optional[str] = None,
    request=None,
    search_enabled: bool = True,
    skills: List[str] = None,
    knowledge_bases: List[str] = None,
    cancel_event: Optional[asyncio.Event] = None,
    workspace_manager: Any = None,
    run_id: Optional[str] = None,
    is_new_session: bool = False,
    user_department: str = "",
    user_name: str = "",
) -> AsyncGenerator[str, None]:
    """根据消息列表生成流式回复（多智能体编排版本）。

    主流程：加载历史 → 快照 → 根span → 输入敏感检测 → 执行编排 → 输出敏感检测 →
    推荐问题 → 持久化 → 文件检测 → trace收尾。
    中断处理：cancel_event 被 set 时主动 raise CancelledError，进入 finally 保证
    落库（保持 success=True；用户主动停止不算系统失败）+ flush trace + yield user_abort 事件。
    敏感拦截：输入为纯词典检测（在根 span 内执行，span 嵌套在本轮会话 trace 中），
    命中时 yield message_replace 事件并结束本轮、不持久化；final_output 命中敏感时
    yield message_replace 事件并跳过推荐问题，持久化与文件检测仍执行。
    """
    # 取消检查：本地 event（同 Pod /chat/stop set）或 Redis 停止标志
    # chat_stop:{session_id}:{run_id}，旧轮停止信号不作用于后续轮次。
    # Redis 查询按 monotonic 时间节流：同一秒内最多真实查询一次（缓存上次
    # 结果与时间戳）；本地 event 已 set 时直接 True 不查 Redis。
    # redis_client 缺失或 Redis 异常 → 仅本地判断，异常只告警一次避免刷屏。
    redis_client = (
        getattr(request.app.state, "redis_client", None)
        if request is not None else None
    )
    stop_key = f"chat_stop:{session_id}:{run_id}" if session_id and run_id else None
    _redis_warned = False
    _last_redis_check = 0.0
    _last_redis_stopped = False

    async def _cancelled() -> bool:
        nonlocal _redis_warned, _last_redis_check, _last_redis_stopped
        if cancel_event is not None and cancel_event.is_set():
            return True
        if redis_client is None or stop_key is None:
            return False
        now = time.monotonic()
        if now - _last_redis_check < 1.0:
            return _last_redis_stopped
        _last_redis_check = now
        try:
            _last_redis_stopped = bool(await redis_client.exists(stop_key))
            if _last_redis_stopped and cancel_event is not None and not cancel_event.is_set():
                # 通过 Redis 停止标志判定为用户主动停止：同步给本地信号打上
                # 归因，保证收尾时不会把它误记成系统中断
                cancel_event.set("user")
            return _last_redis_stopped
        except Exception:
            if not _redis_warned:
                logger.warning(
                    "[chat_service] 查询 Redis 停止标志失败", exc_info=True
                )
                _redis_warned = True
            return False

    # ① 加载历史（限 3 轮）并合并当前输入
    # 新建且无 data 附件的会话：历史必为空、快照必为空，跳过两次
    # 查询/扫描（由路由透传 is_new_session 标记，见 routes/chat.py）。
    # 带 data 块时保留既有逻辑——上传文件解析内容依赖会话上下文。
    skip_empty_preflight = is_new_session and not _contains_data_blocks(messages)
    if skip_empty_preflight:
        history_messages = []
        full_messages = messages
        logger.info(
            "[chat_service] 新会话无附件，跳过空历史与空快照 session=%s",
            session_id,
        )
    else:
        history_messages = await _load_history_messages(session_service, session_id)
        full_messages = history_messages + messages

    # 诊断日志：确认前端传入的 agent_id 与历史消息中记录的 agent_ids
    last_assistant_agent_ids = None
    for m in reversed(history_messages):
        if m.get("role") == "assistant":
            last_assistant_agent_ids = m.get("agent_ids") or []
            break
    logger.info(
        "[chat_service] 本轮请求 agent_id=%r session=%s 历史assistant agent_ids=%r",
        agent_id, session_id, last_assistant_agent_ids,
    )

    # 显式传入 agent_id 时记录与历史最后一轮的差异（便于排查智能体切换）。
    # 未传 agent_id 时不再从历史推断：不传即表示按当前输入重新走意图识别与编排，
    # 多轮上下文由会话历史注入保证（见 agent_state_store.inject_session_context）。
    inferred_agent_id = None
    for m in reversed(history_messages):
        if m.get("role") == "assistant":
            aids = m.get("agent_ids") or []
            if len(aids) == 1:
                inferred_agent_id = aids[0]
            break

    if agent_id and inferred_agent_id and agent_id != inferred_agent_id:
        logger.info(
            "[chat_service] 用户显式切换智能体：前端传入=%s 历史最后一轮=%s，"
            "使用前端传入的 agent_id session=%s",
            agent_id, inferred_agent_id, session_id,
        )

    final_output_parts: List[str] = []
    # 制度问答引用（从编排流 policy_qa_citations 事件累积，随 assistant 消息落库）
    collected_citations: List[dict] = []
    # 博查搜索来源统一总表：bocha_sum 事件按 citation_id 幂等合并、升序；
    # 仅出现新编号时向发送完整快照，落库与 SSE 共用这张总表
    collected_bocha_sum: List[dict] = []
    # 有序内容片段（随 assistant 消息落库 content_parts JSON 列）：
    # text part 来自正文流式 TEXT_BLOCK_DELTA（与组件保持真实穿插顺序），
    # custom_component part 来自工具结果流提取的组件；
    # 整轮无正文流（降级链路只发 summary）时结束时用 summary 兜底补 text
    collected_content_parts: List[dict] = []
    # 文本级旁白（后置改判）：TEXT_BLOCK_* 照常流式下发前端，同时按 reply_id
    # 记账块文本；model call 结束时若该轮有工具调用，补发一条
    # text_narration_reclassify（带 block_id 与完整文本），前端把已渲染的对应
    # 块挪进折叠区；后端同步从 content_parts 剔除这些块（text part 打 _bk
    # 内部标记，落库前在 _persist_conversation_history 统一剥离）。
    text_call_ledgers: Dict[str, dict] = {}
    narration_texts: List[str] = []
    call_seq = 0
    # 工具旁白描述提取状态：入参碎片按 tool_call_id 累积，名称从 START 事件记录
    # （TOOL_CALL_END 本身不带工具名）；CALL_END 时交给 _tool_display_description
    tool_call_args: Dict[str, str] = {}
    tool_call_names: Dict[str, str] = {}
    # 用户级技能中文标签（merged_skills 的 name→短标签，含 mng 动态技能：
    # mng 中文名存于 description）：首个工具调用出现时懒加载一次（缓存命中
    # 仅一次 Redis 读），供 TOOL_CALL_END 的技能描述合成优先于本地静态表
    user_skill_labels: Dict[str, str] = {}
    user_skill_labels_loaded = False

    async def _load_user_skill_labels() -> Dict[str, str]:
        """本用户 merged_skills 的 name→中文短标签（登录时已融合并缓存）。"""
        labels: Dict[str, str] = {}
        try:
            bundle = await load_config_bundle(user_id, redis_client)
            for item in bundle.get("merged_skills", []) or []:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("name") or "")
                desc = str(item.get("description") or "").strip()
                if not sid or not desc:
                    continue
                label = _skill_desc_label(desc)
                if label:
                    labels[sid] = label
        except Exception:
            # 加载失败仅影响技能标题回退英文 ID，不影响主流程
            logger.warning("[chat_service] 加载用户技能中文标签失败", exc_info=True)
        return labels

    def _collect_visible_text_delta(delta: str, block_key, reply_id: str = ""):
        if not delta:
            return
        rid = reply_id or None
        if (
            collected_content_parts
            and collected_content_parts[-1]["type"] == "text"
            and collected_content_parts[-1].get("_bk") == block_key
            # 并行编排时两个智能体同时产出文本：只有同 reply（且同块）
            # 才能合并，避免无账本（block_key 为 None）时跨智能体拼文本
            and collected_content_parts[-1].get("_rid") == rid
        ):
            collected_content_parts[-1]["content"] += delta
        else:
            part = {"type": "text", "content": delta}
            if block_key is not None:
                part["_bk"] = block_key
            if rid:
                part["_rid"] = rid
            collected_content_parts.append(part)

    def _group_parts_by_reply(parts: List[dict]) -> List[dict]:
        """按 reply_id 归组 content_parts（并行编排时各路正文按智能体聚拢）。

        落库/回放用的是"最终结果"而非实时交错画面：并行时两个智能体
        同时流式，按到达顺序会得到 A段1、B段1、A段2… 的历史记录，回放
        顺序混乱。归组后保持"智能体首次出现顺序 + 各自内部原序"，并把
        同一智能体被交错切开的相邻正文重新合并为一段；组件（图表/卡片）
        跟着所属智能体一起搬，不丢失穿插关系。
        单智能体轮次只有一个 reply，顺序不变（仅合并相邻正文段）。
        """
        buckets: Dict[str, List[dict]] = {}
        order: List[str] = []
        for part in parts:
            rid = ((part or {}).get("_rid") or "")
            if rid not in buckets:
                buckets[rid] = []
                order.append(rid)
            buckets[rid].append(part)
        grouped: List[dict] = []
        for rid in order:
            merged: List[dict] = []
            for part in buckets[rid]:
                if (
                    merged
                    and merged[-1].get("type") == "text"
                    and part.get("type") == "text"
                ):
                    merged[-1] = {
                        **merged[-1],
                        "content": merged[-1].get("content", "") + part.get("content", ""),
                    }
                else:
                    merged.append(dict(part))
            grouped.extend(merged)
        return grouped



    def _record_text_event(reply_id: str, event_type: str, payload: dict):
        ledger = text_call_ledgers[reply_id]
        if event_type == "TEXT_BLOCK_START" or ledger["current"] is None:
            ledger["blocks"].append({
                "block_id": str(payload.get("block_id") or ""),
                "text": "",
            })
            ledger["current"] = ledger["blocks"][-1]
        block = ledger["current"]
        if event_type == "TEXT_BLOCK_DELTA":
            block["text"] += payload.get("delta", "")
        elif event_type == "TEXT_BLOCK_END":
            ledger["current"] = None

    def _current_block_key(reply_id: str):
        ledger = text_call_ledgers.get(reply_id)
        if not ledger or ledger["current"] is None:
            return None
        return f"{ledger['seq']}:{ledger['current']['block_id']}"

    def _apply_reclassify(reply_id: str, ledger: dict):
        blocks = []
        demoted_keys = set()
        for block in ledger["blocks"]:
            if not block["text"]:
                continue
            blocks.append({
                "block_id": block["block_id"],
                "content": block["text"],
            })
            narration_texts.append(block["text"])
            demoted_keys.add(f"{ledger['seq']}:{block['block_id']}")
        if not blocks:
            return None
        # 同步剔除 content_parts 中已降级的文本块（组件与其余正文不动）；
        # 原地切片赋值保持同一 list 对象，敏感拦截处的整体重绑定不受影响
        collected_content_parts[:] = [
            p for p in collected_content_parts
            if p.get("_bk") not in demoted_keys
        ]
        return (
            "data: "
            + json.dumps({
                "type": "text_narration_reclassify",
                "reply_id": reply_id,
                "blocks": blocks,
            }, ensure_ascii=False)
            + "\n\n"
        )

    # 本轮编排流是否出现过 error 事件（前端文案兜底 + 落库兜底的触发标志）
    error_occurred = False
    model_blocked = False
    # error 事件实际下发给前端的文案（403 → 敏感提示，其余 → 通用兜底）；
    # 无输出轮落库时复用，保证会话历史与前端所见一致
    chosen_error_message = _FRIENDLY_ERROR_MESSAGE
    # 兜底输出：当无 summary 时（如 pipeline 失败终止、react 无 action 终止），
    # 用 pipeline_intercept.message / react_final.conclusion 作为 final_output，
    # 保证失败轮次也能持久化 assistant 消息
    final_fallback_parts: List[str] = []
    final_output = ""
    aborted = False
    # 中断归因（user / lease_lost / redis_failure / client_disconnect）：
    # 用于区分“用户主动停止”与系统原因导致的中断，避免文案与日志误判
    abort_reason: Optional[str] = None
    t0 = time.perf_counter()
    # 本轮提问时刻（请求到达时的北京时间字面值）：写入 user 行 timestamp，
    # 与 assistant 行的落库时刻（回答结束）区分开；格式与落库 now_str 一致
    round_start_str = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    ttft_ms = None
    # TTFT 起点：首个业务模型调用（MODEL_CALL_START）的事件到达时刻
    ttft_started_at = None
    aborted_at_ms = None

    # ② 快照工作目录（用于结束后检测新文件：{路径: (mtime, size)} 签名，
    #    同路径文件被重生成/覆盖也能识别为本轮产物）
    before_files: dict = {}
    # 本轮对话配对 id：user/assistant 消息与生成/上传文件共享
    message_pair_id = uuid.uuid4().hex
    # 设置本轮 trace 流水号：同任务上下文内的意图识别/改写/ReAct/汇总/
    # 推荐问题/围栏预检等 LLM 调用经 chat_complete 出口统一携带该头
    set_serial(f"OIA-AGENTSCOPE-{message_pair_id}")
    # 本轮运行时状态（agent_ids / success / token / 消费的上传文件 id）：
    # 每请求独立对象，替代 orchestrator 单例上的 last_* 属性，
    # 并发请求互不覆盖（修复上传文件绑定被竞态清零的问题）
    round_state = RoundState()

    # 会话标题预取：新会话首轮（历史无 user 消息）在流式开始即后台生成标题，
    # LLM 调用隐藏在流式期间完成（enable_thinking=False）；persist 确认本轮
    # 补写会话名后内联写回（详见 session_title_service）。预取未消费则取消，
    # 不留孤儿任务。历史里的空文本 user 行（纯文件轮）同样视作"已有首轮"，
    # 不会误触发。必须在 set_serial 之后创建：create_task 拷贝当前上下文，
    # 早于此处则预取任务里的标题调用带不上 app_serial_number 流水号。
    title_prefetch_task: Optional[asyncio.Task] = None
    if (
        session_service and session_id and user_id
        and not any(m.get("role") == "user" for m in history_messages)
    ):
        title_prefetch_task = start_title_prefetch(
            _extract_user_input(messages),
            lambda: "\n".join(final_output_parts),
            getattr(orchestrator_service, "_model_config", None),
        )

    history_task = None
    archive_task = None
    files_emitted = False

    async def persist_history():
        return await _persist_conversation_history(
            session_service, session_id, user_id,
            messages, final_output,
            upload_file_dao=getattr(
                request.app.state, "upload_file_dao", None
            ) if request is not None else None,
            message_pair_id=message_pair_id,
            citations=collected_citations,
            bocha_sum=collected_bocha_sum,
            content_parts=_group_parts_by_reply(collected_content_parts),
            round_state=round_state,
            round_start=round_start_str,
            model_config=getattr(orchestrator_service, "_model_config", None),
            title_prefetch=title_prefetch_task,
        )

    async def archive_files(persist_ids, completed_files=None):
        # 按智能体收窄产物白名单：本轮参与的全部 agent 都配置了专属白名单
        # 时生效（如 PPT 智能体只回 ppt/pptx/pdf/png，流程中间的 html/md/
        # 脚本不再下发前端与落库）；任一 agent 未配置则维持全局白名单。
        # 在执行时读取 round_state.agent_ids（编排已完成，列表为最终值）
        per_agent_whitelists = (
            getattr(orchestrator_service, "_orchestrator_params", {}) or {}
        ).get("artifact_whitelist_agents") or {}
        allowed = resolve_allowed_extensions(round_state.agent_ids, per_agent_whitelists)
        if allowed is not None:
            logger.info(
                "[chat_service] 本轮按智能体收窄产物白名单 agents=%r 允许=%r",
                round_state.agent_ids, sorted(allowed),
            )
        return [ev async for ev in _detect_and_emit_files(
            session_id, before_files, session_service,
            workspace_manager=workspace_manager,
            user_id=user_id or "",
            message_pair_id=message_pair_id,
            assistant_message_id=(persist_ids or {}).get("assistant_message_id"),
            restored_files=round_state.restored_files,
            completed_files=completed_files,
            allowed_extensions=allowed,
            delivered_files=round_state.delivered_files,
        )]

    # 输入围栏 403 预检任务（③.6 创建，与意图链路并行；None = 尚未创建）
    probe_task: Optional[asyncio.Task] = None
    # 新会话无附件时跳过空快照：before_files 保持 {}，轮末文件检测仍以
    # 空快照为 before，正常识别本轮新产物
    if session_id and not skip_empty_preflight:
        try:
            if workspace_manager is not None:
                before_files = await workspace_manager.list_session_files(user_id, session_id)
        except Exception:
            logger.warning("[chat_service] 快照 session 工作目录失败", exc_info=True)

    # ③ 根 span 包裹主体（保持活跃使子 span 自动嵌套）
    # 信息精简：历史仅留最近 2 条×500 字符（全文在 messages 表落库、
    # 模型视角上下文在 llm span 留底），当前轮输入保留全文
    # trace_id 由 message_pair_id 确定性派生（对齐 kb_search 模式）：
    # 显式 TraceContext 让 SDK 标 AS_ROOT，根 span 直接映射为 trace 记录
    # 本体（name/input/output 落库），不依赖服务端对裸根 span 的推断
    lang_trace_id = (
        derive_trace_id(message_pair_id)
        if (langfuse_service and langfuse_service.enabled)
        else None
    )
    # Langfuse USER 展示名：优先「姓名(id)」，既直观又保留唯一性（重名不合并、
    # 改名不分裂历史聚合）；未取到姓名时退回 user_id，保持原有行为。
    # 注意仅用于上报，业务 user_id（落库/鉴权/停止会话）仍用真实 id。
    langfuse_user = (
        f"{user_name}({user_id})" if user_name and user_id
        else (user_name or user_id)
    )
    root_span_ctx = (
        langfuse_service.start_span(
            "chat-response",
            input={
                "messages": [
                    {"role": m["role"], "content": str(m["content"])[:500]}
                    for m in history_messages[-2:]
                ] + messages,
                "session_id": session_id,
                "user_id": user_id,
            },
            trace_id=lang_trace_id,
            # trace 一级属性：UI 的 Users / Sessions 维度可查、可按用户聚合；
            # 根 span 活跃期间的所有子 span（改写/识别/编排/agent/工具）自动继承
            user_id=langfuse_user,
            session_id=session_id,
        )
        if langfuse_service and langfuse_service.enabled
        else _noop_ctx()
    )
    root_obs = None
    trace_emitted = False
    try:
        async with AsyncExitStack() as stream_stack:
            # 注册顺序保证嵌套流先关闭、根 span 最后退出，且都在消费任务中执行。
            root_obs = stream_stack.enter_context(root_span_ctx)
            # P0-3: 流首即下发 trace_id（确定性派生，span 活跃即必然存在），
            # 前端可立即关联反馈
            if lang_trace_id and root_obs is not None:
                trace_emitted = True
                yield f"data: {json.dumps({'type': 'trace_ready', 'trace_id': lang_trace_id})}\n\n"
                # 流首保存 trace_id（替代原 finalize 阶段保存，供反馈关联）
                if session_service and session_id:
                    try:
                        await session_service.save_latest_trace_id(session_id, lang_trace_id)
                    except Exception:
                        logger.warning("[chat_service] 流首保存 trace_id 失败", exc_info=True)
            # ③.5 用户输入敏感检测（纯词典，低延迟）。
            # 置于根 span 内执行，使 sensitive-dict-check span 嵌套在本轮会话
            # trace 中（而非形成独立 trace）；命中则以标准流式事件序列
            # （开始/正文/结束）下发拦截文案并结束本轮，
            # 不进入编排主流程，拦截轮照常落库（刷新会话可见）
            sens_input = await dict_check_sensitive(
                _extract_user_input(messages), stage="input"
            )
            if sens_input["blocked"]:
                for ev in _block_stream_events(
                    SENSITIVE_BLOCK_MESSAGE, message_pair_id
                ):
                    yield ev
                _safe_update_span(root_obs, {
                    "reply": "",
                    "session_id": session_id,
                    "user_id": user_id,
                    "sensitiveBlocked": True,
                    "blockedStage": "input",
                })
                # 拦截轮同样落库（用户输入 + 拦截文案），
                # 刷新会话后该轮可见；orchestration 未执行，
                # round_state.consumed_upload_ids 为空 → 不绑定上传文件
                await _persist_conversation_history(
                    session_service, session_id, user_id,
                    messages, SENSITIVE_BLOCK_MESSAGE,
                    upload_file_dao=getattr(
                        request.app.state, "upload_file_dao", None
                    ) if request is not None else None,
                    message_pair_id=message_pair_id,
                    round_state=round_state,
                    round_start=round_start_str,
                )
                return

            # ③.6 输入围栏（大模型 403 预检）：探测任务与意图链路（改写/
            # 识别/编排决策）并行执行，编排层在执行智能体前汇合检查
            # （事件 input_llm_403），命中时本层下发拦截文案并结束本轮
            # ——预检不再串行阻塞首屏。非 403 异常（超时/网络/5xx）一律
            # 放行，由 error 事件层的 403 替换兜底。
            probe_task = asyncio.create_task(
                _probe_llm_input_403(
                    orchestrator_service, _extract_user_input(messages)
                )
            )

            # ④ 执行编排主流程，实时透传 SSE 事件
            orchestration_stream = await stream_stack.enter_async_context(aclosing(orchestrator_service.run(
                full_messages,
                session_id=session_id,
                user_id=user_id,
                session_service=session_service,
                agent_id=agent_id,
                request=request,
                search_enabled=search_enabled,
                skills=skills or [],
                knowledge_bases=knowledge_bases or [],
                langfuse_service=langfuse_service,
                message_pair_id=message_pair_id,
                round_state=round_state,
                input_probe_task=probe_task,
                user_department=user_department,
            )))
            async for event_str in orchestration_stream:
                # 取消检查点：每个事件之间检测一次（LLM chunk 之间会回到本循环）
                if await _cancelled():
                    aborted = True
                    aborted_at_ms = int((time.perf_counter() - t0) * 1000)
                    raise asyncio.CancelledError()

                # 解析提前：error 事件需替换为友好文案后再透传
                payload = None
                if event_str.startswith("data: ") and event_str.endswith("\n\n"):
                    try:
                        payload = json.loads(event_str[6:].strip())
                    except Exception:
                        payload = None
                event_type = payload.get("type", "") if payload else ""
                # TTFT 口径：首个业务模型调用开始 → 首个模型输出（思考首块优先，
                # 无思考块时取首个正文增量）。起点不取 t0，避免把工作区准备/
                # 意图识别/上传同步算进模型首字；summary 是结束后的汇总，不作首 token。
                if ttft_ms is None:
                    if event_type == "MODEL_CALL_START" and ttft_started_at is None:
                        ttft_started_at = time.perf_counter()
                    elif ttft_started_at is not None and _compute_ttft_marker(event_type):
                        ttft_ms = int((time.perf_counter() - ttft_started_at) * 1000)

                reply_id = str(payload.get("reply_id") or "") if payload else ""
                if event_type == "MODEL_CALL_START" and reply_id:
                    # 防御异常事件序列：上一个 call 未结束时先按已有信息改判收尾
                    pending = text_call_ledgers.pop(reply_id, None)
                    if pending and pending["has_tool"]:
                        reclassify_ev = _apply_reclassify(reply_id, pending)
                        if reclassify_ev:
                            yield reclassify_ev
                    call_seq += 1
                    text_call_ledgers[reply_id] = {
                        "seq": call_seq, "blocks": [], "current": None,
                        "has_tool": False,
                    }
                if (
                    event_type in {
                        "TEXT_BLOCK_START", "TEXT_BLOCK_DELTA", "TEXT_BLOCK_END",
                    }
                    and reply_id in text_call_ledgers
                ):
                    # 仅记账不拦截：正文照常流式透传，性质由 call 结束时改判
                    _record_text_event(reply_id, event_type, payload)
                if event_type.startswith("TOOL_") and reply_id in text_call_ledgers:
                    text_call_ledgers[reply_id]["has_tool"] = True
                # 累积工具入参碎片与名称：TOOL_CALL_END 时提取/合成 description
                # （名称只在 CALL_START 记录：RESULT_START 晚于 CALL_END，记了也用不上）
                if event_type == "TOOL_CALL_START" and payload:
                    # 首个工具调用出现时懒加载用户级技能中文标签（一次 Redis 读）
                    if not user_skill_labels_loaded:
                        user_skill_labels_loaded = True
                        user_skill_labels = await _load_user_skill_labels()
                    tcid = str(payload.get("tool_call_id") or "")
                    if tcid and payload.get("tool_call_name"):
                        tool_call_names[tcid] = str(payload.get("tool_call_name"))
                if event_type == "TOOL_CALL_DELTA" and payload:
                    tcid = str(payload.get("tool_call_id") or "")
                    if tcid:
                        tool_call_args[tcid] = (
                            tool_call_args.get(tcid, "")
                            + str(payload.get("delta") or "")
                        )
                if event_type in {"MODEL_CALL_END", "REPLY_END"} and reply_id:
                    ledger = text_call_ledgers.pop(reply_id, None)
                    if ledger and ledger["has_tool"]:
                        reclassify_ev = _apply_reclassify(reply_id, ledger)
                        if reclassify_ev:
                            yield reclassify_ev

                if event_type == "input_llm_403":
                    # 输入围栏命中（预检与意图链路并行执行，编排层汇合检查
                    # 后以该标记事件交回本层）：下发标准拦截事件序列并落库
                    # 后结束本轮，与词典命中路径同构
                    for ev in _block_stream_events(
                        SENSITIVE_BLOCK_MESSAGE, message_pair_id
                    ):
                        yield ev
                    _safe_update_span(root_obs, {
                        "reply": "",
                        "session_id": session_id,
                        "user_id": user_id,
                        "sensitiveBlocked": True,
                        "blockedStage": "input-llm-403",
                    })
                    await _persist_conversation_history(
                        session_service, session_id, user_id,
                        messages, SENSITIVE_BLOCK_MESSAGE,
                        upload_file_dao=getattr(
                            request.app.state, "upload_file_dao", None
                        ) if request is not None else None,
                        message_pair_id=message_pair_id,
                        round_state=round_state,
                        round_start=round_start_str,
                    )
                    return
                if event_type == "error":
                    error_occurred = True
                    original_error = str(payload.get("message", ""))
                    logger.warning(
                        "[chat_service] 编排错误（前端已兜底）: %s",
                        original_error,
                    )
                    # 大模型 403（安全拦截）→ 敏感提示文案；其余 → 通用兜底文案。
                    # chosen_error_message 供无输出轮的落库兜底复用，保证
                    # 前端所见与会话历史记录一致
                    if _is_llm_403_error(original_error):
                        model_blocked = True
                        chosen_error_message = SENSITIVE_BLOCK_MESSAGE
                    else:
                        chosen_error_message = _FRIENDLY_ERROR_MESSAGE
                    yield (
                        "data: "
                        + json.dumps(
                            {
                                "type": "error",
                                "message": chosen_error_message,
                            },
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    )
                elif event_type == "bocha_sum":
                    # 统一出口：bocha_sum 事件不原样透传。按 citation_id 合并到
                    # 本轮总表（collected_bocha_sum），仅出现新编号时发送完整
                    # 快照；落库与 SSE 共用这张总表
                    merged_bocha = merge_bocha_snapshots(
                        collected_bocha_sum, payload.get("bocha_sum") or []
                    )
                    # 来源条目登记后不可变、编号只增不减，
                    # 长度增长 <=> 出现新 citation_id，故用长度比较做变更门控
                    if len(merged_bocha) != len(collected_bocha_sum):
                        collected_bocha_sum = merged_bocha
                        yield (
                            "data: "
                            + json.dumps(
                                {
                                    "type": "bocha_sum",
                                    "bocha_sum": collected_bocha_sum,
                                },
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                    else:
                        # 较旧/无变化快照：丢弃，避免前端覆盖式渲染回退
                        collected_bocha_sum = merged_bocha
                else:
                    if event_type == "summary" and narration_texts:
                        # summary 是最终全文，若原样透传会把已剔除的过程旁白
                        # 重新带回前端与落库；仅精确删除旁白块，保留额外答案
                        filtered_summary = _remove_text_narration(
                            str(payload.get("content", "")), narration_texts,
                        )
                        if filtered_summary != payload.get("content", ""):
                            payload["content"] = filtered_summary
                            event_str = (
                                "data: "
                                + json.dumps(payload, ensure_ascii=False)
                                + "\n\n"
                            )
                    # pipeline_intercept 消息内嵌 agent 原始错误文本（含引擎
                    # 报错细节），命中大模型 403 时替换为敏感提示文案再透传，
                    # 避免安全拦截原文直达前端；其余情况维持原样透传
                    if event_type == "pipeline_intercept" and _is_llm_403_error(
                        str(payload.get("message", ""))
                    ):
                        model_blocked = True
                        payload["message"] = SENSITIVE_BLOCK_MESSAGE
                        event_str = (
                            "data: "
                            + json.dumps(payload, ensure_ascii=False)
                            + "\n\n"
                        )
                    elif payload is not None and event_type.startswith("TOOL_"):
                        # 工具调用旁白：统一改写为 tool_narration 透传（原始
                        # 细分保存在 narration_type），前端折叠渲染、不进正文。
                        # 可视组件不在此列：CUSTOM_COMPONENT / FEEDBACK_COMPONENT
                        # 由下方解析段从原始 delta 提取后照常作为正文下发。
                        # 解析段用本行上方取好的 event_type（原值），不受改写影响
                        payload["type"] = "tool_narration"
                        payload["narration_type"] = event_type
                        if event_type == "TOOL_CALL_END":
                            # 后端代前端完成入参拼装与描述提取：模型写了
                            # description 用之，缺失则按已知字段合成短标签，
                            # 前端可直接渲染、无需自行累积解析入参 JSON
                            tcid = str(payload.get("tool_call_id") or "")
                            desc = _tool_display_description(
                                tool_call_names.pop(tcid, payload.get("tool_call_name")),
                                tool_call_args.pop(tcid, ""),
                                user_skill_labels,
                            )
                            if desc:
                                # description 前置为事件首字段：长事件行里
                                # 折叠标题一眼可见（不然后加键总排在末尾）
                                payload = {"description": desc, **payload}
                        event_str = (
                            "data: "
                            + json.dumps(payload, ensure_ascii=False)
                            + "\n\n"
                        )
                    yield event_str

                # 解析事件：提取 summary 收集输出 + 检测 CUSTOM_COMPONENT 并转发
                if payload is not None:
                    try:
                        if event_type == "summary":
                            final_output_parts.append(payload.get("content", ""))

                        if event_type == "TEXT_BLOCK_DELTA":
                            # 正文流式增量收为 text part：_bk 相同（同块）才合并，
                            # 跨块/跨 call 不并；后置改判时按 _bk 从
                            # content_parts 剔除已降级块
                            _collect_visible_text_delta(
                                payload.get("delta", ""),
                                _current_block_key(reply_id),
                                reply_id,
                            )

                        if event_type == "policy_qa_citations":
                            collected_citations.extend(payload.get("citations") or [])

                        # 兜底收集失败终止事件的文本（仅当无 summary 时才启用）
                        if event_type == "pipeline_intercept":
                            final_fallback_parts.append(payload.get("message", ""))
                        elif event_type == "react_final":
                            final_fallback_parts.append(payload.get("conclusion", ""))

                        if event_type == "TOOL_RESULT_TEXT_DELTA":
                            delta = payload.get("delta", "")
                            for component in _extract_components_from_delta(delta):
                                yield f"data: {json.dumps(component, ensure_ascii=False)}\n\n"
                                # 组件按 SSE 发生顺序记入 content_parts（type 区分
                                # custom_component / feedback_component，component 为本体）
                                collected_content_parts.append({
                                    "type": (
                                        "feedback_component"
                                        if component.get("type") == "FEEDBACK_COMPONENT"
                                        else "custom_component"
                                    ),
                                    "component": component.get("component"),
                                    # 归属智能体：并行归组时组件跟着所属
                                    # 智能体一起搬，图表不跑到别的回答里
                                    **({"_rid": reply_id} if reply_id else {}),
                                })
                    except Exception:
                        logger.debug("[chat_service] 事件解析跳过", exc_info=True)

            final_output = "\n".join(final_output_parts).strip()
            # 无 summary 时用失败终止事件文本兜底，保证失败轮次也有 assistant 记录
            if not final_output:
                final_output = "\n".join(p for p in final_fallback_parts if p).strip()
            # 报错轮兜底：无任何输出时用（按 403 分流后的）文案落库，保证
            # 会话历史该轮不空白；success=False 由编排层派生
            if not final_output and error_occurred:
                final_output = chosen_error_message

            # content_parts 兜底：整轮没有任何可见正文 text part（降级链路只发
            # summary，或全部文本被改判为旁白）时，用 final_output 补一个 text
            # part，保证不缺正文
            if final_output and not any(
                p.get("type") == "text" and p.get("content")
                for p in collected_content_parts
            ):
                collected_content_parts.append({
                    "type": "text",
                    "content": final_output,
                })

            # 编排流结束后的取消检查（避免后续步骤继续执行）
            if await _cancelled():
                aborted = True
                aborted_at_ms = int((time.perf_counter() - t0) * 1000)
                raise asyncio.CancelledError()

            # 安全敏感检测：编排输出 final_output（推荐问题生成之前）
            # 命中则发送 message_replace 事件并跳过推荐问题（停止后续流式输出）；
            # 持久化与文件检测仍执行，保证会话数据完整；
            # 服务未配置或异常时兜底放行，不影响主流程
            output_blocked = False
            if final_output:
                sens_result = await check_sensitive(final_output, stage="output")
                if sens_result["blocked"]:
                    output_blocked = True
                    final_output = SENSITIVE_BLOCK_MESSAGE
                    collected_content_parts = [{
                        "type": "text",
                        "content": SENSITIVE_BLOCK_MESSAGE,
                    }]
                    replace_event = build_message_replace_event(sens_result, stage="output")
                    yield f"data: {json.dumps(replace_event, ensure_ascii=False)}\n\n"

                elif not model_blocked:
                    # 检测过程中可能收到停止信号。上轮状态一直保留到本轮放行。
                    # 注意：source=client-fallback（敏感服务不可用）不应阻止
                    # agent_state 落库——否则模型下一轮 context 为空，多轮对话断裂。
                    # 输出既已放行给用户，agent_state 理应同步保存。
                    if await _cancelled():
                        aborted = True
                        aborted_at_ms = int((time.perf_counter() - t0) * 1000)
                        raise asyncio.CancelledError()
                    for aid, snapshot in round_state.final_states.items():
                        await persist_agent_state(session_service, session_id, user_id, aid, snapshot)
                    logger.info(
                        "[chat_service] agent_state 已落库 session=%s agents=%s",
                        session_id, list(round_state.final_states.keys()),
                    )
            round_state.final_states.clear()

            # ⑤ 编排流结束立即生成推荐问题（前置，让前端尽快拿到）
            if not output_blocked:
                async for ev in _emit_recommended_questions(
                    orchestrator_service, messages, final_output, langfuse_service,
                    user_id=langfuse_user, session_id=session_id,
                ):
                    yield ev

            # ⑥ 持久化对话历史（用户输入 + 智能体输出）+ 回填上传文件 message_id
            history_task = asyncio.create_task(persist_history())
            persist_ids = await asyncio.shield(history_task)
            archive_task = asyncio.create_task(archive_files(persist_ids))
            for ev in await asyncio.shield(archive_task):
                files_emitted = True
                yield ev

            # 更新根 span 输出（context manager 退出时自动 end）
            _safe_update_span(root_obs, {
                "reply": final_output,
                "session_id": session_id,
                "user_id": user_id,
                "ttftMs": ttft_ms,
                "totalMs": int((time.perf_counter() - t0) * 1000),
                "aborted": aborted,
                "abortedAtMs": aborted_at_ms,
                "sensitiveBlocked": output_blocked,
            })
    except asyncio.CancelledError:
        # 后置改判方案下文本已流式下发；中断时未判定块保持已见状态（正文）
        # 中断时吞掉 CancelledError，进入 finally 做清理（不重新 raise，让流优雅结束）
        aborted = True
        abort_reason = _abort_reason_of(cancel_event, _last_redis_stopped)
        if aborted_at_ms is None:
            aborted_at_ms = int((time.perf_counter() - t0) * 1000)
        # 仅“用户主动停止”记为用户中断；租约丢失/Redis 抖动/客户端断连属系统原因，
        # 单独告警，避免事后被误读成用户点了停止
        if abort_reason == "user":
            logger.info(f"[chat_service] 会话被用户中断 session={session_id}")
        else:
            logger.warning(
                f"[chat_service] 会话异常中断 session={session_id} reason={abort_reason}"
            )
    except Exception:
        # 兜底：主链路未预期异常此前会裸断流（无 error 事件、无总结、无 user_abort）。
        # 吞掉异常复用中断收尾：finalize 落库已产出内容，finally 发 user_abort 事件
        logger.exception(f"[chat_service] 会话内部异常 session={session_id}")
        round_state.success = False
        aborted = True
        abort_reason = "internal_error"
        if aborted_at_ms is None:
            aborted_at_ms = int((time.perf_counter() - t0) * 1000)
    finally:
        round_state.final_states.clear()
        # 输入围栏预检任务收尾：编排层已消费的会先完成；未完成的取消，
        # 已完成未取消的取出异常，避免 "Task exception was never retrieved"
        if probe_task is not None:
            if not probe_task.done():
                probe_task.cancel()
            elif not probe_task.cancelled():
                probe_task.exception()

        # 中断时也落库：success 强制 False（round_state 为每请求独立对象，
        # 但中断轮答案被截断，语义上应为失败，仍补 UPDATE 强制标记）
        if aborted:
            async def finalize_stopped_round():
                nonlocal history_task, final_output
                # 中断兜底：优先落用户已经在界面上看到的内容，保证本轮一定
                # 写出非空 assistant 正文。final_output 为空时
                # _persist_conversation_history 会跳过 assistant 行，导致该轮
                # message_pair_id 在库中只有 user 行、没有 assistant 行，
                # 前端点赞点踩命中 0 行直接 404（对不上"用户已停止"那轮）。
                # 优先级：已有输出 → summary 片段 → 失败终止事件文本 →
                #        已流式产出的正文片段 → 兜底文案
                if not final_output:
                    final_output = "\n".join(final_output_parts).strip()
                if not final_output:
                    final_output = "\n".join(p for p in final_fallback_parts if p).strip()
                if not final_output:
                    final_output = "\n".join(
                        p.get("content", "")
                        for p in _group_parts_by_reply(collected_content_parts)
                        if p.get("type") == "text"
                    ).strip()
                if not final_output:
                    final_output = "已停止生成。"
                # content_parts 兜底：中断轮若一条正文 text part 都没有（只收到
                # 组件或什么都没有），用 final_output 补一条，保证前端回放该轮
                # 正文不缺失（与正常轮 1257-1263 行兜底同构）
                if not any(
                    p.get("type") == "text" and p.get("content")
                    for p in collected_content_parts
                ):
                    collected_content_parts.append({
                        "type": "text",
                        "content": final_output,
                    })
                # 用户主动停止不算系统失败，保持 success=True（语义：系统正常执行，
                # 只是被人为中断）。前端凭 content="已停止生成" 或 user_abort 事件感知。
                if history_task is None:
                    history_task = asyncio.create_task(persist_history())
                ids = await history_task
                # Redis 租约丢失也会触发取消：旧持有者不得归档新一轮的工作区。
                from app.services.chat_runtime import current_chat_run
                from app.services.redis_lease import decode
                owner = current_chat_run.get()
                if redis_client is not None and owner is not None:
                    try:
                        token = decode(await asyncio.wait_for(redis_client.get(f"chat_run:{session_id}"), timeout=5))
                    except Exception:
                        logger.warning("[chat_service] 中断归档无法确认会话租约", exc_info=True)
                        return []
                    if owner != (session_id, token):
                        return []
                if files_emitted:
                    return []
                if archive_task is not None:
                    return await archive_task
                if (ids or {}).get("assistant_message_id") and round_state.completed_files:
                    return await archive_files(ids, round_state.completed_files.copy())
                # 中断轮没生成任何文件时，正常轮由 archive_files 下发的
                # files_generated 事件会被跳过；这里补发一个空 files 的同名事件，
                # 前端凭其中的 message_pair_id 才能立即为本轮绑定点赞点踩
                # （否则刚中断时点不了，只能刷新会话详情后从库里取）。
                return [
                    f"data: {json.dumps({'type': 'files_generated', 'files': [], 'message_pair_id': message_pair_id}, ensure_ascii=False)}\n\n"
                ]

            # 本地检查点和路由 watcher 可能先后收到同一次停止。等待同一个收尾任务，
            # 避免第二次取消把“已保存消息”与“归档文件”截断在两步之间。
            finishing = asyncio.create_task(finalize_stopped_round())
            while not finishing.done():
                try:
                    await asyncio.shield(finishing)
                except asyncio.CancelledError:
                    continue
            for ev in finishing.result():
                yield ev

        # ⑧ trace 收尾（保证 span 已 end + flush）
        async for ev in _finalize_trace(
            langfuse_service, root_obs, session_service, session_id,
            already_emitted=trace_emitted,
        ):
            yield ev

        # 中断时给前端发送 user_abort 事件：仅用户主动停止显示“用户已停止”，
        # 租约丢失/Redis 抖动/客户端断连等系统原因用统一异常文案，并带上归因
        if aborted:
            abort_event = {
                "type": "user_abort",
                "session_id": session_id,
                "reason": abort_reason or "user",
                "message": (
                    "用户已停止" if (abort_reason or "user") == "user"
                    else "会话异常中断，请重试"
                ),
            }
            yield f"data: {json.dumps(abort_event, ensure_ascii=False)}\n\n"
