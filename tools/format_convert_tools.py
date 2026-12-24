"""格式转换工具（PDF → Word / Markdown / 图片、Office → PDF、PDF 图片抽取）

宿主侧确定性转换：模型只需给出工作区文件路径与输出名，转换逻辑固定在本模块内，
不再由模型在沙箱中手写 python 脚本试错。

转换依赖（宿主 requirements.txt / offline-bundle 提供）：
- pdf2docx：PDF → .docx（版面还原，依赖 PyMuPDF / python-docx / opencv-python-headless）
- PyMuPDF（import pymupdf）：文本层抽取为 Markdown、内嵌图片导出、页面渲染为 PNG
- LibreOffice（app/services/soffice_service）：Word/Excel/PPT → PDF 保真转换，
  由 Writer/Calc/Impress 排版引擎还原版面，页面设置、页眉页脚、页码、
  分栏与编号均按原文档保留

Office → PDF 由 soffice headless 完成：镜像需预装 libreoffice-writer/calc/impress
（离线 deb 见 offline-bundle/apt/debs）。仅当原文档使用了环境未安装的字体时，
该字体会被替换，其余版面元素均保留。

沙箱侧只需提供文件：输入经 read_file_bytes 闭包（HTTP 文件通道）读入内存，
输出经 write_file 闭包（workspace_assembler 的 write_export，走 checkpoint）写回，
转换全部在宿主进程完成——沙箱内存配额较小，opencv 版面分析在沙箱内易被 OOM 终止。

依赖隔离：不在模块顶层 import pdf2docx / pymupdf，工具执行体内延迟 import，
包缺失时返回友好提示，不影响后端启动与 /chat 主流程。

安全性设计：
- pdf_path / file_path / output_file_name / image_dir 均按会话工作区相对路径处理，
  越权校验规则与 app/routes/files.py 一致（禁止绝对路径与 .. 越权）。
- 输入大小与页数上限（_MAX_PDF_BYTES / _MAX_OFFICE_BYTES / _MAX_PAGES /
  _MAX_RENDER_PAGES）防止耗尽宿主内存。

异步与阻塞隔离：pdf2docx / pymupdf / soffice 均为同步阻塞调用，经 asyncio.to_thread
在线程中执行，避免阻塞事件循环。
"""
import asyncio
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from agentscope.message import TextBlock
from agentscope.tool import FunctionTool, ToolChunk

from app.services.soffice_service import SofficeError, SofficeUnavailable, convert_bytes

logger = logging.getLogger(__name__)

# 输入 PDF 大小上限（宿主需整体读入内存后转换）
_MAX_PDF_BYTES = 80 * 1024 * 1024

# 输入 Office 文档（docx/xlsx/pptx）大小上限
_MAX_OFFICE_BYTES = 50 * 1024 * 1024

# 单次转换页数上限；超出时提示用 start_page/end_page 分批
_MAX_PAGES = 500

# pdf_to_images 单次渲染页数上限（150dpi 下 50 页约数百 MB 内存）
_MAX_RENDER_PAGES = 50

# 图片抽取的最小边与最小字节数（过滤图标、分隔线等装饰图）
_MIN_IMAGE_SIDE = 64
_MIN_IMAGE_BYTES = 5 * 1024

# Markdown 转换时的图片阈值：正文插图常为线条图、纯色底图，压缩后体积很小，
# 放宽阈值避免正文配图被误过滤
_MD_MIN_IMAGE_SIDE = 48
_MD_MIN_IMAGE_BYTES = 1024

# 直接原样落盘的图片扩展名；其余格式（jpx / jbig2 / tiff 等）统一转 PNG
_RAW_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}

# Markdown 标题判定：相对正文最大字号的比例阈值（短段落才参与判定）
_HEADING_RATIOS = ((1.6, 1), (1.3, 2), (1.12, 3))

# 标题块的最大字符数（超过按正文处理，避免整段正文被误判为标题）
_HEADING_MAX_CHARS = 40

# 中文/CJK 字符范围，用于行拼接时是否补空格
_CJK_RE = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")


def _build_result(text: str) -> ToolChunk:
    """构造 ToolChunk 结果。"""
    return ToolChunk(content=[TextBlock(text=text)], is_last=True)


def _check_workspace_path(path: str, field: str) -> Optional[str]:
    """校验工作区相对路径，非法时返回错误提示文本，合法返回 None。

    规则与 app/routes/files.py 的越权校验一致：
    禁止绝对路径、.. 越权与反斜杠转义。
    """
    rel = (path or "").replace("\\", "/").lstrip("/")
    if os.path.isabs(path) or rel.startswith("..") or "/.." in rel or rel == "..":
        return f"错误：{field} 含非法路径（禁止绝对路径或 .. 越权）：{path}"
    if not rel:
        return f"错误：{field} 不能为空。"
    return None


def _default_stem(pdf_path: str) -> str:
    """取输入文件主名，作为默认输出名。"""
    stem = Path(pdf_path.replace("\\", "/")).stem
    return stem if stem and stem != "." else f"export_{datetime.now():%Y%m%d_%H%M%S}"


