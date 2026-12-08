"""上传原件本地持久化存储。

原件不落数据库，按 ``{UPLOAD_ORIGINALS_DIR}/{session_id}/{file_id}{ext}``
存放。用途：
- 每轮问答前同步到沙箱 ``uploads_raw/``，供模型按需读取；
- ReadDoc / ReadXls 工具读取 .doc / .xls 老格式原件。

存储失败只告警不阻断上传与解析（降级为仅解析文本模式）。
"""
import asyncio
import logging
import re
from pathlib import Path
from typing import Optional

from app.config import UPLOAD_ORIGINALS_DIR

logger = logging.getLogger(__name__)

_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


def _safe_segment(value: str) -> str:
    """路径段安全化：仅保留字母数字、下划线、点和短横线。"""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:128]
    return cleaned or "unknown"


def _original_path(session_id: str, file_id: int, filename: str) -> Path:
    suffix = Path(filename or "").suffix.lower()
    if not _SUFFIX_RE.match(suffix):
        suffix = ""
    return Path(UPLOAD_ORIGINALS_DIR) / _safe_segment(session_id) / f"{int(file_id)}{suffix}"


def enabled() -> bool:
    return bool(UPLOAD_ORIGINALS_DIR)


async def save_original(
    session_id: str, file_id: int, filename: str, content: bytes
) -> bool:
    """保存上传原件；目录未配置或写入失败返回 False。"""
    if not enabled() or not content:
        return False
    path = _original_path(session_id, file_id, filename)
    try:
        await asyncio.to_thread(_write_bytes, path, content)
        return True
    except Exception:
        logger.warning(
            "[upload-original] 保存原件失败 session=%s file_id=%s",
            session_id, file_id, exc_info=True,
        )
        return False


async def load_original(
    session_id: str, file_id: int, filename: str
) -> Optional[bytes]:
    """读取上传原件；不存在或读取失败返回 None。"""
    if not enabled():
        return None
    path = _original_path(session_id, file_id, filename)
    try:
        return await asyncio.to_thread(path.read_bytes)
    except FileNotFoundError:
        return None
    except Exception:
        logger.warning(
            "[upload-original] 读取原件失败 session=%s file_id=%s",
            session_id, file_id, exc_info=True,
        )
        return None


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
