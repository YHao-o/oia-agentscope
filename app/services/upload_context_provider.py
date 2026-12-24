"""上传文件上下文模块：解析内容注入提示词 + 解析等待轮询。

从 orchestrator_service.py 外移的纯函数，只读
request.app.state.upload_file_dao，不依赖服务实例状态。
"""
import asyncio
import json
import logging
import time
import uuid
from typing import Any, AsyncGenerator, Optional

from agentscope.event import (
    ToolCallStartEvent,
    ToolCallEndEvent,
    ToolResultStartEvent,
    ToolResultEndEvent,
)

from app.config import UPLOAD_PARSE_TIMEOUT

logger = logging.getLogger(__name__)

# 上传文件解析内容注入提示词的头部标记与单文件截断上限（防超上下文）
_UPLOAD_CTX_HEADER = "【用户本轮上传文件解析内容】"
_UPLOAD_CTX_MAX_CHARS = 30000

# 提问时若上传文件仍在解析：轮询等待的总超时与间隔（秒）。
# 等待窗口与解析侧统一超时（UPLOAD_PARSE_TIMEOUT）保持一致——若等待窗口
# 早于解析真正结束，会把"仍在解析"误报为"解析超时"（图片走 MinerU OCR
# 常超过 15s）。超时后不再等待，改为在提示词中注入未完成提示。
_UPLOAD_WAIT_TIMEOUT = float(UPLOAD_PARSE_TIMEOUT)
_UPLOAD_WAIT_POLL_INTERVAL = 1.0

# 等待窗口结束后 status 仍为 pending/parsing 的文件：注入"仍在解析中"提示，
# 而非"解析超时/解析失败"。二者的区别很关键——真正失败的文件，其解析服务会在
# 统一超时（UPLOAD_PARSE_TIMEOUT）内把失败文案写进 parsed_content，走 rows 分支；
# 仍出现在这里的是排队未开始或后台任务尚未收尾的文件，尚未失败。
# 若此处误报"解析超时"，模型会把"其实解析成功、只是慢"的文件说成失败。
_UPLOAD_STILL_PARSING_HINTS = {
    "mineru": "该文件仍在解析中（MinerU 解析尚未完成），请告知用户稍后重试，不要声称该文件解析失败或超时。",
    "asr": "该文件仍在解析中（音频转写尚未完成），请告知用户稍后重试，不要声称该文件解析失败或超时。",
    "legacy": "该文件为旧版 Office 格式（.doc/.xls/.ppt），正在经 LibreOffice 转换并解析中，请告知用户稍后重试，不要声称该文件解析失败或超时。",
}
_UPLOAD_STILL_PARSING_HINT_DEFAULT = (
    "该文件仍在解析中，请告知用户稍后重试，不要声称该文件解析失败或超时。"
)

# PPT/PPTX 系列扩展名：模板/版式类任务必须读原件。MinerU 产出的
# uploads/*.pptx.md 只有文字，没有母版、配色、字体与形状位置，模型据其
# "研究模板风格"必然失真（并多出"先读 md 再恢复原件"的一轮往返）。
_PPT_ORIGINAL_EXTS = (".ppt", ".pptx", ".pptm", ".potx", ".potm")

# PPT 原件优先声明：紧随"本轮上传文件"段落，压过"优先读 .md 解析副本"的默认口径。
# 只对"模板/版式类任务"生效：纯读取、总结文字内容的任务仍以 .md 为主，
# 避免通用问答/制度问答等非模板意图被迫去解析二进制原件（慢且无收益）。
_PPT_ORIGINAL_PRIORITY_NOTICE = (
    "PPT 原件优先：当任务涉及 PPT/PPTX 的模板参考、风格复刻、模板填充或改稿时，"
    "一律以沙箱 uploads_raw/ 下的原件（保留原文件名）为准；uploads/ 下的 "
    ".pptx.md 仅可用于读取文字内容，不得据其判断版式、配色、字体与母版。"
    "纯读取或总结文字内容的任务仍以 .md 为主，不要为此恢复原件。"
    "原件不在沙箱时先调用 RestoreUploadOriginal（参数为原文件名）恢复，"
    "仍无法恢复再如实告知用户只能基于文本处理。"
)