def _resolve_out_name(output_file_name: Optional[str], stem: str, suffix: str) -> str:
    """确定输出文件名：显式指定时统一后缀并落到工作区根目录，否则沿用输入主名。

    返回统一为 / 分隔的工作区相对路径（沙箱为 Linux 环境，
    避免 Windows 开发机上 str(Path) 产生反斜杠）。
    """
    if output_file_name:
        return Path(output_file_name.replace("\\", "/")).with_suffix(f".{suffix}").as_posix()
    return f"{stem}.{suffix}"


def _join_lines(prev: str, line: str) -> str:
    """合并同段落的相邻文本行：中文之间不补空格，其余补一个空格。"""
    if not prev:
        return line
    if _CJK_RE.match(prev[-1]) or _CJK_RE.match(line[0]):
        return prev + line
    return f"{prev} {line}"


def _page_range(page_count: int, start_page: Optional[int], end_page: Optional[int]) -> tuple[int, int]:
    """把 1 基页码区间规整为 pdf2docx / pymupdf 使用的 0 基区间 [from, to)。"""
    start = max(1, int(start_page or 1))
    end = min(page_count, int(end_page or page_count))
    if start > end:
        raise ValueError(f"页码范围非法：start_page={start} > end_page={end}")
    return start - 1, end


def _convert_pdf_to_docx(data: bytes, out_path: Path, start: int, end: int) -> int:
    """调用 pdf2docx 转换指定页区间，返回实际转换页数（同步阻塞）。"""
    from pdf2docx import Converter

    cv = Converter(stream=data)
    try:
        cv.convert(str(out_path), start=start, end=end)
    finally:
        cv.close()
    return end - start


def _render_pdf_markdown(
    data: bytes,
    image_prefix: str,
    extract_images: bool = True,
) -> tuple[str, list[tuple[str, bytes]], int, int]:
    """抽取 PDF 文本层为 Markdown，并按需导出内嵌图片（同步阻塞）。

    标题按字号相对正文最大字号的比值判定（1.6/1.3/1.12 分别对应一/二/三级），
    仅对短段落生效，避免整段正文被误判；表格不做结构还原，按正文行输出。

    Args:
        data: PDF 原始字节
        image_prefix: 图片在工作区中的相对目录（如 "report_images"），
                      Markdown 引用写为该目录下的文件名
        extract_images: 是否导出内嵌图片并写入引用，False 时纯文本抽取

    Returns:
        (markdown 文本, [(工作区相对路径, 图片字节), ...], 页数, 无文本页数)
    """
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        # 第一遍：按字符数加权统计正文字号
        size_weight: dict[float, int] = {}
        for page in doc:
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        text = (span.get("text") or "").strip()
                        if not text:
                            continue
                        key = round(float(span.get("size") or 0), 1)
                        size_weight[key] = size_weight.get(key, 0) + len(text)
        body_size = max(size_weight, key=size_weight.get) if size_weight else 0.0

        parts: list[str] = []
        assets: list[tuple[str, bytes]] = []
        seen_xrefs: set[int] = set()
        empty_pages = 0

        for page_no, page in enumerate(doc, start=1):
            page_lines: list[str] = []
            for block in page.get_text("dict").get("blocks", []):
                lines = block.get("lines", [])
                if not lines:
                    continue
                text = ""
                max_size = 0.0
                for line in lines:
                    spans = line.get("spans", [])
                    line_text = "".join(span.get("text") or "" for span in spans).strip()
                    if not line_text:
                        continue
                    text = _join_lines(text, line_text)
                    for span in spans:
                        max_size = max(max_size, float(span.get("size") or 0))
                if not text:
                    continue
                level = 0
                if body_size and len(text) <= _HEADING_MAX_CHARS:
                    ratio = max_size / body_size
                    for threshold, lvl in _HEADING_RATIOS:
                        if ratio >= threshold:
                            level = lvl
                            break
                page_lines.append(f"{'#' * level} {text}" if level else text)

            # 内嵌图片：按页收集，引用追加在当页文本之后（extract_images=False 跳过）
            if extract_images:
                for img_no, info in enumerate(page.get_images(full=True), start=1):
                    xref = int(info[0])
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    name, payload = _extract_image(
                        doc,
                        xref,
                        f"page{page_no:03d}_img{img_no:02d}",
                        _MD_MIN_IMAGE_SIDE,
                        _MD_MIN_IMAGE_BYTES,
                    )
                    if payload is None:
                        continue
                    rel_path = f"{image_prefix}/{name}" if image_prefix else name
                    assets.append((rel_path, payload))
                    page_lines.append(f"![]({rel_path})")

            if page_lines:
                parts.append("\n\n".join(page_lines))
            else:
                empty_pages += 1

        return "\n\n".join(parts).strip(), assets, doc.page_count, empty_pages
    finally:
        doc.close()


