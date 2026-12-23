---
name: format_convert
description: |
  文件格式转换：PDF 转 Word（保留原版面）、PDF 转 Markdown（含内嵌图片）、PDF 转图片、Word/Excel/PPT 转 PDF（LibreOffice 保真转换）、导出 PDF 内嵌图片。当用户要求"PDF 转 Word / 转成可编辑文档 / PDF 转 Markdown / PDF 转图片 / Word·Excel·PPT 转 PDF / 提取 PDF 里的图片"时使用。
license: Apache-2.0
metadata:
  source: skill-dir
  tools:
    - pdf_to_docx
    - pdf_to_markdown
    - extract_pdf_assets
    - pdf_to_images
    - docx_to_pdf
    - xlsx_to_pdf
    - pptx_to_pdf
---

# 格式转换（PDF → Word / Markdown / 图片、Office → PDF、PDF 图片导出）

转换在宿主侧由固定实现完成，模型只负责确认文件路径、调用工具、转述结果。**禁止在沙箱里手写 python 脚本重建文档**（逐页搬运文字、用 python-docx 拼段落等），也不要逐页读取 PDF 内容再自行排版——既慢又容易丢版面。

---

## 1. 何时调用

- 用户要求 **PDF 转 Word**、转成可编辑文档、保留版式的转换 → `pdf_to_docx`
- 用户要求 **PDF 转 Markdown**、提取 PDF 文字内容 → `pdf_to_markdown`
- 用户要求 **提取/导出 PDF 里的图片**、插图、扫描页图像 → `extract_pdf_assets`
- 用户要求 **PDF 转图片**、每页导出为图片、PDF 截图 → `pdf_to_images`
- 用户要求 **Word（.docx）转 PDF** → `docx_to_pdf`
- 用户要求 **Excel（.xlsx）转 PDF**、表格转 PDF → `xlsx_to_pdf`
- 用户要求 **PPT（.pptx）转 PDF**、演示文稿转 PDF → `pptx_to_pdf`
- 用户要求 Word/Excel/PPT **转图片**：先 `docx_to_pdf` / `xlsx_to_pdf` / `pptx_to_pdf` 转 PDF，再 `pdf_to_images`

### 不适用场景

- 旧版 **.doc / .xls**：上传时已自动转换解析（uploads/ 下有 .md 副本）；需读原件时用 ReadDoc / ReadXls
- Markdown 排版导出 Word / PDF / Excel / 图片 → 用 md_to_docx / md_to_pdf / md_to_xlsx / md_to_png
- 只需读取文件内容来回答问题：直接读 `uploads/` 下已有解析副本，不必转换
- 扫描件需要 OCR 且要求保留文字：`pdf_to_markdown` 抽取不到文本时会明确提示，如实告知用户

---

## 2. 工具信息

| 工具 | 用途 | 输出 |
|------|------|------|
| `pdf_to_docx` | PDF → .docx，保留段落、图片、表格位置 | 工作区根目录 .docx |
| `pdf_to_markdown` | PDF → .md，按字号还原标题，导出内嵌图片 | 工作区根目录 .md + `<主名>_images/` |
| `extract_pdf_assets` | 导出 PDF 内嵌图片（非通用格式转 PNG） | 工作区 `<主名>_assets/` 目录 |
| `pdf_to_images` | PDF 逐页渲染 PNG（默认 150dpi，单次 ≤50 页） | 工作区 `<主名>_pages/` 目录 |
| `docx_to_pdf` | .docx → .pdf，LibreOffice 保真转换 | 工作区根目录 .pdf |
| `xlsx_to_pdf` | .xlsx → .pdf，保留工作表分页与打印设置 | 工作区根目录 .pdf |
| `pptx_to_pdf` | .pptx → .pdf，保留页面尺寸与母版版式 | 工作区根目录 .pdf |

- 转换在宿主完成，沙箱只提供文件；PDF 输入上限 80MB、单次 500 页，Office 文档输入上限 50MB
- 结果写入**工作区根目录**（`uploads/`、`uploads_raw/` 只读，禁止就地改写）
- **中间产物写 `.work/`**：只用于自己继续处理、不交付给用户的文件（页面渲染图、
  抽取的插图、临时转换件）必须用 `output_dir` / `image_dir` / `output_file_name`
  显式指到 `.work/` 下（如 `.work/报告_pages`、`.work/报告_assets`）；用户明确要
  下载的最终文件才放工作区根目录。`.work/` 下的文件不会返回给用户，也不会进入
  历史文件清单
- Office → PDF 由 LibreOffice 排版引擎完成，页面设置、页眉页脚、页码、
  分栏、编号与字体样式均按原文档还原；仅当原文档使用了环境未安装的字体时，
  该字体会被替换——此时如实告知用户，不要声称完全一致

---

## 3. 工具参数

### pdf_to_docx

| 参数 | 必填 | 说明 |
|------|------|------|
| `pdf_path` | 是 | 工作区内 PDF 相对路径，如 `uploads_raw/报告.pdf` |
| `output_file_name` | 否 | 输出文件名，默认沿用 PDF 主名，扩展名固定 .docx |
| `start_page` / `end_page` | 否 | 1 基页码区间（含端点），大文档分批转换时使用 |

### pdf_to_markdown