# 上传目录只读约定：uploads/ 与 uploads_raw/ 被 _detect_and_emit_files 的
# exclude_prefixes 排除在产物回传之外，就地改动用户拿不到；且 uploads_raw/
# 是服务端原件的临时副本（沙箱重建后不自动回填，恢复时会被服务端原件覆盖），
# 改动会丢失。要求模型把"修改类"结果另存到工作区根目录。
_UPLOAD_READONLY_NOTICE = (
    "上传目录只读：uploads/ 与 uploads_raw/ 只用于读取原始内容，禁止就地修改、"
    "覆盖或另存回这两个目录——它们不会回传给用户（用户拿不到修改后的文件），"
    "且 uploads_raw/ 原件在沙箱重建后不保留、恢复时会被服务端原件覆盖，改动会"
    "丢失。凡是需要交付修改结果的任务（删改段落、替换内容、转换格式、批注等），"
    "一律在工作区根目录或技能约定的输出目录另存为新文件（如「原名_修改版.docx」"
    "保留原扩展名），并在回复中说明新文件名。"
)

# 文件选择规则：对齐成熟产品的「附件属于消息、历史文件是资源」约定。
# 本轮上传文件优先，但用户点名历史文件时仍须使用历史文件——不能一刀切
# 只用本轮文件，否则「把刚才生成的 word 转成 PDF」会被错误地替换。
_FILE_SELECTION_RULES = (
    "【文件使用规则】\n"
    "1. 文件处理类工具（格式转换、读取原件等）的输入路径，用户未点名历史文件时，"
    "一律取本轮上传文件清单中的路径（原件优先 uploads_raw/，仅需文字内容时用 "
    "uploads/ 解析副本）。\n"
    "2. 用户点名历史文件（如「刚才生成的」「上一个」「那个 报告.xlsx」）时，"
    "使用对应历史文件路径，不得替换为本轮上传文件。\n"
    "3. 同类候选有多个且用户未点名时，先向用户确认要处理哪一个，不要自行猜测。"
)

# 解析失败文案约定：真正解析失败的文件，其正文即以「解析失败」/「解析超时」开头。
_UPLOAD_FAILURE_NOTICE = (
    "说明：若某文件正文以「解析失败」或「解析超时」开头，表示该文件未能解析"
    "成功。请先调用 RestoreUploadOriginal 恢复原件（参数为原文件名），再读取"
    "（.doc 用 ReadDoc、.xls 用 ReadXls；.docx/.xlsx 可用 bash 调用 "
    "python-docx/openpyxl）；原件也无法恢复时如实告知用户，不要编造内容；"
    "其余文件为正常解析结果。"
)

# 文件状态 → 展示标记（档案/提示共用）
_STATUS_MARKS = {
    "completed": "解析成功",
    "failed": "解析失败",
    "parsing": "解析中",
    "pending": "解析中",
}


def _get_upload_dao(request: Any):
    """从 app.state 取 upload_file_dao，无 request 时返回 None。"""
    if request is None:
        return None
    return getattr(request.app.state, "upload_file_dao", None)


