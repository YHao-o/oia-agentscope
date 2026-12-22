"""LibreOffice headless 转换服务（宿主侧共用基础设施）。

docx/xlsx/pptx → PDF 工具与上传解析的 .doc/.xls/.ppt → 新格式升级
共用本模块。沙箱不装 LibreOffice：转换全部发生在宿主进程——内存与
镜像体积可控、参数在本模块固化，不再由模型在沙箱里摸索命令行。

并发隔离：每次转换使用独立临时目录与 UserInstallation profile，
多个请求并发时不会互抢 profile 导致 soffice 启动失败。
"""
import asyncio
import logging
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

SOFFICE_BIN = "soffice"
SOFFICE_TIMEOUT = 180  # 单次转换超时（秒）


class SofficeError(RuntimeError):
    """转换失败（soffice 存在但未产出目标文件，或转换超时）。"""


class SofficeUnavailable(SofficeError):
    """环境未安装 soffice 可执行文件（LibreOffice 缺失）。"""


def _run_soffice(cmd: list) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=SOFFICE_TIMEOUT
        )
    except FileNotFoundError:
        raise SofficeUnavailable(f"未找到 {SOFFICE_BIN} 可执行文件（未安装 LibreOffice）")
    except subprocess.TimeoutExpired:
        raise SofficeError(f"LibreOffice 转换超时（超过 {SOFFICE_TIMEOUT} 秒）")


def convert_bytes(data: bytes, target_ext: str, src_name: str = "source.bin") -> bytes:
    """同步把 Office 文档 bytes 转换为目标格式 bytes（阻塞，经 to_thread 调用）。

    src_name 必须带源扩展名——soffice 依此选择加载过滤器；
    target_ext 形如 ".pdf" / ".docx"（soffice 按文档类型自动选导出过滤器）。

    Raises:
        SofficeUnavailable: 环境无 soffice
        SofficeError: 转换失败或超时
    """
    target = target_ext.lower().lstrip(".")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = work / src_name
        src.write_bytes(data)
        cmd = [
            SOFFICE_BIN,
            "--headless",
            "--norestore",
            "--nolockcheck",
            f"-env:UserInstallation={(work / 'lo_profile').as_uri()}",
            "--convert-to",
            target,
            "--outdir",
            str(work),
            str(src),
        ]
        proc = _run_soffice(cmd)
        # soffice 以输入文件主名命名产物（source.doc → source.pdf）
        produced = src.with_suffix(f".{target}")
        if not produced.is_file():
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise SofficeError(
                f"LibreOffice 未生成 .{target}（exit={proc.returncode}）："
                f"{detail or '无输出'}"
            )
        return produced.read_bytes()


async def aconvert_bytes(
    data: bytes, target_ext: str, src_name: str = "source.bin"
) -> bytes:
    """convert_bytes 的异步包装（线程池执行，不阻塞事件循环）。"""
    return await asyncio.to_thread(convert_bytes, data, target_ext, src_name)
