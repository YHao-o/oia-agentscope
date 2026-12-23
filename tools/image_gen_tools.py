"""
Qwen 图像生成（qwen-image-2.1-turbo）工具

宿主侧调用内网 OpenAI 兼容图像生成服务（POST /v1/images/generations），
将生成的图片写入会话工作区，由既有 files_generated 快照差分检测捕获，
用户可经 /files/{session_id}/{path} 下载，本模块不感知该链路。

安全性设计（对齐 bocha_search_tools）：
- API key 只存在于宿主进程环境变量（QWEN_IMAGE_API_KEY），不注入沙箱，模型不可见。
- 权限控制：mng 下发 permissions.skill_blacklist 含 image_gen 时，
  workspace_assembler 不注入本工具（双通道：工具不进 Toolkit、技能 loader 移除）。
- 全局流水号：请求头带 app_serial_number（对话链路 ContextVar 出口注入，
  与其他模型调用同链路追踪）。

入参约束（服务端能力为 n 1-6 / 宽高至 8000，此处收紧）：
- response_format 固定 b64_json，不作为工具参数暴露。
- n 限制 1-4（超出钳制到边界并在返回文本中说明）。
- size 格式 "WxH"（字母 x），宽高各 1-2048，默认 1024x1024。
- 图生图：image_paths 传会话工作区相对路径（1-10 张），宿主侧经
  read_file_bytes 闭包读取（HTTP 文件通道，不受命令输出上限影响），
  按扩展名映射 MIME 后拼 data URI 传服务端 image 字段；
  单张原图 ≤10MB（服务端限制，宿主侧前置校验）。

出参解析：响应 data 数组，每项含 b64_json（Base64 编码图片），
解码后经 write_file 闭包落盘（走 checkpoint 包装，支持中断轮恢复），
不把 Base64 内容回传给模型。
"""
import asyncio
import base64
import logging
import os
import re
from datetime import datetime
from typing import Awaitable, Callable, Optional

import httpx
from agentscope.message import TextBlock
from agentscope.tool import FunctionTool, ToolChunk

from app.config import QWEN_IMAGE_API_BASE, QWEN_IMAGE_API_KEY
from app.services.trace_serial import get_serial

logger = logging.getLogger(__name__)

# 模型名固定（内网服务仅提供该模型）
QWEN_IMAGE_MODEL = "qwen-image-2.1-turbo"

# 工具内部请求超时（秒）：图像生成耗时远高于搜索，放宽到 120s
_QWEN_IMAGE_TIMEOUT = 120

# n 的上限（服务端支持 1-6，按需求收紧到 4）
_MAX_IMAGES = 4

# size 上限：宽高各 1-2048 像素（服务端支持至 8000，收紧防止单图过大）
_MAX_SIDE = 2048

# size 合法格式：数字 x 数字（字母 x，与文档一致，不用 *）
_SIZE_RE = re.compile(r"^(\d{1,5})x(\d{1,5})$")

# 产物子目录（工作区相对路径；png 在 files_generated 白名单内）
_OUTPUT_DIR = "generated_images"

# 图生图参考图上限（服务端限制 1-10 张）
_MAX_REF_IMAGES = 10

# 单张参考图原图大小上限（服务端限制 10MB）
_MAX_REF_BYTES = 10 * 1024 * 1024

# 扩展名 → MIME（data URI 前缀用）；未识别扩展名按 png 兜底
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _build_result(text: str) -> ToolChunk:
    """构造 ToolChunk 结果。"""
    return ToolChunk(content=[TextBlock(text=text)], is_last=True)


def _check_rel_path(path: str) -> Optional[str]:
    """校验工作区相对路径，非法返回 None，合法返回规整后的相对路径。

    规则与 app/routes/files.py / md_export_tools 一致：
    禁止绝对路径、.. 越权与反斜杠转义。
    """
    rel = (path or "").replace("\\", "/").lstrip("/")
    if os.path.isabs(path) or rel.startswith("..") or "/.." in rel or rel == "..":
        return None
    return rel or None


def _parse_size(size: str) -> tuple[int, int] | None:
    """解析并校验 size，合法返回 (width, height)，非法返回 None。"""
    m = _SIZE_RE.match((size or "").strip())
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if not (1 <= w <= _MAX_SIDE and 1 <= h <= _MAX_SIDE):
        return None
    return w, h


