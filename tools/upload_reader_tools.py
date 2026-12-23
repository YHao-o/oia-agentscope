"""上传原件工具：.doc / .xls 读取 + 原件按需恢复。

沙箱重建后 ``uploads_raw/`` 默认不回填，模型需要原件时先调用
RestoreUploadOriginal 从后端持久化目录恢复单个文件，再读取。
.docx/.xlsx 已由 MinerU 解析成 ``uploads/`` 下的 Markdown，通常无需原件。

读取链路（宿主 LibreOffice 优先，保留表格结构与图片位置信息）：
- .doc → 宿主 soffice 转 .docx → python-docx 按原文档顺序抽取段落与表格
- .xls → 宿主 soffice 转 .xlsx → openpyxl 读取单元格值
- LibreOffice 不可用或转换失败时回退沙箱旧链路（antiword / xlrd，
  仅纯文本/纯数值，表格结构丢失）
"""
import asyncio
import logging
import shlex

from agentscope.message import TextBlock
from agentscope.tool import FunctionTool, ToolChunk

from app.services.upload_context_provider import _sandbox_safe_name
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


def _extract_docx_text(data: bytes) -> str:
    """按原文档顺序抽取 docx 的段落与表格（同步阻塞，经 to_thread 调用）。

    表格以「单元格 | 单元格」逐行输出（合并单元格的文本会在每个
    合并位置重复出现），保留原文档的段落-表格交错顺序。
    """
    import io

    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            text = Paragraph(child, doc).text.strip()
            if text:
                parts.append(text)
        elif tag == "tbl":
            table = Table(child, doc)
            lines = []
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                lines.append(" | ".join(cells))
            if lines:
                parts.append("[表格]\n" + "\n".join(lines))
    return "\n".join(parts)


def _extract_xlsx_text(data: bytes, max_rows: int, sheet: str) -> str:
    """抽取 xlsx 各工作表的单元格值（同步阻塞，经 to_thread 调用）。

    输出格式与沙箱 xlrd 脚本一致：[Sheet: 名] + 行N: 值 | 值。
    data_only=True 取公式计算结果（无缓存时为空）。
    """
    import io

    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    names = list(wb.sheetnames)
    if sheet:
        if sheet not in names:
            raise ValueError(f"工作表不存在：{sheet}；可选：{', '.join(names)}")
        names = [sheet]
    limit = max(1, int(max_rows))
    out: list[str] = []
    for name in names:
        ws = wb[name]
        out.append(f"[Sheet: {name}]")
        count = 0
        truncated = False
        for row in ws.iter_rows(values_only=True):
            count += 1
            if count > limit:
                truncated = True
                break
            out.append(f"行{count}: " + " | ".join(
                "" if v is None else str(v) for v in row
            ))
        if truncated:
            out.append(f"……仅显示前 {limit} 行")
    return "\n".join(out)