async def wait_for_upload_parsing(
    request: Any, session_id: Optional[str]
) -> AsyncGenerator[str, None]:
    """存在解析中的未绑定上传文件时，轮询等待其完成（最多 _UPLOAD_WAIT_TIMEOUT 秒）。

    等待期间发一对 TOOL_CALL_START/TOOL_CALL_END 事件（tool_call_name
    "等待mineru文件解析完成"，id 随机造，仅用于前端展示）；
    DAO 异常静默结束（不等待、不发事件），不影响问答主流程。
    """
    if request is None or not session_id:
        return
    dao = _get_upload_dao(request)
    if dao is None:
        return
    try:
        parsing = await dao.load_unbound_parsing(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 查询解析中上传文件失败", exc_info=True)
        return
    if not parsing:
        return

    reply_id = f"upload-wait-{uuid.uuid4().hex[:12]}"
    tool_call_id = f"upload-wait-{uuid.uuid4().hex[:12]}"
    tool_name = "mineru文件解析"
    yield (
        "data: "
        + ToolCallStartEvent(
            reply_id=reply_id,
            tool_call_id=tool_call_id,
            tool_call_name=tool_name,
            metadata={"files": [r.get("filename", "") for r in parsing]},
        ).model_dump_json()
        + "\n\n"
    )
    deadline = time.monotonic() + _UPLOAD_WAIT_TIMEOUT
    # 结束标志要带结果：只发一个无状态的 END，前端无法区分"解析完成"与
    # "等待超时、文件仍在后台解析"，超时后卡片会一直停在解析中的观感
    outcome, last_parsing = "completed", []
    while True:
        await asyncio.sleep(_UPLOAD_WAIT_POLL_INTERVAL)
        try:
            parsing = await dao.load_unbound_parsing(session_id)
        except Exception:
            logger.warning("[OrchestratorService] 轮询解析状态失败，停止等待", exc_info=True)
            outcome = "unknown"
            break
        if not parsing:
            break
        if time.monotonic() >= deadline:
            outcome = "timeout"
            last_parsing = [
                str(r.get("filename") or "") for r in parsing
            ]
            break
    # 先取 JSON 文本再解析：事件里的 created_at 等字段在 model_dump() 下仍是
    # datetime，直接 json.dumps 会抛 TypeError 打断整条流
    end_event = json.loads(
        ToolCallEndEvent(
            reply_id=reply_id,
            tool_call_id=tool_call_id,
        ).model_dump_json()
    )
    # 描述带上等待结果：超时/异常时让前端条目能说明"仍在后台解析"
    if outcome == "timeout":
        names = "、".join(n for n in last_parsing if n) or "上传文件"
        end_event["description"] = f"等待解析超时，{names} 仍在后台解析"
    elif outcome == "unknown":
        end_event["description"] = "解析状态未知，继续回答"
    else:
        end_event["description"] = "文件解析完成"
    yield "data: " + json.dumps(end_event, ensure_ascii=False) + "\n\n"
    # 补结果阶段：前端 TOOL_CALL_END 只代表"入参吐完"，状态仍是 streaming；
    # 只有 TOOL_RESULT_END 才会 finalizeModule 停转圈。伪工具没有真实结果，
    # 但必须补齐这段事件对，否则步骤行一直转到整轮结束才消失。
    yield (
        "data: "
        + ToolResultStartEvent(
            reply_id=reply_id,
            tool_call_id=tool_call_id,
            tool_call_name=tool_name,
        ).model_dump_json()
        + "\n\n"
    )
    yield (
        "data: "
        + ToolResultEndEvent(
            reply_id=reply_id,
            tool_call_id=tool_call_id,
            state="success",
        ).model_dump_json()
        + "\n\n"
    )


async def load_upload_context(
    request: Any,
    session_id: Optional[str],
    sandbox_files: Optional[list[str]] = None,
    sandbox_originals: Optional[list[str]] = None,
) -> str:
    """检索该会话未绑定消息的上传文件解析内容，拼接为提示词片段。

    sandbox_files：已成功写入沙箱的解析文件相对路径（persist_upload_files_to_workspace
    的返回值）。非空时注入"已保存到沙箱可读取"的就近声明，空时注入"不在沙箱勿查找"。
    sandbox_originals：已成功写入沙箱的原件相对路径（uploads_raw/），用于告知
    模型 .doc/.xls 原件可用 ReadDoc/ReadXls 读取。

    上传文件在 /upload 时即后台解析入库（见 file_parse_service）；
    此处只取 message_id IS NULL 且解析内容非空的记录（失败文案也算，
    让 agent 诚实告知用户）。检索失败静默返回空串，不影响问答主流程。
    """
    if request is None or not session_id:
        return ""
    dao = _get_upload_dao(request)
    if dao is None:
        return ""
    try:
        rows = await dao.load_unbound_parsed(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 检索上传文件解析内容失败", exc_info=True)
        return ""
    # 等待窗口结束后仍未完成解析的文件：注入"仍在解析中"提示（agent 如实告知用户稍后重试）
    try:
        parsing_rows = await dao.load_unbound_parsing(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 检索解析中上传文件失败", exc_info=True)
        parsing_rows = []
    if not rows and not parsing_rows:
        # 本轮无新文件：仍返回会话历史文件档案（若有），供历史文件指代寻址
        return await _build_session_archive(dao, session_id)
    parts = [_UPLOAD_CTX_HEADER]
    # 历史文件档案前置并降级：此前档案拼在整个块末尾，是离模型生成最近的强
    # 信号，会压过"以本轮文件为主"的声明，使模型优先去读沙箱里的历史文件
    # （多轮上传串答的根因之一）。前置 + 降级为"仅点名才用"后，
    # 离模型最近的强信号变成本轮文件声明与末尾锚点。
    archive = await _build_session_archive(dao, session_id, has_new_files=True)
    if archive:
        parts.append(archive)
    # 就近约束：写在任务现场（用户问题尾部）的指令约束力远高于系统提示词/技能里
    # 的远处声明——直接决定模型是否会去沙箱文件系统找文件。
    # 同时做指代消歧：沙箱 uploads/ 与对话历史里可能残留此前轮次的旧文件，
    # 必须明确"这个文件"默认指本轮新上传的文件（多轮上传串答的根因之一）
    # PPT/PPTX 原件优先：模板/版式类任务不能从 .md 推断视觉风格（解析副本只有
    # 文字）。命中时把原件口径提到 .md 之前，避免"先读 .md → 发现没有版式 →
    # 再恢复原件"的往返（用户侧表现为"读不懂模板 + 慢"）。
    ppt_originals = [
        p for p in (sandbox_originals or [])
        if p.lower().endswith(_PPT_ORIGINAL_EXTS)
    ]
    # 以本轮上传记录的文件名为准判断"是否有 PPT 上传"（路径字符串可能被
    # 改名或与解析副本混用，按行判断更可靠）
    ppt_uploaded = any(
        str(row.get("filename") or "").lower().endswith(_PPT_ORIGINAL_EXTS)
        for row in rows
    )
    if sandbox_files:
        if ppt_originals:
            original_hint = (
                "本轮上传包含 PPT/PPTX 原件（"
                + "、".join(ppt_originals)
                + "）：当任务涉及模板参考、风格复刻、模板填充、改稿时，必须以该"
                "原件为版式依据，不能用 uploads/ 下的 .pptx.md 推断版式、配色、"
                "字体或母版（.md 只有文字）；若只是读取、总结文字内容，用 .md 即可。"
                "读取原件：bash 中用 python-pptx 解析，或按技能流程处理；"
                "沙箱重建后 uploads_raw/ 为空时，先调用 "
                "RestoreUploadOriginal（参数为原文件名）恢复再读。其余文件："
                ".doc/.xls 用 ReadDoc/ReadXls，.docx/.xlsx 用 bash + "
                "python-docx/openpyxl；不要用 Read 工具直接读二进制文件。"
            )
        elif sandbox_originals:
            original_hint = (
                "本轮上传原件已写入沙箱 uploads_raw/（保留原文件名）。"
                "若沙箱重建后该目录为空，先调用 RestoreUploadOriginal"
                "（参数为原文件名）恢复，再读取原件。优先读取 uploads/ 下的 "
                ".md 解析副本；只有以下情况才读原件："
                "① .doc / .xls 旧格式（用 ReadDoc / ReadXls 工具）；"
                "② 需要原始表格数值、公式或文档结构；"
                "③ .md 内容显示解析失败。.docx/.xlsx 原件可在 bash 中用 "
                "python-docx / openpyxl 读取。不要用 Read 工具直接读二进制文件，"
                "会返回乱码。"
            )
        else:
            original_hint = (
                "本轮上传的原件未写入沙箱 uploads_raw/；确需原件时先调用 "
                "RestoreUploadOriginal（参数为原文件名）恢复，再读取。"
                "否则请基于解析文本回答。"
            )
        # 回答锚点随原件类型切换：PPT 以原件为版式依据，其余以 .md 文本为主
        answer_anchor = (
            "涉及版式与风格时以 uploads_raw/ 下的原件为准，仅需读取或总结文字"
            "内容时用 uploads/ 下的 .md，不要向用户表示找不到文件）。"
            if ppt_originals
            else "请基于以下文本或沙箱中对应 .md 文件回答，不要向用户表示找不到文件）。"
        )
        parts.append(
            "以下是用户本轮新上传、此前未处理过的文件（解析文本已同步保存到"
            "沙箱工作目录 uploads/ 下，文件名为「主文件名+原扩展名+.md」，"
            "如 报告.pdf → uploads/报告.pdf.md；"
            + original_hint
            + answer_anchor
            + "沙箱 uploads/ 目录中还可能留有此前轮次的历史文件，对话历史里也可能"
            "出现过旧文件内容；除非用户明确点名，回答应基于本轮新上传的文件——"
            "用户提问指代不明确（如\"这个文件\"）时，默认指本轮新上传的文件。"
        )
    elif sandbox_originals:
        parts.append(
            "注意：以下为用户本轮新上传、此前未处理过的文件。解析文本未能写入"
            "沙箱 uploads/，但原件已写入 uploads_raw/（保留原文件名）。"
            "请优先基于以下文本回答；确需读取原件时，.doc/.xls 用 "
            "ReadDoc/ReadXls，.docx/.xlsx 用 bash + python-docx/openpyxl，"
            ".pptx 用 bash + python-pptx 解析，"
            "不要用 Read 工具直接读二进制文件。沙箱重建后若 uploads_raw/ 为空，"
            "先调用 RestoreUploadOriginal（参数为原文件名）恢复再读。"
            "用户提问指代不明确（如\"这个文件\"）时，默认指本轮新上传的文件。"
        )
    else:
        parts.append(
            "注意：以下为用户本轮新上传、此前未处理过的文件。解析文本未写入"
            "沙箱 uploads/（沙箱里可能只有此前轮次的旧文件副本，见上方档案）。"
            "请直接基于以下文本回答，不要尝试在沙箱中查找本轮新上传的解析文件；"
            "确需原件时，先调用 RestoreUploadOriginal（参数为原文件名）恢复，"
            "再读取。不要向用户表示找不到文件。用户提问指代不明确（如"
            "\"这个文件\"）时，默认指本轮新上传的文件，不要回答成对话历史中"
            "出现过的旧文件内容。"
        )
    # PPT 原件优先声明：本轮有 PPT/PPTX 上传时压过上面的"优先读 .md"默认口径
    if ppt_uploaded:
        parts.append(_PPT_ORIGINAL_PRIORITY_NOTICE)
    # 上传目录只读：有上传时都提示，避免模型把修改结果写回 uploads/uploads_raw
    parts.append(_UPLOAD_READONLY_NOTICE)
    # 失败文案约定：无论文件是否落盘沙箱，都提示模型正确解读失败文案
    parts.append(_UPLOAD_FAILURE_NOTICE)
    # 本轮文件清单（逐项给出可直接传参的路径）+ 文件选择规则：
    # 只写"原件在 uploads_raw/"不够，模型仍需自行拼路径，容易改用
    # 上一轮留在工作区根目录的产物（多轮文件串用）。
    file_list = _build_current_file_list(rows, sandbox_files, sandbox_originals)
    if file_list:
        parts.append(file_list)
        parts.append(_FILE_SELECTION_RULES)
    for row in rows:
        content = (row.get("parsed_content") or "")[:_UPLOAD_CTX_MAX_CHARS]
        parts.append(f"=== 文件名: {row.get('filename', '')} ===")
        parts.append(content)
    for row in parsing_rows:
        hint = _UPLOAD_STILL_PARSING_HINTS.get(
            row.get("parse_type"), _UPLOAD_STILL_PARSING_HINT_DEFAULT
        )
        parts.append(f"=== 文件名: {row.get('filename', '')} ===")
        parts.append(hint)
    # 末尾锚点：让"围绕本轮文件回答"成为离模型生成最近的指令，
    # 避免模型被档案/历史里的旧文件内容带偏（多轮上传串答）
    parts.append("本轮请围绕上述本轮上传的文件回答。")
    return "\n".join(parts)


def append_upload_context(text: str, upload_ctx: str) -> str:
    """把上传文件上下文追加到文本尾部（上下文为空时原样返回）。"""
    if not upload_ctx:
        return text
    return f"{text}\n\n{upload_ctx}"


def _build_current_file_list(
    rows: list, sandbox_files: Optional[list], sandbox_originals: Optional[list]
) -> str:
    """逐项列出本轮上传文件的沙箱可访问路径（原件 / 解析副本）。

    模型拿到可直接复制的路径后，不必自行拼接 uploads_raw/<文件名>，
    也就不会退回使用工作区根目录里上一轮的产物。仅列出确实写入成功的
    路径；无任何可用路径时返回空串。
    """
    originals = set(sandbox_originals or [])
    parsed = set(sandbox_files or [])
    lines: list[str] = []
    for row in rows or []:
        fn = row.get("filename", "")
        if not fn:
            continue
        safe = _sandbox_safe_name(fn)
        paths: list[str] = []
        if f"uploads_raw/{safe}" in originals:
            paths.append(f"原件 uploads_raw/{safe}")
        if f"uploads/{safe}.md" in parsed:
            paths.append(f"解析副本 uploads/{safe}.md")
        if paths:
            lines.append(f"- {fn}（{'；'.join(paths)}）")
    if not lines:
        return ""
    return "【本轮上传文件清单】\n" + "\n".join(lines)


def _sandbox_safe_name(filename: str) -> str:
    """文件名安全化：去路径部分，非法字符替换为下划线，保留中文字符。"""
    import re

    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", base).strip("._")
    return safe or "upload.md"


async def persist_upload_files_to_workspace(
    request: Any,
    session_id: Optional[str],
    user_id: Optional[str],
    workspace_manager: Any,
) -> dict:
    """把未消费上传文件的解析文本写入沙箱工作目录（uploads/xxx.md）。

    模型习惯到沙箱文件系统找用户上传的文件；本函数把解析文本及原件
    落成沙箱实体文件（uploads/ 与 uploads_raw/），让模型"找了也找得到"。

    返回 {"file_ids": 本轮消费的文件 id 列表, "sandbox_files": 成功
    写入的相对路径列表, "sandbox_originals": 成功写入的原件路径列表}：
    file_ids 供轮末 bind_message_id 精确绑定（只绑本轮真正消费过的文件）。
    任何失败仅告警并跳过，降级为纯注入模式（load_upload_context 走
    sandbox_files=None 分支）。

    另含沙箱自愈：沙箱被淘汰重建后会话目录为空，已绑定文件不会再
    走注入链路；对沙箱中缺失的历史解析文件与原件做幂等补写。
    """
    empty: dict = {"file_ids": [], "sandbox_files": [], "sandbox_originals": []}
    if not (request and session_id and user_id and workspace_manager):
        return empty
    dao = _get_upload_dao(request)
    if dao is None:
        return empty
    try:
        rows = await dao.load_unbound_parsed(session_id)
    except Exception:
        logger.warning(
            "[upload_persist] 查询未消费上传文件失败，跳过沙箱写入", exc_info=True
        )
        return empty
    file_ids: list = []
    written: list[str] = []
    originals: list[str] = []
    for row in rows:
        content = row.get("parsed_content") or ""
        if not content:
            continue
        fid = row.get("id")
        if fid is not None:
            file_ids.append(fid)
        rel = f"uploads/{_sandbox_safe_name(row.get('filename', ''))}.md"
        try:
            ok = await workspace_manager.write_session_file(
                user_id, session_id, rel, content
            )
        except Exception:
            logger.warning(
                f"[upload_persist] 写入沙箱失败 rel={rel}，跳过", exc_info=True
            )
            ok = False
        if ok:
            written.append(rel)
        original_rel = await _write_original_to_sandbox(
            workspace_manager, user_id, session_id, row
        )
        if original_rel:
            originals.append(original_rel)
    if written:
        logger.info(
            "[upload_persist] 已写入 %s 个解析文件到沙箱 uploads/: %s",
            len(written), written,
        )
    if originals:
        logger.info(
            "[upload_persist] 已写入 %s 个原件到沙箱 uploads_raw/: %s",
            len(originals), originals,
        )
    await _heal_missing_upload_files(dao, workspace_manager, user_id, session_id)
    return {
        "file_ids": file_ids,
        "sandbox_files": written,
        "sandbox_originals": originals,
    }


async def _write_original_to_sandbox(
    workspace_manager: Any,
    user_id: str,
    session_id: str,
    row: dict,
    existing: Optional[set] = None,
) -> Optional[str]:
    """把一条上传记录的原件写入沙箱 uploads_raw/，返回相对路径。

    原件缺失（如音频未持久化）或写入失败返回 None，调用方静默降级。
    existing：沙箱现有文件集合，命中时跳过（自愈幂等用）。
    """
    fid = row.get("id")
    filename = row.get("filename", "")
    if fid is None or not filename:
        return None
    rel = f"uploads_raw/{_sandbox_safe_name(filename)}"
    if existing is not None and rel in existing:
        return None
    from app.services.upload_original_store import load_original

    writer = getattr(workspace_manager, "write_session_binary_file", None)
    if writer is None:
        return None
    data = await load_original(session_id, fid, filename)
    if not data:
        return None
    try:
        ok = await writer(user_id, session_id, rel, data)
    except Exception:
        logger.warning(
            f"[upload_persist] 写入沙箱原件失败 rel={rel}，跳过", exc_info=True
        )
        return None
    return rel if ok else None


async def _heal_missing_upload_files(
    dao: Any,
    workspace_manager: Any,
    user_id: str,
    session_id: str,
) -> None:
    """沙箱自愈：补写已绑定但沙箱中缺失的历史解析文件。

    沙箱重建后 /data/workspaces/{session} 为空目录，而正常注入链路只
    处理未绑定文件——历史文件将永久"消失"。此处按 list_session_files
    的现状做缺失补写（幂等：已存在则跳过），失败仅告警不影响主流程。

    原件不回填：重建时全量回传 uploads_raw/ 会把几十 MB 的原件逐个写回，
    明显拖慢沙箱恢复。原件改为模型按需调用 RestoreUploadOriginal 工具
    从后端持久化目录恢复。
    """
    try:
        all_rows = await dao.load_all_parsed(session_id)
    except Exception:
        logger.warning(
            "[upload_persist] 查询会话历史解析文件失败，跳过自愈", exc_info=True
        )
        return
    if not all_rows:
        return
    try:
        existing = await workspace_manager.list_session_files(user_id, session_id)
    except Exception:
        logger.warning(
            "[upload_persist] 列举沙箱会话文件失败，跳过自愈", exc_info=True
        )
        return
    healed: list[str] = []
    for row in all_rows:
        if row.get("message_id") is None:
            continue  # 未绑定文件本轮已正常写入，无需自愈
        rel = f"uploads/{_sandbox_safe_name(row.get('filename', ''))}.md"
        if rel not in existing:
            try:
                ok = await workspace_manager.write_session_file(
                    user_id, session_id, rel, row.get("parsed_content") or ""
                )
            except Exception:
                ok = False
            if ok:
                healed.append(rel)
    if healed:
        logger.info(
            "[upload_persist] 沙箱自愈补写 %s 个历史解析文件: %s",
            len(healed), healed,
        )


async def has_unbound_uploads(request: Any, session_id: Optional[str]) -> bool:
    """该会话是否存在未绑定消息的上传文件（用于跳过问题改写）。

    检索失败静默返回 False（不影响问答主流程，仅照常做改写）。
    """
    if request is None or not session_id:
        return False
    dao = _get_upload_dao(request)
    if dao is None:
        return False
    try:
        return await dao.has_unbound_files(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 检查未绑定上传文件失败", exc_info=True)
        return False


async def _build_session_archive(
    dao: Any, session_id: str, *, has_new_files: bool = False
) -> str:
    """构建"本会话历史已处理文件"档案片段（仅已绑定 message_id 的文件）。

    只列文件名与沙箱副本路径、不注入全文，避免上下文膨胀。作用：
    后续轮次（含跨 agent 路由）点名/指代历史文件时，agent 可按档案
    直接读取沙箱 uploads/ 副本，弥补"注入只进当轮 agent 私有记忆"
    的跨轮断链。检索失败静默返回空串。

    has_new_files：本轮是否已注入新上传文件。为 True 时档案降级为
    "仅用户点名才用"，避免历史文件压过本轮文件、使模型去找旧材料
    回答本轮问题（多轮上传串答）。
    """
    try:
        rows = await dao.load_session_file_index(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 检索会话文件档案失败", exc_info=True)
        return ""
    bound = [r for r in rows if r.get("message_id") is not None]
    if not bound:
        return ""
    lines = [
        "【本会话历史已处理文件（历史上传）】",
        "以下文件在此前轮次由用户上传并处理过，解析副本保存在沙箱工作目录 uploads/ 下；"
        "需要原件时先调用 RestoreUploadOriginal（参数为原文件名）恢复，"
        "再使用 ReadDoc / ReadXls 或 bash 读取：",
    ]
    for r in bound:
        fn = r.get("filename", "")
        mark = _STATUS_MARKS.get(r.get("status"), r.get("status") or "未知状态")
        lines.append(f"- {fn}（{mark}，沙箱副本: uploads/{_sandbox_safe_name(fn)}.md）")
    if has_new_files:
        # 本轮已注入新文件：档案降级为"仅点名才用"，避免历史文件
        # 压过本轮文件、使模型去找旧材料回答本轮问题
        lines.append(
            "本轮已在上方提供新上传的文件，请以本轮文件为准回答；除非用户"
            "明确点名上述历史文件（如\"刚才那个文件\"），否则不要读取历史"
            "文件副本，也不要基于历史文件内容回答本轮问题。"
            "用户点名的是此前轮次生成的产物（如输出的 Word/PDF/表格）时，"
            "先调用 ListHistoryFiles 查询生成文件清单，再按清单路径处理，"
            "不要用本轮上传文件替换。"
        )
    else:
        lines.append(
            "用户点名或指代上述历史文件（如\"刚才那个文件\"）时，请先读取对应"
            "沙箱副本获取内容再处理；本轮未点名历史文件时无需读取。"
        )
    return "\n".join(lines)


async def build_recognizer_file_hint(request: Any, session_id: Optional[str]) -> str:
    """为意图识别构建"本轮上传文件"结构化提示（防历史文件名脑补）。

    意图识别 LLM 看得到历史上下文，曾把历史回复中的旧文件名补进子
    query（如"润色下<上轮失败文件>"）导致串答。此提示给出本轮未消费
    文件清单 + 约束：文件指代只能用本轮清单中的文件名；本轮为空时
    query 不得包含任何文件名。检索失败静默返回空串（不影响原行为）。
    """
    if request is None or not session_id:
        return ""
    dao = _get_upload_dao(request)
    if dao is None:
        return ""
    try:
        rows = await dao.load_session_file_index(session_id)
    except Exception:
        logger.warning("[OrchestratorService] 检索意图识别文件提示失败", exc_info=True)
        return ""
    if not rows:
        return ""
    current = [r for r in rows if r.get("message_id") is None]
    lines = ["【本轮新上传文件（未消费）】"]
    if current:
        for r in current:
            mark = _STATUS_MARKS.get(r.get("status"), r.get("status") or "未知状态")
            lines.append(f"- {r.get('filename', '')}（{mark}）")
    else:
        lines.append("无")
    lines.append(
        "约束：生成子意图 query 时，文件指代只能引用上面清单中的文件名；"
        "清单为\"无\"时，query 不得包含任何文件名，也不要从历史上下文中"
        "引用旧文件名。"
    )
    return "\n".join(lines)