def _extract_image(
    doc,
    xref: int,
    stem: str,
    min_side: int = _MIN_IMAGE_SIDE,
    min_bytes: int = _MIN_IMAGE_BYTES,
) -> tuple[str, Optional[bytes]]:
    """抽取单个内嵌图片；小于阈值或抽取失败时返回 (文件名, None)。"""
    import pymupdf

    try:
        info = doc.extract_image(xref)
    except Exception:
        info = None
    if info:
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        payload = info.get("image") or b""
        ext = (info.get("ext") or "png").lower()
        if min(width, height) >= min_side and len(payload) >= min_bytes:
            if ext in _RAW_IMAGE_EXTS:
                return f"{stem}.{'jpg' if ext == 'jpeg' else ext}", payload
            # 非通用格式（jpx / jbig2 / tiff 等）转 PNG，保证前端可预览
            try:
                converted = pymupdf.Pixmap(doc, xref).tobytes("png")
                return f"{stem}.png", converted
            except Exception:
                return f"{stem}.png", payload
    return f"{stem}.png", None


def _extract_all_assets(
    data: bytes,
    output_dir: str,
    min_side: int,
    min_bytes: int,
) -> tuple[list[tuple[str, bytes]], int]:
    """导出 PDF 全部内嵌图片（同步阻塞）。

    Returns:
        ([(工作区相对路径, 图片字节), ...], 页数)
    """
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        assets: list[tuple[str, bytes]] = []
        seen_xrefs: set[int] = set()
        for page_no, page in enumerate(doc, start=1):
            for img_no, info in enumerate(page.get_images(full=True), start=1):
                xref = int(info[0])
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                name, payload = _extract_image(
                    doc, xref, f"page{page_no:03d}_img{img_no:02d}", min_side, min_bytes
                )
                if payload is None:
                    continue
                assets.append((f"{output_dir}/{name}", payload))
        return assets, doc.page_count
    finally:
        doc.close()


def _office_to_pdf_bytes(data: bytes, src_ext: str) -> tuple[bytes, int]:
    """Office 文档（docx/xlsx/pptx）→ PDF（同步阻塞），返回 (PDF 字节, 页数)。

    soffice 按源文档类型自动选择 Writer/Calc/Impress 排版引擎，
    版面保真；页数由 PyMuPDF 统计。
    """
    import pymupdf

    pdf = convert_bytes(data, ".pdf", f"source{src_ext}")
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        return pdf, doc.page_count
    finally:
        doc.close()

    import pymupdf

    doc = pymupdf.open(str(out_path))
    try:
        return doc.page_count
    finally:
        doc.close()