def create_upload_reader_tools(adapter, restore_fn=None) -> list:
    """创建 ReadDoc / ReadXls 两个 FunctionTool（闭包绑定当前沙箱）。

    restore_fn：可选异步恢复函数；原件缺失时先自动恢复再读取，
    避免模型直接读 ReadDoc/ReadXls 时因 uploads_raw/ 为空而报找不到文件。
    """

    async def _restore_if_missing(abs_path: str, label: str) -> str | None:
        """原件缺失时自动恢复；返回错误文案，无错误返回 None。"""
        if restore_fn is None:
            return None
        probe = await adapter.bash(f"test -f {shlex.quote(abs_path)}")
        if probe.get("exit_code") == 0:
            return None
        try:
            await restore_fn(abs_path.rsplit("/", 1)[-1])
        except ValueError as exc:
            return f"读取失败：{exc}"
        except Exception:
            logger.warning("[upload_reader] 自动恢复 %s 原件失败", label, exc_info=True)
            return "读取失败：原件恢复异常，请稍后重试。"
        return None

    async def _read_original_bytes(abs_path: str) -> bytes | None:
        """经 HTTP 文件通道读取沙箱原件二进制；失败返回 None（走回退链路）。"""
        try:
            return await adapter.read_bytes(abs_path)
        except Exception:
            logger.warning(
                "[upload_reader] 读取原件字节失败 %s", abs_path, exc_info=True
            )
            return None

    async def read_doc(file_path: str, description: str = "") -> ToolChunk:
        """读取 .doc（Word 97-2003）上传原件的内容（含表格结构）。

        仅在 .doc 的 uploads/ 解析副本缺失、失败或用户明确要求读原件时调用。
        .docx 请直接读取 uploads/ 下已解析的 Markdown，不要调用本工具。

        Args:
            file_path: uploads_raw/ 下的文件相对路径，例如 "uploads_raw/方案.doc"。
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        try:
            abs_path = _resolve_upload_path(adapter, file_path)
        except ValueError as exc:
            return _text_chunk(f"读取失败：{exc}")

        err = await _restore_if_missing(abs_path, ".doc")
        if err:
            return _text_chunk(err)

        # 首选宿主 LibreOffice 链路：保留段落-表格顺序与表格结构
        data = await _read_original_bytes(abs_path)
        if data:
            try:
                from app.services.soffice_service import aconvert_bytes

                docx = await aconvert_bytes(data, ".docx", "source.doc")
                text = await asyncio.to_thread(_extract_docx_text, docx)
                return _text_chunk(_truncate(text or "(空文档)"))
            except Exception:
                logger.warning(
                    "[upload_reader] LibreOffice 读取 .doc 失败，回退 antiword",
                    exc_info=True,
                )

        # 回退：沙箱 antiword（纯文本，表格结构丢失）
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
                "读取 .doc 失败：当前环境未安装 LibreOffice/antiword。"
                "请将文件另存为 .docx 后重新上传，或联系管理员更新镜像。"
            )
        return _text_chunk(f"读取 .doc 失败：{result.get('stderr') or '未知错误'}")

    async def read_xls(
        file_path: str, max_rows: int = 200, sheet: str = "",
        description: str = "",
    ) -> ToolChunk:
        """读取 .xls（Excel 97-2003）上传原件的表格内容。

        仅在 .xls 的 uploads/ 解析副本缺失、失败或需要读取原始单元格数据时调用。
        .xlsx 请直接读取 uploads/ 下已解析的 Markdown，不要调用本工具。

        Args:
            file_path: uploads_raw/ 下的文件相对路径，例如 "uploads_raw/报表.xls"。
            max_rows: 每个工作表最多返回的行数，默认 200。
            sheet: 指定工作表名；留空返回全部工作表的前 max_rows 行。
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        try:
            abs_path = _resolve_upload_path(adapter, file_path)
        except ValueError as exc:
            return _text_chunk(f"读取失败：{exc}")

        err = await _restore_if_missing(abs_path, ".xls")
        if err:
            return _text_chunk(err)

        # 首选宿主 LibreOffice 链路：openpyxl 读转换后的 .xlsx
        data = await _read_original_bytes(abs_path)
        if data:
            try:
                from app.services.soffice_service import aconvert_bytes

                try:
                    max_rows_value = max(1, int(max_rows))
                except (TypeError, ValueError):
                    max_rows_value = 200
                xlsx = await aconvert_bytes(data, ".xlsx", "source.xls")
                text = await asyncio.to_thread(
                    _extract_xlsx_text, xlsx, max_rows_value, sheet or ""
                )
                return _text_chunk(_truncate(text or "(空表格)"))
            except ValueError as exc:
                return _text_chunk(f"读取 .xls 失败：{exc}")
            except Exception:
                logger.warning(
                    "[upload_reader] LibreOffice 读取 .xls 失败，回退 xlrd",
                    exc_info=True,
                )

        # 回退：沙箱 xlrd 脚本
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