| 参数 | 必填 | 说明 |
|------|------|------|
| `pdf_path` | 是 | 同上 |
| `output_file_name` | 否 | 输出 .md 文件名，默认沿用 PDF 主名 |
| `with_images` | 否 | 是否导出内嵌图片并写入引用，默认 `true` |
| `image_dir` | 否 | 图片目录，默认 `<输出主名>_images` |

### extract_pdf_assets

| 参数 | 必填 | 说明 |
|------|------|------|
| `pdf_path` | 是 | 同上 |
| `output_dir` | 否 | 图片输出目录，默认 `<PDF主名>_assets` |
| `min_side` | 否 | 最小边像素阈值，默认 64，用于过滤图标/装饰线 |
| `min_bytes` | 否 | 最小字节阈值，默认 5120 |

### docx_to_pdf / xlsx_to_pdf / pptx_to_pdf

| 参数 | 必填 | 说明 |
|------|------|------|
| `docx_path` / `xlsx_path` / `pptx_path` | 是 | 工作区内文件相对路径，如 `uploads_raw/报告.docx` |
| `output_file_name` | 否 | 输出 .pdf 文件名，默认沿用输入主名 |

### pdf_to_images

| 参数 | 必填 | 说明 |
|------|------|------|
| `pdf_path` | 是 | 同上 |
| `output_dir` | 否 | 图片输出目录，默认 `<PDF主名>_pages` |
| `dpi` | 否 | 渲染分辨率，默认 150（36-300） |
| `start_page` / `end_page` | 否 | 1 基页码区间（含端点），单次最多 50 页 |

---

## 4. 标准流程

1. **确认原件路径**：用户本轮上传的文件，解析副本在 `uploads/文件名.pdf.md`，原件需先 `restore_upload_original`（参数传原文件名）恢复到 `uploads_raw/文件名.pdf`；转换必须用原件，不要用 `.md` 副本反推。
2. **调用工具**：按用户目标选一个工具，`pdf_path` 传 `uploads_raw/xxx.pdf`。
3. **转述结果**：工具返回文件路径、页数、图片数量等信息，如实告知用户，并说明文件可在对话中查看/下载。
4. **后续可选**：用户还想把 Markdown 排版成 Word 时，再调 `md_to_docx`。

### 示例

```
用户：把这个 PDF 转成 Word
Agent：restore_upload_original("年度报告.pdf") →
       pdf_to_docx(pdf_path="uploads_raw/年度报告.pdf") →
       "已转换完成：年度报告.docx（共 32 页），可直接下载查看。"

用户：把 PDF 里的图片都提取出来
Agent：restore_upload_original("产品手册.pdf") →
       extract_pdf_assets(pdf_path="uploads_raw/产品手册.pdf") →
       "已导出 12 张图片到 产品手册_assets/，可在对话中查看。"

用户：PDF 前 10 页转成 Word，后面的先不用
Agent：pdf_to_docx(pdf_path="uploads_raw/长文档.pdf", start_page=1, end_page=10)

用户：把这份 Word 转成 PDF
Agent：restore_upload_original("通知.docx") →
       docx_to_pdf(docx_path="uploads_raw/通知.docx") →
       "已转换完成：通知.pdf（共 2 页），版式与原文档一致。"

用户：把报表 Excel 转成 PDF
Agent：restore_upload_original("季度报表.xlsx") →
       xlsx_to_pdf(xlsx_path="uploads_raw/季度报表.xlsx") →
       "已转换完成：季度报表.pdf（共 3 页）。"

用户：PPT 转成 PDF 发给别人
Agent：restore_upload_original("汇报.pptx") →
       pptx_to_pdf(pptx_path="uploads_raw/汇报.pptx") →
       "已转换完成：汇报.pdf（共 15 页）。"

用户：把 PDF 每页导出成图片
Agent：pdf_to_images(pdf_path="uploads_raw/宣传册.pdf", dpi=200) →
       "已导出 8 张 PNG 到 宣传册_pages/。"
```

---

## 5. 返回与错误处理

工具始终返回文本，不抛出异常：

| 场景 | 工具返回 | 应对 |
|------|---------|------|
| 路径非法 / 文件不存在 | 路径校验或读取失败提示 | 用 Glob 确认路径，必要时先恢复原件 |
| 非 .pdf 文件 | 必须为 .pdf 的提示 | 确认文件类型或改用文档技能 |
| 超过 80MB / 500 页 | 上限提示 | 提示用户拆分，或用 start_page/end_page 分批 |
| PDF 损坏或加密 | 解析失败提示 | 如实告知无法解析，不猜测内容 |
| 未抽取到文本 | 扫描件提示 | 说明需 OCR；可改用 extract_pdf_assets 导图 |
| 未找到内嵌图片 | 阈值提示 | 可调低 min_side / min_bytes 后重试 |

---

## 6. 使用要点

1. **一次调用完成转换**：不要逐页读取内容再自行拼装文档，也不要为"看清楚内容"先转 Markdown 再转 Word。
2. **不改上传目录**：转换结果一律输出到工作区根目录，`uploads/`、`uploads_raw/` 保持只读。
3. **如实转述**：只转述工具返回的页数、图片数、文件大小，不虚构版面细节（字体、页眉页脚等）。
4. **转换失败如实说明**：不声称文件已生成；给出可行的替代（分批转换、提取图片、改用 Markdown）。
5. **表格与复杂版面**：`pdf_to_docx` 尽量还原版面；`pdf_to_markdown` 不还原表格结构（按正文行输出），需要表格结构时优先转 Word。