def create_format_convert_tools(
    read_file_bytes: Callable[[str], Awaitable[bytes]],
    write_file: Callable[[str, bytes], Awaitable[None]],
    round_state: Optional[Any] = None,
) -> list[FunctionTool]:
    """创建格式转换 FunctionTool 列表（闭包捕获工作区读写函数）。

    产出 pdf_to_docx / pdf_to_markdown / extract_pdf_assets / pdf_to_images /
    docx_to_pdf / xlsx_to_pdf / pptx_to_pdf 共 7 个工具，
    转换在宿主进程完成后经 write_file 写回会话工作区。

    Args:
        read_file_bytes: async (rel_path) -> bytes，读取会话工作区二进制内容
        write_file: async (rel_path, bytes) -> None，向会话工作区写入二进制内容
        round_state: 本轮运行时状态，读取 upload_originals 判断输入是否为本轮
            上传文件；仅用于结果标注与缺失文件兜底，不强制替换用户的明确选择
    """

    def _current_upload_paths() -> list[str]:
        """本轮上传原件的沙箱相对路径（uploads_raw/<原文件名>）。"""
        if round_state is None:
            return []
        return [str(p) for p in (getattr(round_state, "upload_originals", None) or [])]

    def _match_current_upload(rel_path: str) -> Optional[str]:
        """按文件名在本轮上传原件中唯一匹配；无命中或多命中返回 None。"""
        name = Path(rel_path.replace("\\", "/")).name
        matches = [p for p in _current_upload_paths() if Path(p).name == name]
        return matches[0] if len(matches) == 1 else None

    def _input_source_note(rel_path: str) -> str:
        """输入文件来源提示：非本轮上传时标注，不阻断转换。

        用户点名历史文件（"刚才生成的""上一个"）时本提示只是提醒，
        转换照常执行，不改变模型的选择。
        """
        rel = (rel_path or "").replace("\\", "/").lstrip("/")
        uploads = _current_upload_paths()
        if not uploads or rel in uploads:
            return ""
        same_ext = [p for p in uploads if p.lower().endswith(Path(rel).suffix.lower())]
        if same_ext:
            return (
                f"【注意】本次转换的输入 {rel} 不是本轮上传文件；"
                f"本轮上传了同类文件：{'、'.join(same_ext)}。"
                "若本次任务针对的是本轮上传文件，请改用上述路径重新调用。"
            )
        return (
            f"【注意】本次转换的输入 {rel} 不是本轮上传文件；"
            f"本轮上传文件为：{'、'.join(uploads)}。"
        )

    def _with_note(note: str, text: str) -> str:
        """把输入来源提示前置到结果正文。"""
        return f"{note}\n{text}" if note else text

    async def _load_pdf(
        pdf_path: str, tool_name: str
    ) -> tuple[Optional[bytes], Optional[ToolChunk], str]:
        """读取并校验输入 PDF，失败时返回 (None, 错误结果, 原路径)。

        读取失败且传入的不是本轮上传文件时，按文件名在本轮上传原件中做
        唯一匹配兜底（模型常见错误：沿用上一轮产物名，而本轮上传的是同名
        或同类新文件）。
        """
        err = _check_workspace_path(pdf_path, "pdf_path")
        if err:
            return None, _build_result(err), pdf_path
        rel = pdf_path.replace("\\", "/").lstrip("/")
        if not rel.lower().endswith(".pdf"):
            return None, _build_result(
                f"错误：pdf_path 必须是 .pdf 文件（当前为 {pdf_path}）。"
            ), pdf_path
        try:
            data = await read_file_bytes(rel)
        except Exception as e:
            logger.warning(f"[{tool_name}] 读取 PDF 失败 {rel}: {e}")
            fallback = _match_current_upload(rel)
            if fallback and fallback != rel:
                try:
                    data = await read_file_bytes(fallback)
                except Exception:
                    data = b""
                if data:
                    logger.info(
                        f"[{tool_name}] 输入 {rel} 不存在，已回退到本轮上传文件 {fallback}"
                    )
                    return data, None, fallback
            return None, _build_result(
                f"错误：读取 PDF 失败：{rel}。请先用 Glob 或 ls 确认文件存在于"
                "会话工作区；用户上传的文件需先恢复原件到 uploads_raw/。"
            ), pdf_path
        if not data:
            return None, _build_result(f"错误：PDF 文件内容为空：{rel}"), rel
        if len(data) > _MAX_PDF_BYTES:
            return None, _build_result(
                f"错误：PDF 文件 {len(data) / 1024 / 1024:.1f}MB 超过单次转换上限 "
                f"{_MAX_PDF_BYTES // 1024 // 1024}MB，请拆分后重试。"
            ), rel
        return data, None, rel

    async def pdf_to_docx(
        pdf_path: str,
        output_file_name: Optional[str] = None,
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 PDF 转换为 Word 文档（.docx），保留原版面（段落、图片、表格位置）。

        用户要求"PDF 转 Word / 转成可编辑文档"时调用本工具，不要在沙箱里
        手写 python 脚本重建文档。转换在宿主侧完成，结果写入会话工作区根目录。

        Args:
            pdf_path: 会话工作区内 PDF 的相对路径，如 "uploads_raw/报告.pdf"
            output_file_name: 输出文件名（可选），默认沿用 PDF 主名，扩展名 .docx
            start_page: 起始页（1 基，含），默认第 1 页
            end_page: 结束页（1 基，含），默认末页
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        tool_name = "pdf_to_docx"
        data, failure, src = await _load_pdf(pdf_path, tool_name)
        if failure is not None:
            return failure

        note = _input_source_note(src)
        stem = _default_stem(src)
        if output_file_name:
            err = _check_workspace_path(output_file_name, "output_file_name")
            if err:
                return _build_result(err)
        out_name = _resolve_out_name(output_file_name, stem, "docx")

        try:
            import pymupdf

            page_count = pymupdf.open(stream=data, filetype="pdf").page_count
            start, end = _page_range(page_count, start_page, end_page)
        except ValueError as e:
            return _build_result(
                f"错误：页码范围非法：{e}。页码为 1 基整数（含端点），"
                "如 start_page=1, end_page=10，不传则转换全部页。"
            )
        except Exception as e:
            logger.warning(f"[{tool_name}] 解析 PDF 页码失败: {e}")
            return _build_result(f"错误：PDF 无法解析（可能已损坏或加密）：{e}")

        if end - start > _MAX_PAGES:
            return _build_result(
                f"错误：本次需转换 {end - start} 页，超过单次 {_MAX_PAGES} 页上限，"
                "请通过 start_page / end_page 分批转换。"
            )

        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                out_path = Path(tmp_dir) / out_name
                try:
                    pages = await asyncio.to_thread(
                        _convert_pdf_to_docx, data, out_path, start, end
                    )
                except ImportError as e:
                    logger.warning(f"[{tool_name}] pdf2docx 不可用: {e}")
                    return _build_result(
                        "错误：PDF 转 Word 依赖不可用（pdf2docx 未安装），"
                        "请联系管理员安装 pdf2docx。"
                    )
                except Exception as e:
                    logger.exception(f"[{tool_name}] 转换失败 out={out_name}")
                    return _build_result(f"错误：PDF 转换为 Word 失败：{e}")

                if not out_path.is_file():
                    return _build_result("错误：PDF 转换未生成 Word 文件，请稍后重试。")
                payload = out_path.read_bytes()
        except Exception as e:
            logger.exception(f"[{tool_name}] 转换流程异常 out={out_name}")
            return _build_result(f"错误：PDF 转换为 Word 失败：{e}")

        try:
            await write_file(out_name, payload)
        except Exception as e:
            logger.exception(f"[{tool_name}] 写入工作区失败 out={out_name}")
            return _build_result(f"错误：转换结果写入工作区失败：{e}")

        return _build_result(_with_note(
            note,
            f"已成功将 PDF 转换为 Word 文档：{out_name}\n"
            f"- 转换页数：第 {start + 1}-{end} 页（文档共 {page_count} 页）\n"
            f"- 文件大小：{len(payload) / 1024:.0f}KB\n"
            f"- 输入文件：{src}\n"
            "文件已保存到会话工作区，用户可在对话中查看和下载。"
            "请如实告知转换结果，不要额外描述未核实的版面细节。"
        ))

    async def pdf_to_markdown(
        pdf_path: str,
        output_file_name: Optional[str] = None,
        with_images: bool = True,
        image_dir: Optional[str] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 PDF 文本层抽取为 Markdown（.md），可选导出内嵌图片并写入图片引用。

        用户要求"PDF 转 Markdown / 提取 PDF 文字内容"时调用本工具。
        标题按字号层级还原，图片按页导出到图片目录并在 Markdown 中引用，
        表格不做结构还原（按正文行输出）。转换在宿主侧完成。

        Args:
            pdf_path: 会话工作区内 PDF 的相对路径，如 "uploads_raw/报告.pdf"
            output_file_name: 输出 Markdown 文件名（可选），默认沿用 PDF 主名
            with_images: 是否同时导出内嵌图片并在 Markdown 中引用，默认 True
            image_dir: 图片输出目录（工作区相对路径，可选），
                       默认为 ".work/<输出主名>_images"——中间产物目录，
                       不进交付快照（deliver_files 未申报时的回退全量
                       不会把这批内嵌图片返回给用户）；需要交付图片时
                       用 extract_pdf_assets 或显式传 image_dir
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        tool_name = "pdf_to_markdown"
        data, failure, src = await _load_pdf(pdf_path, tool_name)
        if failure is not None:
            return failure

        note = _input_source_note(src)
        stem = _default_stem(src)
        if output_file_name:
            err = _check_workspace_path(output_file_name, "output_file_name")
            if err:
                return _build_result(err)
        out_name = _resolve_out_name(output_file_name, stem, "md")
        if image_dir:
            err = _check_workspace_path(image_dir, "image_dir")
            if err:
                return _build_result(err)
            img_dir = image_dir.replace("\\", "/").strip("/")
        else:
            # 默认进 .work/ 中间产物目录：快照差分排除该前缀，
            # 摘要等未申报场景不会把 PDF 拆出的成批内嵌图片当交付物返回
            img_dir = f".work/{Path(out_name).stem}_images"

        try:
            md_text, assets, page_count, empty_pages = await asyncio.to_thread(
                _render_pdf_markdown, data, img_dir, with_images
            )
        except ImportError as e:
            logger.warning(f"[{tool_name}] pymupdf 不可用: {e}")
            return _build_result(
                "错误：PDF 解析依赖不可用（pymupdf 未安装），请联系管理员安装 pymupdf。"
            )
        except Exception as e:
            logger.exception(f"[{tool_name}] 抽取 Markdown 失败")
            return _build_result(f"错误：PDF 转换为 Markdown 失败：{e}")

        if not md_text:
            return _build_result(
                f"未能从 PDF 中提取到文本（共 {page_count} 页）。"
                "该文件可能是扫描件或纯图片 PDF，需要 OCR 识别；"
                "可改用 extract_pdf_assets 导出页面图片，或用 pdf_to_docx 转换后再处理。"
            )

        try:
            for rel_path, payload in assets:
                await write_file(rel_path, payload)
            await write_file(out_name, md_text.encode("utf-8"))
        except Exception as e:
            logger.exception(f"[{tool_name}] 写入工作区失败 out={out_name}")
            return _build_result(f"错误：转换结果写入工作区失败：{e}")

        lines = [
            f"已成功将 PDF 转换为 Markdown：{out_name}",
            f"- 页数：{page_count} 页，正文字符数：{len(md_text)}",
            f"- 输入文件：{src}",
        ]
        if assets:
            lines.append(f"- 图片：{len(assets)} 张，已导出到 {img_dir}/ 并在文中引用")
        elif with_images:
            lines.append("- 图片：未找到符合条件的内嵌图片")
        if empty_pages:
            lines.append(f"- 提示：{empty_pages} 页无可提取文本（可能为扫描页）")
        lines.append(
            "文件已保存到会话工作区，用户可查看和下载；"
            "如需排版为 Word，可继续调用 md_to_docx 或 pdf_to_docx。"
        )
        return _build_result(_with_note(note, "\n".join(lines)))

    async def extract_pdf_assets(
        pdf_path: str,
        output_dir: Optional[str] = None,
        min_side: int = _MIN_IMAGE_SIDE,
        min_bytes: int = _MIN_IMAGE_BYTES,
        description: str = "",
    ) -> ToolChunk:
        """导出 PDF 内嵌图片（logo、插图、扫描页图像等）到工作区目录。

        用户要求"提取 PDF 里的图片 / 导出 PDF 插图"时调用本工具。
        非通用格式（jpx / jbig2 / tiff 等）统一转为 PNG，保证前端可预览。

        Args:
            pdf_path: 会话工作区内 PDF 的相对路径，如 "uploads_raw/报告.pdf"
            output_dir: 图片输出目录（工作区相对路径，可选），默认为 "<PDF主名>_assets"
            min_side: 图片最小边像素阈值，默认 64（用于过滤图标、装饰线）
            min_bytes: 图片最小字节阈值，默认 5120
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        tool_name = "extract_pdf_assets"
        data, failure, src = await _load_pdf(pdf_path, tool_name)
        if failure is not None:
            return failure

        note = _input_source_note(src)

        if output_dir:
            err = _check_workspace_path(output_dir, "output_dir")
            if err:
                return _build_result(err)
            out_dir = output_dir.replace("\\", "/").strip("/")
        else:
            out_dir = f"{_default_stem(src)}_assets"

        try:
            assets, page_count = await asyncio.to_thread(
                _extract_all_assets,
                data,
                out_dir,
                max(1, int(min_side)),
                max(0, int(min_bytes)),
            )
        except ImportError as e:
            logger.warning(f"[{tool_name}] pymupdf 不可用: {e}")
            return _build_result(
                "错误：PDF 解析依赖不可用（pymupdf 未安装），请联系管理员安装 pymupdf。"
            )
        except Exception as e:
            logger.exception(f"[{tool_name}] 抽取图片失败")
            return _build_result(f"错误：PDF 图片抽取失败：{e}")

        if not assets:
            return _build_result(
                f"未在 PDF 中找到符合条件的内嵌图片（共 {page_count} 页，"
                f"最小边 {min_side}px、最小 {min_bytes // 1024}KB）。"
                "该校 PDF 可能为矢量图或纯文字扫描页，可调低 min_side / min_bytes 后重试。"
            )

        try:
            for rel_path, payload in assets:
                await write_file(rel_path, payload)
        except Exception as e:
            logger.exception(f"[{tool_name}] 写入工作区失败 dir={out_dir}")
            return _build_result(f"错误：图片写入工作区失败：{e}")

        lines = [
            f"已从 PDF 导出 {len(assets)} 张图片到 {out_dir}/（共 {page_count} 页）："
        ]
        lines.extend(f"- {rel_path}" for rel_path, _ in assets[:20])
        if len(assets) > 20:
            lines.append(f"- ……其余 {len(assets) - 20} 张见目录")
        lines.append(
            "图片文件已保存到会话工作区，用户可在对话中查看和下载。"
        )
        return _build_result(_with_note(note, "\n".join(lines)))

    async def _run_office_to_pdf(
        tool_name: str,
        file_path: str,
        output_file_name: Optional[str],
        src_ext: str,
        label: str,
        legacy_hint: str,
    ) -> ToolChunk:
        """Office 文档 → PDF 的共用流程（docx/xlsx/pptx 三个工具共用）。"""
        err = _check_workspace_path(file_path, "file_path")
        if err:
            return _build_result(err)
        rel = file_path.replace("\\", "/").lstrip("/")
        if not rel.lower().endswith(src_ext):
            return _build_result(
                f"错误：必须是 {src_ext} 文件（当前为 {file_path}）。{legacy_hint}"
            )
        try:
            data = await read_file_bytes(rel)
        except Exception as e:
            logger.warning(f"[{tool_name}] 读取失败 {rel}: {e}")
            # 兜底：模型沿用了上一轮产物名时，按文件名在本轮上传原件中唯一定位
            fallback = _match_current_upload(rel)
            if fallback and fallback != rel:
                try:
                    data = await read_file_bytes(fallback)
                except Exception:
                    data = b""
                if data:
                    logger.info(
                        f"[{tool_name}] 输入 {rel} 不存在，已回退到本轮上传文件 {fallback}"
                    )
                    rel = fallback
                else:
                    return _build_result(
                        f"错误：读取{label}文件失败：{rel}。请先用 Glob 或 ls 确认"
                        "文件存在于会话工作区；用户上传的文件需先恢复原件到 "
                        "uploads_raw/。"
                    )
            else:
                return _build_result(
                    f"错误：读取{label}文件失败：{rel}。请先用 Glob 或 ls 确认文件存在于"
                    "会话工作区；用户上传的文件需先恢复原件到 uploads_raw/。"
                )
        if not data:
            return _build_result(f"错误：{label}文件内容为空：{rel}")
        if len(data) > _MAX_OFFICE_BYTES:
            return _build_result(
                f"错误：{label}文件 {len(data) / 1024 / 1024:.1f}MB 超过单次转换上限 "
                f"{_MAX_OFFICE_BYTES // 1024 // 1024}MB，请拆分后重试。"
            )

        note = _input_source_note(rel)
        stem = _default_stem(rel)
        if output_file_name:
            err = _check_workspace_path(output_file_name, "output_file_name")
            if err:
                return _build_result(err)
        out_name = _resolve_out_name(output_file_name, stem, "pdf")

        try:
            payload, pages = await asyncio.to_thread(
                _office_to_pdf_bytes, data, src_ext
            )
        except SofficeUnavailable:
            logger.error(f"[{tool_name}] 环境未安装 LibreOffice")
            return _build_result(
                "错误：当前环境未安装 LibreOffice（soffice），无法进行保真转换。"
                "请告知用户暂时无法转换，不要改用沙箱脚本或其他方式强行转换。"
            )
        except SofficeError as e:
            logger.error(f"[{tool_name}] LibreOffice 转换失败 out={out_name}: {e}")
            return _build_result(
                f"错误：{label}转换为 PDF 失败：{e}。"
                "文档可能损坏、加密或包含复杂图形，建议拆分后重试。"
            )
        except Exception as e:
            logger.exception(f"[{tool_name}] 转换失败 out={out_name}")
            return _build_result(f"错误：{label}转换为 PDF 失败：{e}")

        try:
            await write_file(out_name, payload)
        except Exception as e:
            logger.exception(f"[{tool_name}] 写入工作区失败 out={out_name}")
            return _build_result(f"错误：转换结果写入工作区失败：{e}")

        return _build_result(_with_note(
            note,
            f"已成功将{label}转换为 PDF：{out_name}\n"
            f"- 页数：{pages} 页\n"
            f"- 文件大小：{len(payload) / 1024:.0f}KB\n"
            f"- 输入文件：{rel}\n"
            "文件已保存到会话工作区，用户可在对话中查看和下载。\n"
            "本次为 LibreOffice 保真转换，页面设置、页眉页脚、分栏与编号"
            "均按原文档还原；仅当原文档使用了本机未安装的字体时，"
            "该字体会被替换，此时如实告知用户。"
        ))

    async def docx_to_pdf(
        docx_path: str,
        output_file_name: Optional[str] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 Word 文档（.docx）转换为 PDF（LibreOffice 保真转换），写入会话工作区根目录。

        用户要求"Word 转 PDF / docx 转 pdf"时调用本工具，不要在沙箱里手写
        转换脚本。转换由 LibreOffice Writer 排版引擎完成，页面设置、页眉页脚、
        页码、分栏、编号与字体样式均按原文档还原。

        Args:
            docx_path: 会话工作区内 .docx 的相对路径，如 "uploads_raw/报告.docx"
            output_file_name: 输出文件名（可选），默认沿用 docx 主名，扩展名 .pdf
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        return await _run_office_to_pdf(
            "docx_to_pdf", docx_path, output_file_name, ".docx",
            "Word", "旧版 .doc 请先用 ReadDoc 工具读取内容。",
        )

    async def xlsx_to_pdf(
        xlsx_path: str,
        output_file_name: Optional[str] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 Excel 工作簿（.xlsx）转换为 PDF（LibreOffice 保真转换），写入会话工作区根目录。

        用户要求"Excel 转 PDF / 表格转 PDF / xlsx 转 pdf"时调用本工具。
        转换由 LibreOffice Calc 排版引擎完成，保留工作表分页、打印区域、
        页眉页脚与打印方向设置。

        Args:
            xlsx_path: 会话工作区内 .xlsx 的相对路径，如 "uploads_raw/报表.xlsx"
            output_file_name: 输出文件名（可选），默认沿用 xlsx 主名，扩展名 .pdf
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        return await _run_office_to_pdf(
            "xlsx_to_pdf", xlsx_path, output_file_name, ".xlsx",
            "Excel", "旧版 .xls 请先用 ReadXls 工具读取内容。",
        )

    async def pptx_to_pdf(
        pptx_path: str,
        output_file_name: Optional[str] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 PowerPoint 演示文稿（.pptx）转换为 PDF（LibreOffice 保真转换），写入会话工作区根目录。

        用户要求"PPT 转 PDF / 演示文稿转 PDF / pptx 转 pdf"时调用本工具。
        转换由 LibreOffice Impress 排版引擎完成，保留页面尺寸、母版背景、
        版式与页面顺序。

        Args:
            pptx_path: 会话工作区内 .pptx 的相对路径，如 "uploads_raw/汇报.pptx"
            output_file_name: 输出文件名（可选），默认沿用 pptx 主名，扩展名 .pdf
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        return await _run_office_to_pdf(
            "pptx_to_pdf", pptx_path, output_file_name, ".pptx",
            "PPT", "旧版 .ppt 请让用户另存为 .pptx 后重新上传。",
        )

    async def pdf_to_images(
        pdf_path: str,
        output_dir: Optional[str] = None,
        dpi: int = 150,
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
        description: str = "",
    ) -> ToolChunk:
        """将 PDF 逐页渲染为 PNG 图片，写入会话工作区指定目录。

        用户要求"PDF 转图片 / PDF 每页导出为图片 / PDF 截图"时调用本工具。
        Word/Excel/PPT 也可先转 PDF（docx_to_pdf 等）再用本工具转图片。

        Args:
            pdf_path: 会话工作区内 PDF 的相对路径，如 "uploads_raw/报告.pdf"
            output_dir: 图片输出目录（可选），默认 "<PDF主名>_pages"
            dpi: 渲染分辨率，默认 150（清晰度与文件大小平衡，最大 300）
            start_page: 起始页（1 基，含），默认第 1 页
            end_page: 结束页（1 基，含），默认末页
            description: 一句话说明本步骤目的（不超过 10 字），将展示给用户。
        """
        tool_name = "pdf_to_images"
        data, failure, src = await _load_pdf(pdf_path, tool_name)
        if failure is not None:
            return failure

        note = _input_source_note(src)

        if output_dir:
            err = _check_workspace_path(output_dir, "output_dir")
            if err:
                return _build_result(err)
            out_dir = output_dir.replace("\\", "/").strip("/")
        else:
            out_dir = f"{_default_stem(src)}_pages"
        try:
            dpi_value = max(36, min(300, int(dpi)))
        except (TypeError, ValueError):
            dpi_value = 150

        try:
            import pymupdf

            page_count = pymupdf.open(stream=data, filetype="pdf").page_count
            start, end = _page_range(page_count, start_page, end_page)
        except ValueError as e:
            return _build_result(
                f"错误：页码范围非法：{e}。页码为 1 基整数（含端点），"
                "如 start_page=1, end_page=10，不传则转换全部页。"
            )
        except Exception as e:
            logger.warning(f"[{tool_name}] 解析 PDF 页码失败: {e}")
            return _build_result(f"错误：PDF 无法解析（可能已损坏或加密）：{e}")

        if end - start > _MAX_RENDER_PAGES:
            return _build_result(
                f"错误：本次需渲染 {end - start} 页，超过单次 {_MAX_RENDER_PAGES} 页上限，"
                "请通过 start_page / end_page 分批渲染。"
            )

        def _render(data: bytes, out_dir: str, dpi: int, start: int, end: int):
            import pymupdf

            doc = pymupdf.open(stream=data, filetype="pdf")
            try:
                files = []
                for page_no in range(start, end):
                    pix = doc[page_no].get_pixmap(dpi=dpi)
                    name = f"page_{page_no + 1:03d}.png"
                    files.append((f"{out_dir}/{name}", pix.tobytes("png")))
                return files
            finally:
                doc.close()

        try:
            files = await asyncio.to_thread(
                _render, data, out_dir, dpi_value, start, end
            )
        except Exception as e:
            logger.exception(f"[{tool_name}] 渲染失败 dir={out_dir}")
            return _build_result(f"错误：PDF 渲染为图片失败：{e}")

        if not files:
            return _build_result("错误：未渲染出任何页面，请稍后重试。")

        try:
            for rel_path, payload in files:
                await write_file(rel_path, payload)
        except Exception as e:
            logger.exception(f"[{tool_name}] 写入工作区失败 dir={out_dir}")
            return _build_result(f"错误：图片写入工作区失败：{e}")

        return _build_result(_with_note(
            note,
            f"已将 PDF 第 {start + 1}-{end} 页渲染为 {len(files)} 张 PNG 图片"
            f"（{dpi_value}dpi，共 {page_count} 页），保存到 {out_dir}/：\n"
            + "\n".join(f"- {rel_path}" for rel_path, _ in files[:20])
            + (f"\n- ……其余 {len(files) - 20} 张见目录" if len(files) > 20 else "")
            + f"\n- 输入文件：{src}"
            + "\n图片已保存到会话工作区，用户可在对话中查看和下载。"
        ))

    return [
        FunctionTool(
            func=pdf_to_docx,
            name="pdf_to_docx",
            description=(
                "将 PDF 转换为 Word 文档（.docx），保留原版面（段落、图片、表格位置），"
                "结果写入会话工作区并返回文件路径。当用户要求把 PDF 转成 Word、"
                "转成可编辑文档时调用；不要在沙箱中手写 python 脚本重建文档。"
                "支持 start_page / end_page 分批转换大文档。"
            ),
        ),
        FunctionTool(
            func=pdf_to_markdown,
            name="pdf_to_markdown",
            description=(
                "将 PDF 文本层抽取为 Markdown（.md），按字号还原标题层级，"
                "可选导出内嵌图片并写入图片引用，结果写入会话工作区。"
                "当用户要求把 PDF 转成 Markdown、提取 PDF 文字内容时调用。"
            ),
        ),
        FunctionTool(
            func=extract_pdf_assets,
            name="extract_pdf_assets",
            description=(
                "导出 PDF 内嵌图片（插图、logo、扫描页图像等）到工作区目录，"
                "非通用格式统一转 PNG。当用户要求提取 PDF 里的图片时调用。"
            ),
        ),
        FunctionTool(
            func=pdf_to_images,
            name="pdf_to_images",
            description=(
                "将 PDF 逐页渲染为 PNG 图片到工作区目录（默认 150dpi，可调），"
                "支持 start_page / end_page 分批。当用户要求 PDF 转图片、"
                "每页导出为图片、PDF 截图时调用；Word/Excel/PPT 转图片"
                "可先转 PDF 再用本工具。"
            ),
        ),
        FunctionTool(
            func=docx_to_pdf,
            name="docx_to_pdf",
            description=(
                "将 Word 文档（.docx）转换为 PDF（LibreOffice 保真转换，原页面设置、"
                "页眉页脚、页码、分栏与编号均保留），结果写入会话工作区并返回路径。"
                "当用户要求 Word 转 PDF 时调用，不要在沙箱中手写转换脚本。"
            ),
        ),
        FunctionTool(
            func=xlsx_to_pdf,
            name="xlsx_to_pdf",
            description=(
                "将 Excel 工作簿（.xlsx）转换为 PDF（LibreOffice 保真转换，保留"
                "工作表分页、打印区域、页眉页脚与打印方向），结果写入会话工作区。"
                "当用户要求 Excel 转 PDF、表格转 PDF 时调用，不要手写脚本拼表格。"
            ),
        ),
        FunctionTool(
            func=pptx_to_pdf,
            name="pptx_to_pdf",
            description=(
                "将 PowerPoint 演示文稿（.pptx）转换为 PDF（LibreOffice 保真转换，"
                "保留页面尺寸、母版背景与版式），结果写入会话工作区。"
                "当用户要求 PPT 转 PDF、演示文稿转 PDF 时调用。"
            ),
        ),
    ]