async def restore_upload_original_to_workspace(
    adapter, session_id: str, upload_file_dao, filename: str,
) -> tuple[str, int, bool]:
    """按需把单个上传原件恢复到沙箱 uploads_raw/。

    返回 (相对路径, 字节数, 是否本次新恢复)。找不到记录、原件未保留或
    写入失败时抛 ValueError（消息可直接展示给模型）。
    """
    if upload_file_dao is None or not session_id:
        raise ValueError("当前会话不支持原件恢复。")
    raw = (filename or "").replace("\\", "/").strip()
    workdir = adapter.workdir.rstrip("/")
    if raw.startswith(workdir + "/"):
        raw = raw[len(workdir) + 1:]
    while raw.startswith("./"):
        raw = raw[2:]
    if raw.startswith("uploads_raw/"):
        raw = raw[len("uploads_raw/"):]
    elif raw.startswith("uploads/"):
        # 兼容模型误传解析副本路径 uploads/报告.pdf.md
        raw = raw[len("uploads/"):]
        if raw.lower().endswith(".md"):
            raw = raw[:-3]
    if not raw or "/" in raw:
        raise ValueError("请提供上传时的原文件名（如 方案.doc）。")
    name = _sandbox_safe_name(raw)

    try:
        rows = await upload_file_dao.load_all_parsed(session_id)
    except Exception as exc:
        logger.warning("[upload_reader] 查询上传记录失败", exc_info=True)
        raise ValueError("查询上传记录异常，请稍后重试。") from exc

    matches = [
        r for r in rows
        if _sandbox_safe_name(r.get("filename", "")) == name
    ]
    if not matches:
        available = sorted({
            r.get("filename", "") for r in rows if r.get("filename")
        })[:20]
        hint = "、".join(available) if available else "（无）"
        raise ValueError(
            f"未找到上传原件：{raw}。当前会话可用的上传文件：{hint}。"
            f"解析文本可优先读取 uploads/ 下同名 .md 副本。"
        )

    row = matches[-1]
    rel = f"uploads_raw/{name}"

    # 已存在则跳过全量传输：restore_file_if_missing 的 exists 分支仍会先把
    # 整个原件写成临时文件再丢弃，大文件白传一遍。签名检查异常时按不存在
    # 处理，由 restore_file_if_missing 的原子逻辑兜底（已存在返回 exists）。
    try:
        sig = await adapter.file_signature(rel)
    except Exception:
        sig = None
    if sig is not None:
        return rel, int(sig[1]), False

    from app.services.upload_original_store import load_original

    data = await load_original(session_id, row.get("id"), row.get("filename", ""))
    if not data:
        raise ValueError(
            "该文件原件未保留（音频不保留原件）。请基于 uploads/ 下的"
            "解析文本回答，并如实说明原件不可用。"
        )

    try:
        restored, _signature = await adapter.restore_file_if_missing(rel, data)
    except ValueError as exc:
        raise ValueError(f"原件写入沙箱失败：{exc}") from exc
    return rel, len(data), restored


def create_restore_upload_original_tool(
    adapter, session_id: str, upload_file_dao,
):
    """创建 RestoreUploadOriginal 工具（闭包绑定当前会话与沙箱）。

    沙箱重建后不再全量回填 uploads_raw/，模型需要原件时调用本工具，
    从后端持久化目录按需恢复一个文件，避免大文件拖慢整轮恢复。
    """
    if upload_file_dao is None or not session_id:
        return None

    async def restore_upload_original(
        filename: str, description: str = ""
    ) -> ToolChunk:
        """把当前会话某个上传文件的原始二进制恢复到工作区 uploads_raw/。

        沙箱重建后原件不会自动回填。需要读取原件（.doc/.xls、原始表格数值/
        公式，或解析文本明显失败）时，先调用本工具恢复，再读取。
        不要因为 uploads_raw/ 下暂时没有文件就告诉用户文件不存在。

        Args:
            filename: 上传时的原文件名，例如 "方案.doc"；也接受
                "uploads_raw/方案.doc" 或完整工作区路径。
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        try:
            rel, size, restored = await restore_upload_original_to_workspace(
                adapter, session_id, upload_file_dao, filename
            )
        except ValueError as exc:
            return _text_chunk(f"恢复失败：{exc}")
        except Exception:
            logger.warning(
                "[upload_reader] 恢复原件失败 filename=%s", filename, exc_info=True
            )
            return _text_chunk("恢复失败：原件写入沙箱异常，请稍后重试。")

        if not restored:
            return _text_chunk(f"原件已在工作区：{rel}，可以直接读取。")
        return _text_chunk(
            f"已恢复原件到 {rel}（{size} 字节）。"
            "现在可读取：.doc 用 ReadDoc，.xls 用 ReadXls，"
            ".docx/.xlsx 用 bash + python-docx/openpyxl；"
            "不要用 Read 工具直接读二进制文件。"
        )

    return FunctionTool(
        restore_upload_original,
        name="RestoreUploadOriginal",
        is_read_only=False,
    )
