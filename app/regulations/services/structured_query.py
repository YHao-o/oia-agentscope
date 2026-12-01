"""结构化查询意图判定层（仅判定，不含处理器）。

判定一个问题是：
- ``structure``：询问某文档的章节 / 条款 / 附件 / 数量；
- ``enumerate``：列举某范围内的制度 / 文档清单；
- ``None``：普通问题，交回 RAG 检索。

防误劫持：仅正则命中还不够，必须同时出现「对象词」才判定为结构化意图，
否则一律返回 None 走普通 RAG（如「列出报销流程」「公司组织结构是怎样的」
「这个系统的目录」等）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from app.regulations.config import (
    REGULATIONS_ENUM_LIST_LIMIT,
    REGULATIONS_ENUM_SUMMARY_EXAMPLES,
)
from app.regulations.services.kb_client import KBClientError

# ---- 正则：结构 / 枚举 ----

_STRUCTURE_RE = re.compile(
    r"(几|多少|一共|总共|共)\s*[章节条款项附件部分]"
    r"|目录|章节|结构|大纲|分了几章"
)

_ENUMERATE_RE = re.compile(
    r"有哪些(制度|文件|文档)"
    r"|哪些制度"
    r"|列出"
    r"|清单"
    r"|都有什么制度"
    r"|包含哪些(规定|制度)"
    r"|都有哪些"
)

# ---- 词表 ----

# 枚举意图必须包含的对象词（缺则一律 None）
_ENUM_OBJ = ("制度", "规定", "办法", "文档", "文件")

# 结构意图必须包含的对象词（缺则一律 None）
_STRUCT_OBJ = ("制度", "规定", "办法", "文档", "文件", "章", "节", "条", "款", "项", "附件")

# 「疑似」闸用的量化词与对象词
_QUANT_WORDS = ("共", "一共", "总共", "多少", "几", "所有", "全部", "哪些", "包含", "都有", "有什么")
_OBJECT_WORDS = ("制度", "规定", "办法", "文档", "文件", "分类", "章", "节", "条", "附件", "目录")

_LLM_PROMPT_PREFIX = (
    "判断问题属于哪种：structure(问文档结构/数量)、"
    "enumerate(列某范围的制度/文档清单)、retrieval(查具体条款内容)。"
    "只回答一个英文单词。\n问题："
)


def _contains_any(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


def detect_structured_intent(question: str) -> Optional[str]:
    """严格关键词判定意图；返回 ``"structure" | "enumerate" | None``。

    必须同时满足「正则命中」+「含对象词」，否则 None（走 RAG）。
    """
    if not question:
        return None
    text = question.strip()

    if _ENUMERATE_RE.search(text) and _contains_any(text, _ENUM_OBJ):
        return "enumerate"

    if _STRUCTURE_RE.search(text) and _contains_any(text, _STRUCT_OBJ):
        return "structure"

    return None


def is_ambiguous_structured(question: str) -> bool:
    """「疑似」闸：同时含量化词与对象词时为 True。"""
    if not question:
        return False
    text = question.strip()
    return _contains_any(text, _QUANT_WORDS) and _contains_any(text, _OBJECT_WORDS)


def _parse_intent_answer(out: str) -> Optional[str]:
    """解析 LLM 意图回答，只认单个明确的 ``structure`` / ``enumerate``。

    否定句（``not`` / 不 / 非 / 无）与同时出现多个标签的回答一律视为不确定，
    避免「This is not enumerate; it is retrieval」被误判成枚举。
    """
    text = (out or "").strip().lower()
    if not text or re.search(r"\bnot\b|[不非无]", text):
        return None
    labels = set(re.findall(r"\b(structure|enumerate|retrieval)\b", text))
    if len(labels) > 1:
        return None
    if labels:
        label = labels.pop()
        return label if label in ("structure", "enumerate") else None
    if "制度清单" in text or "枚举" in text:
        return "enumerate"
    if "大纲" in text or "章节" in text or "结构" in text:
        return "structure"
    return None


async def confirm_structured_with_llm(
    question: str,
    llm_call_fn: Callable[[str], Awaitable[str]],
) -> Optional[str]:
    """用 LLM 复核疑似结构化问题；任何异常 → None。"""
    prompt = _LLM_PROMPT_PREFIX + question
    try:
        out = await llm_call_fn(prompt)
    except Exception:  # noqa: BLE001 — 任何异常都降级为 None
        return None
    return _parse_intent_answer(out)


# 问句尾起始标记：必须锚定到问句末尾，避免把「目录 / 大纲 / 结构」等
# 出现在文档名内部时误切（如「政府信息公开目录管理办法有多少章」）。
_DOC_NAME_TAIL_RE = re.compile(
    r"(?:的目录"
    r"|一共有?几章"
    r"|有几[章节条款项个]"
    r"|有多少[章节条款项个]"
    r"|一共几个附件"
    r"|分了几章"
    r"|章节?结构"
    r"|大纲"
    r"|包含哪些条)"
    r"\s*[？?。]?\s*$"
)


def extract_document_name(question: str) -> str:
    """剥离问句尾（几章 / 几条 / 目录 / 结构等），得到文档名。空则回退原句。"""
    if not question:
        return question
    m = _DOC_NAME_TAIL_RE.search(question)
    if not m:
        return question.strip() or question
    stripped = question[: m.start()].strip()
    # 切点后可能残留一个「的」（如「这份文档的章节结构」→「这份文档的」）
    if stripped.endswith("的"):
        stripped = stripped[:-1].strip()
    return stripped or question


# 指代词：只剩这些说明问句没点名具体文档（多轮追问常见，如「它有几章」）
_DEICTIC_TOKENS = (
    "它", "这个", "那个", "该", "上述", "刚才", "前面", "这份", "那本",
    "此", "本文", "本", "那",
)
# 通用对象词：没有区分度，不能算作具体文档名
_GENERIC_DOC_TOKENS = (
    "制度", "办法", "规定", "文件", "文档", "方案", "章节", "章", "节",
    "条", "款", "项", "附件", "目录", "的",
)


def has_concrete_document_name(question: str) -> bool:
    """剥离问句尾与指代/通用词后，是否仍剩余具体文档名。"""
    residual = extract_document_name(question)
    for token in _DEICTIC_TOKENS + _GENERIC_DOC_TOKENS:
        residual = residual.replace(token, "")
    return bool(_normalize_name(residual))


@dataclass
class StructuredResult:
    """结构化查询结果（Task 5 处理器产出）。"""

    answer: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)


# ---- 文本归一化 / 模糊匹配（文档名）----

# 归一化时剔除的标点与空白（含中文书名号、括号、顿号、问号/叹号等）
_NAME_PUNCT_RE = re.compile(r"[\s《》〈〉()（）\[\]【】.。、,，;；:：？！?!…～\-—_·|]+")

# 知识库命名的通用后缀，用于从问题里的部门简称反查（如「信科」→「信科知识库」）
_KB_SUFFIXES = ("知识库", "制度库", "文档库", "法规库", "库")

# 枚举问句里的功能词 / 对象词：剥离后剩余部分才视为「主题」
_ENUM_STOPWORDS = (
    "有哪些", "哪些", "列出", "清单", "都有什么", "都有哪些", "包含哪些",
    "有什么", "都有", "有没有", "制度", "规定", "办法", "文档", "文件",
    "所有", "全部", "一些", "相关", "这个", "这些", "那个", "那些",
    "请", "帮我", "帮忙", "一下", "一共", "总共", "分别", "都", "共",
    "看看", "查看", "的", "类", "吗", "呢", "啊",
    # 指代/泛指：避免「这个知识库/这个库有哪些制度」被误当成主题下钻
    "知识库", "制度库", "文档库", "法规库", "库", "本库", "全库",
    "该", "本", "里面", "里", "中", "这", "那",
)


def _normalize_name(text: str) -> str:
    """去掉空白与书名号/括号/顿号等标点，用于模糊比对。"""
    return _NAME_PUNCT_RE.sub("", text or "")


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度（用于模糊匹配打分）。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def fuzzy_pick_document(
    name: str, candidates: list[dict],
) -> tuple[Optional[dict], list[dict]]:
    """按「归一化公共子串长度 / 归一化名长度」打分，挑选最可能的文档。

    返回 ``(best | None, 候选列表)``：
    - 唯一最高分且显著高于次高（>=1.5x 且不低于 0.5）→ ``(best, [best])``；
    - 否则视为多义 → ``(None, top3)``；
    - 无候选 → ``(None, [])``。
    """
    if not candidates:
        return None, []

    norm_name = _normalize_name(name)
    denom = len(norm_name) or 1

    scored: list[tuple[float, dict]] = []
    for cand in candidates:
        norm_file = _normalize_name(cand.get("filename", ""))
        score = _lcs_len(norm_name, norm_file) / denom
        scored.append((score, cand))

    scored.sort(key=lambda x: x[0], reverse=True)
    top_score, top_cand = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0

    if top_score >= 0.5 and top_score >= 1.5 * second_score:
        return top_cand, [top_cand]
    return None, [cand for _, cand in scored[:3]]


def _flatten_candidates(data: dict) -> list[dict]:
    """把 items[].categories[].items[] 扁平化为去重的 ``{doc_id,filename}`` 列表。"""
    out: list[dict] = []
    seen: set[str] = set()
    for group in (data.get("items") or []):
        for cat in (group.get("categories") or []):
            for item in (cat.get("items") or []):
                doc_id = item.get("doc_id")
                if not doc_id or doc_id in seen:
                    continue
                seen.add(doc_id)
                out.append({"doc_id": doc_id, "filename": item.get("filename", "")})
    return out


async def _fetch_all_candidates(kb_client, kb_ids: list[str]) -> list[dict]:
    """分页（page_size=100）拉全文档，扁平化为候选列表。"""
    out: list[dict] = []
    seen: set[str] = set()
    page = 1
    while True:
        data = await kb_client.query_documents(kb_ids, page=page, page_size=100)
        for cand in _flatten_candidates(data):
            if cand["doc_id"] not in seen:
                seen.add(cand["doc_id"])
                out.append(cand)
        items = data.get("items") or []
        total = data.get("total", 0) or 0
        if not items or page * 100 >= total or page >= 50:
            break
        page += 1
    return out


# ---- 知识库 / 分类收敛辅助 ----

def _kb_core(kb_name: str) -> str:
    """取知识库核心名（去通用后缀），如「信科知识库」→「信科」。"""
    core = (kb_name or "").strip()
    for suf in _KB_SUFFIXES:
        if core.endswith(suf) and len(core) > len(suf):
            return core[: -len(suf)]
    return core


def _kb_referenced(question: str, kb_name: str) -> bool:
    """问题是否点名了该知识库（全名或部门简称出现在问题里）。"""
    if not kb_name:
        return False
    if kb_name in question:
        return True
    core = _kb_core(kb_name)
    return bool(core) and core != kb_name and core in question


def _converge_kb(question: str, groups: list[dict]) -> list[dict]:
    """按问题里点名的知识库收敛；一个都没点名则保留全部。"""
    referenced = [g for g in groups if _kb_referenced(question, g.get("kb_name", ""))]
    return referenced or groups


def _match_category(question: str, groups: list[dict]) -> Optional[dict]:
    """若问题点名了某个已有分类名，返回该分类 dict。

    仅认可长度 >= 3 的分类名（避免「安全」「文件」等短名误命中），
    且命中多个时取「最长」者（如「网络安全审计」优先于「网络安全」）。
    """
    best: Optional[dict] = None
    best_len = 0
    for group in groups:
        for cat in (group.get("categories") or []):
            cat_name = cat.get("category_name", "") or ""
            if len(cat_name) >= 3 and cat_name in question and len(cat_name) > best_len:
                best = cat
                best_len = len(cat_name)
    return best


def _find_category(data: dict, target: dict) -> Optional[dict]:
    """在下钻结果里按 category_id/名回找同一分类（下钻接口可能只回该分类）。"""
    target_id = target.get("category_id")
    target_name = target.get("category_name")
    for group in (data.get("items") or []):
        for cat in (group.get("categories") or []):
            if target_id and cat.get("category_id") == target_id:
                return cat
            if target_name and cat.get("category_name") == target_name:
                return cat
    return None


def _residual_topic(
    question: str, kb_names: list[str], cat_names: list[str],
) -> str:
    """剥离知识库名、分类名与功能词后残留的主题词；无则返回空串。"""
    residual = question
    for kb_name in kb_names:
        if kb_name:
            residual = residual.replace(kb_name, " ")
        core = _kb_core(kb_name)
        if core:
            residual = residual.replace(core, " ")
    for cat_name in cat_names:
        if cat_name:
            residual = residual.replace(cat_name, " ")
    for word in _ENUM_STOPWORDS:
        residual = residual.replace(word, " ")
    return _normalize_name(residual).strip()


# ---- 处理器：结构（outline）----

async def handle_structure(
    question: str, kb_ids: list[str], kb_client,
) -> StructuredResult:
    """回答「某文档几章 / 目录 / 条款数」类问题（走文档大纲接口）。"""
    try:
        if not kb_ids:
            return StructuredResult("没有可访问的知识库。", "structure", {})

        name = extract_document_name(question)
        data = await kb_client.query_documents(kb_ids, page_size=50, search=name)
        candidates = _flatten_candidates(data)
        if not candidates:
            candidates = await _fetch_all_candidates(kb_client, kb_ids)

        best, cands = fuzzy_pick_document(name, candidates)
        if best is None:
            if cands:
                listed = "、".join(f"《{c['filename']}》" for c in cands)
                answer = f"找到多个候选文档：{listed}，请补充更准确的文档名。"
                return StructuredResult(answer, "structure", {"candidates": cands})
            return StructuredResult(
                "未找到该文档，请补充更准确的文档名。", "structure", {},
            )

        outline = await kb_client.query_document_outline(best["doc_id"])
        if not outline.get("structured"):
            answer = f"《{best['filename']}》未做章节结构解析，可按全文检索。"
            return StructuredResult(
                answer, "structure", {"doc_id": best["doc_id"]},
            )

        answer = f"《{best['filename']}》共 {outline.get('chapter_count', 0)} 章"
        chapters = outline.get("chapters") or []
        if chapters:
            titles = [ch.get("title", "") for ch in chapters[:10]]
            answer += "：" + "、".join(titles)
        answer += (
            f"（共 {outline.get('section_count', 0)} 节、"
            f"{outline.get('article_count', 0)} 条、"
            f"{outline.get('attachment_count', 0)} 个附件）"
        )
        return StructuredResult(
            answer, "structure",
            {"doc_id": best["doc_id"], "outline": outline},
        )
    except KBClientError:
        return StructuredResult(
            "知识库服务暂时不可用，请稍后再试。", "structure", {},
        )


# ---- 处理器：枚举（enumerate）----

def _group_total(
    group: dict, cats: list[dict], data: dict, single_item_response: bool,
) -> int:
    """计算单个知识库组的文档总数。

    - 响应当中只有 1 个 kb 组时用 ``data["total"]``（此时聚合值即该 kb，
      保持「470」等单库口径）；
    - 否则（已按问题收敛到部分 kb）用该组自身总量：优先 ``group["doc_count"]``，
      缺失再回退到该组各分类 ``doc_count``(>0) 之和，避免误用全体 kb 的聚合
      ``total`` 导致「列一个库却报全部」的口径膨胀。
    """
    if single_item_response:
        total = data.get("total")
        if total is not None:
            return total
    total = group.get("doc_count")
    if total is not None:
        return total
    return sum(
        (c.get("doc_count") or 0) for c in cats if (c.get("doc_count") or 0) > 0
    )


def _summary_answer(kept: list[dict], data: dict) -> StructuredResult:
    """按知识库汇总：总数、非空分类数与每类计数，并附少量示例。"""
    single_item_response = len(data.get("items") or []) == 1
    parts: list[str] = []
    for group in kept:
        kb_name = group.get("kb_name", "") or "知识库"
        cats = group.get("categories") or []
        nonempty = [c for c in cats if (c.get("doc_count") or 0) > 0]
        total = _group_total(group, cats, data, single_item_response)

        if nonempty:
            m = len(nonempty)
            body = "；".join(
                f"{c.get('category_name', '')} {c.get('doc_count', 0)} 份"
                for c in nonempty
            )
            text = f"{kb_name}共 {total} 份文档，分 {m} 类：{body}"
            examples: list[str] = []
            for cat in nonempty:
                for item in (cat.get("items") or []):
                    fn = item.get("filename")
                    if fn:
                        examples.append(fn)
                        if len(examples) >= REGULATIONS_ENUM_SUMMARY_EXAMPLES:
                            break
                if len(examples) >= REGULATIONS_ENUM_SUMMARY_EXAMPLES:
                    break
            if examples:
                text += "，如" + "".join(f"《{fn}》" for fn in examples)
            text += "（可指定某分类或主题继续查看）"
        else:
            text = f"{kb_name}共 {total} 份文档。"
        parts.append(text)

    return StructuredResult("\n".join(parts), "enumerate", {"kbs": kept})


def _category_drill_answer(cat: dict) -> StructuredResult:
    """分类下钻：列举文件名（截断到 LIST_LIMIT），超限追加「等 N 份」。"""
    cat_name = cat.get("category_name", "")
    doc_count = cat.get("doc_count", 0) or 0
    items = cat.get("items") or []
    limit = REGULATIONS_ENUM_LIST_LIMIT
    filenames = [it.get("filename", "") for it in items[:limit]]
    answer = f"「{cat_name}」共 {doc_count} 份：" + "、".join(filenames)
    if doc_count > limit:
        answer += f" 等 {doc_count} 份"
    return StructuredResult(
        answer, "enumerate", {"category_id": cat.get("category_id")},
    )


def _topic_drill_answer(topic: str, data: dict) -> StructuredResult:
    """主题下钻：从搜索结果扁平化文件名（截断到 LIST_LIMIT）。"""
    limit = REGULATIONS_ENUM_LIST_LIMIT
    total = data.get("total", 0) or 0
    filenames: list[str] = []
    seen: set[str] = set()
    for cand in _flatten_candidates(data):
        if cand["doc_id"] in seen:
            continue
        seen.add(cand["doc_id"])
        filenames.append(cand["filename"])
        if len(filenames) >= limit:
            break
    total = total or len(filenames)
    answer = f"「{topic}」相关文档共 {total} 份：" + "、".join(filenames)
    if total > limit:
        answer += f" 等 {total} 份"
    return StructuredResult(answer, "enumerate", {"topic": topic})


async def handle_enumerate(
    question: str, kb_ids: list[str], kb_client,
) -> StructuredResult:
    """回答「某范围有哪些制度」类问题：默认按分类汇总，点名分类/主题则下钻。"""
    try:
        if not kb_ids:
            return StructuredResult("没有可访问的知识库。", "enumerate", {})

        # page_size 取示例条数即可：kb_app 的 documents/query 只截断返回的
        # 文档条目，categories / doc_count / total 仍为全量（本地 kb_app 已校验）。
        data = await kb_client.query_documents(
            kb_ids, page_size=REGULATIONS_ENUM_SUMMARY_EXAMPLES,
        )
        groups = data.get("items") or []
        if not groups:
            return StructuredResult("未找到可枚举的文档。", "enumerate", {})

        kept = _converge_kb(question, groups)
        # 下钻必须与汇总使用同一收敛范围：问题点名某库时不得检索其它库
        scope_kb_ids = [g.get("kb_id", "") for g in kept if g.get("kb_id")] or kb_ids
        kb_names = [g.get("kb_name", "") for g in kept]
        cat_names = [
            c.get("category_name", "")
            for g in kept
            for c in (g.get("categories") or [])
            if c.get("category_name")
        ]

        # 1) 点名分类 → 按 category_id 下钻
        matched_cat = _match_category(question, kept)
        if matched_cat is not None:
            drill_data = await kb_client.query_documents(
                scope_kb_ids,
                category_id=matched_cat.get("category_id"),
                page_size=REGULATIONS_ENUM_LIST_LIMIT,
            )
            cat = _find_category(drill_data, matched_cat) or matched_cat
            return _category_drill_answer(cat)

        # 2) 残留主题 → 按主题检索下钻
        topic = _residual_topic(question, kb_names, cat_names)
        if topic:
            drill_data = await kb_client.query_documents(
                scope_kb_ids, search=topic, page_size=REGULATIONS_ENUM_LIST_LIMIT,
            )
            # 主题检索 0 命中 → 回落分类汇总（避免「…共 0 份：」空列表）
            if (drill_data.get("total", 0) or 0) == 0 and not _flatten_candidates(drill_data):
                return _summary_answer(kept, data)
            return _topic_drill_answer(topic, drill_data)

        # 3) 默认 → 分类汇总
        return _summary_answer(kept, data)
    except KBClientError:
        return StructuredResult(
            "知识库服务暂时不可用，请稍后再试。", "enumerate", {},
        )