def create_image_gen_tool(
    write_file: Callable[[str, bytes], Awaitable[None]],
    read_file_bytes: Callable[[str], Awaitable[bytes]],
) -> FunctionTool:
    """创建图像生成 FunctionTool（文生图 / 图生图）。

    Args:
        write_file: async (rel_path, bytes) -> None，向会话工作区写入
                    二进制内容（workspace_assembler 的 write_export 闭包，
                    内部经 checkpoint 包装）
        read_file_bytes: async (rel_path) -> bytes，从会话工作区读取二进制
                    内容（图生图参考图；adapter.read_bytes 的 HTTP 通道包装）
    """

    async def generate_image(
        prompt: str = "",
        size: str = "1024x1024",
        n: int = 1,
        image_paths: list[str] | str | None = None,
        description: str = "",
    ) -> ToolChunk:
        """调用图像生成模型（qwen-image-2.1-turbo）生成图片并保存到会话工作区。

        当用户需要创建、绘制、生成图片（插画、海报、示意图等）时调用此工具；
        传入 image_paths 时为图生图（基于参考图片生成），不传为文生图。
        生成的图片会自动保存为文件供用户查看和下载，工具返回文件路径列表。

        Args:
            prompt: 图片内容的描述文本（正向提示词），支持中英文，尽量具体明确
            size: 图片尺寸，格式为"宽x高"如"1024x1024"（字母x，宽高各不超过2048）
            n: 生成图片张数，1-4，默认 1
            image_paths: 图生图参考图的工作区相对路径，1-10 张，
                         如 "uploads_raw/photo.png" 或 ["uploads_raw/a.png", "generated_images/img_xxx.png"]，
                         支持用户上传的图片（需先恢复原件）或本会话已生成的图片
            description: 一句话说明本次生成图片的用途（不超过 10 字），将展示给用户
        """
        # prompt 空参防御：默认值 + 空串校验（与 bocha 空 query 同策略）
        if not prompt or not prompt.strip():
            return _build_result(
                "图片描述为空。请携带明确的图片描述（prompt 参数）重新调用本工具。"
            )

        if not QWEN_IMAGE_API_KEY:
            return _build_result("图像生成服务未配置，请联系管理员。")

        # size 校验：格式或范围非法时返回提示，让模型修正后重试
        parsed = _parse_size(size)
        if parsed is None:
            return _build_result(
                f'图片尺寸非法：{size!r}。格式为"宽x高"（字母x，如"1024x1024"），'
                f"宽和高各自为 1-{_MAX_SIDE} 的整数。"
            )

        # n 钳制到 1-4（模型偶发越界传参，钳制优于报错重试）
        clamped = False
        try:
            n_val = int(n)
        except (TypeError, ValueError):
            n_val = 1
        if n_val < 1:
            n_val, clamped = 1, True
        elif n_val > _MAX_IMAGES:
            n_val, clamped = _MAX_IMAGES, True

        # 图生图参考图：读取工作区文件 → data URI 列表（不传则纯文生图）
        image_refs: list[str] = []
        if image_paths:
            if isinstance(image_paths, str):
                paths = [image_paths]
            else:
                paths = list(image_paths)
            if not paths:
                return _build_result(
                    "image_paths 为空。请传入 1-10 个工作区相对路径，"
                    "或省略该参数进行纯文生图。"
                )
            if len(paths) > _MAX_REF_IMAGES:
                return _build_result(
                    f"参考图最多 {_MAX_REF_IMAGES} 张，当前传入 {len(paths)} 张，"
                    "请筛选最关键的图片后重试。"
                )
            for p in paths:
                rel = _check_rel_path(str(p))
                if rel is None:
                    return _build_result(
                        f"参考图路径非法（禁止绝对路径或 .. 越权）：{p}。"
                        "请传会话工作区相对路径，如 uploads/photo.png。"
                    )
                try:
                    image_bytes = await read_file_bytes(rel)
                except Exception as e:
                    logger.warning("[image_gen] 读取参考图失败 %s: %s", rel, e)
                    return _build_result(
                        f"读取参考图失败：{rel}。请确认文件存在于会话工作区"
                        "（用户上传的图片需先通过 restore_upload_original "
                        "恢复原件到 uploads_raw/），或用 Glob 工具确认路径后重试。"
                    )
                if len(image_bytes) > _MAX_REF_BYTES:
                    return _build_result(
                        f"参考图 {rel} 超过 10MB 上限"
                        f"（当前 {len(image_bytes) / 1024 / 1024:.1f}MB），"
                        "请更换较小的图片。"
                    )
                ext = os.path.splitext(rel)[1].lower()
                mime = _MIME_BY_EXT.get(ext, "image/png")
                b64 = base64.b64encode(image_bytes).decode("ascii")
                image_refs.append(f"data:{mime};base64,{b64}")

        url = QWEN_IMAGE_API_BASE.rstrip("/") + "/v1/images/generations"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {QWEN_IMAGE_API_KEY}",
            # 内网网关按 Host 路由：生图服务登记在 localhost 下
            "Host": "localhost",
        }
        # 全局流水号：与业务对话 LLM 调用同一绑定方式（ContextVar 出口注入，
        # 对话轮内自动继承）；非对话链路调用时无流水号，按约定不带该头
        if serial := get_serial():
            headers["app_serial_number"] = serial
        payload = {
            "model": QWEN_IMAGE_MODEL,
            "prompt": prompt.strip(),
            "size": size.strip(),
            "n": n_val,
            # 固定 b64_json：内网服务仅该格式可稳定返回（url 模式地址不可达）
            "response_format": "b64_json",
        }
        if image_refs:
            # 图生图：API image 字段接受 string/array（data URI），统一传数组
            payload["image"] = image_refs

        try:
            async with httpx.AsyncClient(timeout=_QWEN_IMAGE_TIMEOUT) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            logger.warning("[image_gen] 生成请求超时（%ss）", _QWEN_IMAGE_TIMEOUT)
            return _build_result("图片生成请求超时，请稍后重试或减少生成张数。")
        except Exception as e:
            logger.warning("[image_gen] 生成网络异常: %s", e)
            return _build_result(f"图片生成网络异常: {e}")

        if resp.status_code != 200:
            logger.warning(
                "[image_gen] 接口返回错误: HTTP %s - %s",
                resp.status_code, resp.text[:200],
            )
            return _build_result(f"图片生成接口返回错误: HTTP {resp.status_code}")

        try:
            data = resp.json()
        except Exception:
            logger.warning("[image_gen] 响应解析失败")
            return _build_result("图片生成响应解析失败，请稍后重试。")

        # 出参：data 数组，每项含 b64_json
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            logger.warning("[image_gen] 响应无有效 data 数组: %s", str(data)[:200])
            return _build_result("图片生成服务未返回结果，请稍后重试。")

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        saved: list[str] = []
        for i, item in enumerate(items, start=1):
            b64 = item.get("b64_json") if isinstance(item, dict) else None
            if not b64:
                continue
            try:
                image_bytes = base64.b64decode(b64)
            except Exception:
                logger.warning("[image_gen] 第 %s 张图片 Base64 解码失败", i)
                continue
            suffix = f"_{i}" if len(items) > 1 else ""
            rel_path = f"{_OUTPUT_DIR}/img_{timestamp}{suffix}.png"
            await write_file(rel_path, image_bytes)
            saved.append(rel_path)

        if not saved:
            return _build_result("图片生成失败：响应中无有效的图片数据，请稍后重试。")

        lines = [f"已成功生成 {len(saved)} 张图片（{size.strip()}），文件已保存："]
        lines.extend(f"- {p}" for p in saved)
        if clamped:
            lines.append(
                f"（注意：请求的张数超出上限，已按最大值 {_MAX_IMAGES} 张生成）"
            )
        if image_refs:
            lines.append(
                f"（本次为图生图：已基于 {len(image_refs)} 张参考图生成）"
            )
        lines.append(
            "图片文件已保存到会话工作区，用户可在对话中查看和下载。"
            "请基于本次生成结果继续回复，不要编造图片内容之外的细节。"
        )
        return _build_result("\n".join(lines))

    return FunctionTool(
        func=generate_image,
        name="generate_image",
        description=(
            "调用图像生成模型（qwen-image-2.1-turbo）生成图片并自动保存为文件"
            "供用户查看和下载。支持两种模式：文生图（只传 prompt 文字描述）"
            "和图生图（额外传 image_paths 指定 1-10 张工作区参考图，"
            "基于参考图生成新图）。当用户需要创建、绘制、生成、改图、"
            "仿图（插画、海报、示意图、配图等）时调用此工具。"
        ),
    )
