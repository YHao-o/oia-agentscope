"""上传原件读取工具：.doc（antiword）与 .xls（xlrd）。

只允许读取沙箱工作区 ``uploads_raw/`` 下的上传原件。.docx/.xlsx 已由
MinerU 解析成 ``uploads/`` 下的 Markdown，无需本工具。
"""
import logging
import shlex

from agentscope.message import TextBlock
from agentscope.tool import FunctionTool, ToolChunk

from app.utils.event_serialization import sanitize_text

logger = logging.getLogger(__name__)

_MAX_OUTPUT_CHARS = 20000
_XLS_SCRIPT_PATH = "/tmp/cia_read_xls.py"

_XLS_SCRIPT = '''import sys

import xlrd

path = sys.argv[1]
max_rows = int(sys.argv[2]) if len(sys.argv) > 2 else 200
sheet_name = sys.argv[3] if len(sys.argv) > 3 else ""

try:
    book = xlrd.open_workbook(path, on_demand=True)
except Exception as exc:
    print(f"读取 .xls 失败：{exc}", file=sys.stderr)
    sys.exit(1)

names = book.sheet_names()
if sheet_name:
    if sheet_name not in names:
        print(f"工作表不存在：{sheet_name}；可选：{', '.join(names)}", file=sys.stderr)
        sys.exit(1)
    names = [sheet_name]

for name in names:
    sheet = book.sheet_by_name(name)
    print(f"[Sheet: {name}] 共 {sheet.nrows} 行 x {sheet.ncols} 列")
    limit = min(sheet.nrows, max(1, max_rows))
    for r in range(limit):
        values = [str(sheet.cell_value(r, c)) for c in range(sheet.ncols)]
        print(f"行{r + 1}: " + " | ".join(values))
    if sheet.nrows > limit:
        print(f"……仅显示前 {limit} 行，共 {sheet.nrows} 行")
'''


def _text_chunk(text: str) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=sanitize_text(text))])


def _truncate(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[:_MAX_OUTPUT_CHARS] + "\n……输出过长已截断，请缩小读取范围后重试。"


def _resolve_upload_path(adapter, file_path: str) -> str:
    """把工作区相对/绝对路径解析为沙箱绝对路径，仅允许 uploads_raw/ 目录。"""
    raw = (file_path or "").replace("\\", "/").strip()
    workdir = adapter.workdir.rstrip("/")
    if raw.startswith(workdir + "/"):
        raw = raw[len(workdir) + 1:]
    rel = raw.lstrip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("..") or "/.." in rel:
        raise ValueError("文件路径非法")
    if not rel.startswith("uploads_raw/"):
        raise ValueError("只能读取 uploads_raw/ 目录下的上传原件")
    return f"{workdir}/{rel}"


def create_upload_reader_tools(adapter) -> list:
    """创建 ReadDoc / ReadXls 两个 FunctionTool（闭包绑定当前沙箱）。"""

    async def read_doc(file_path: str) -> ToolChunk:
        """读取 .doc（Word 97-2003）上传原件的文本内容。

        仅在 .doc 无法通过 MinerU 解析、且用户需要读取原件时调用。
        .docx 请直接读取 uploads/ 下已解析的 Markdown，不要调用本工具。

        Args:
            file_path: uploads_raw/ 下的文件相对路径，例如 "uploads_raw/方案.doc"。
        """
        try:
            abs_path = _resolve_upload_path(adapter, file_path)
        except ValueError as exc:
            return _text_chunk(f"读取失败：{exc}")

        quoted = shlex.quote(abs_path)
        result = await adapter.bash(f"antiword -m UTF-8.txt {quoted}")
        if result["exit_code"] != 0:
            # 兼容未安装 UTF-8 映射文件的镜像
            result = await adapter.bash(f"antiword {quoted}")
        if result["exit_code"] == 0:
            return _text_chunk(_truncate(result["stdout"] or "(空文档)"))

        stderr = (result.get("stderr") or "").lower()
        if "not found" in stderr or result["exit_code"] == 127:
            return _text_chunk(
                "读取 .doc 失败：当前沙箱未安装 antiword。"
                "请将文件另存为 .docx 后重新上传，或联系管理员更新沙箱镜像。"
            )
        return _text_chunk(f"读取 .doc 失败：{result.get('stderr') or '未知错误'}")

    async def read_xls(
        file_path: str, max_rows: int = 200, sheet: str = ""
    ) -> ToolChunk:
        """读取 .xls（Excel 97-2003）上传原件的表格内容。

        仅在 .xls 无法通过 MinerU 解析、或需要读取原始单元格数据时调用。
        .xlsx 请直接读取 uploads/ 下已解析的 Markdown，不要调用本工具。

        Args:
            file_path: uploads_raw/ 下的文件相对路径，例如 "uploads_raw/报表.xls"。
            max_rows: 每个工作表最多返回的行数，默认 200。
            sheet: 指定工作表名；留空返回全部工作表的前 max_rows 行。
        """
        try:
            abs_path = _resolve_upload_path(adapter, file_path)
        except ValueError as exc:
            return _text_chunk(f"读取失败：{exc}")

        try:
            await adapter.write(_XLS_SCRIPT_PATH, _XLS_SCRIPT)
        except Exception:
            logger.warning("[upload_reader] 写入 xls 读取脚本失败", exc_info=True)
            return _text_chunk("读取 .xls 失败：沙箱临时脚本写入失败，请稍后重试。")

        try:
            max_rows_value = max(1, int(max_rows))
        except (TypeError, ValueError):
            max_rows_value = 200
        command = (
            f"python3 {shlex.quote(_XLS_SCRIPT_PATH)} "
            f"{shlex.quote(abs_path)} {max_rows_value} {shlex.quote(sheet or '')}"
        )
        result = await adapter.bash(command)
        if result["exit_code"] != 0:
            return _text_chunk(f"读取 .xls 失败：{result.get('stderr') or '未知错误'}")
        return _text_chunk(_truncate(result["stdout"] or "(空表格)"))

    return [
        FunctionTool(read_doc, name="ReadDoc", is_read_only=True),
        FunctionTool(read_xls, name="ReadXls", is_read_only=True),
    ]
