import pytest
from app.regulations.services import structured_query as sq


@pytest.mark.parametrize("q", ["这个办法一共有几章", "IT制度管理办法有多少章", "这份制度的目录"])
def test_detect_structure(q):
    assert sq.detect_structured_intent(q) == "structure"


@pytest.mark.parametrize("q", ["信科有哪些制度", "列出金科的制度清单", "信息科技都有什么制度"])
def test_detect_enumerate(q):
    assert sq.detect_structured_intent(q) == "enumerate"


@pytest.mark.parametrize("q", ["入网机构需要满足哪些技术要求", "差旅报销标准是多少", "第三条讲的是什么", "列出报销流程", "公司组织结构是怎样的", "这个系统的目录"])
def test_detect_none_for_normal(q):
    assert sq.detect_structured_intent(q) is None


def test_detect_none_for_single_chapter_content_question():
    # 「第X章含哪些条」缺少可确定作答的文档上下文 → 不劫持，走 RAG
    assert sq.detect_structured_intent("第三章包含哪些条") is None


def test_detect_none_for_regulation_content_question():
    # 「有哪些规定」属于内容问句，不应被枚举意图劫持
    assert sq.detect_structured_intent("网络安全管理制度有哪些规定") is None


def test_is_ambiguous_requires_quant_and_object():
    assert sq.is_ambiguous_structured("这个制度都有啥") is True   # 制度=对象词, 都有=量化词
    assert sq.is_ambiguous_structured("要满足哪些技术要求") is False  # 无对象词


def test_extract_document_name_strips_tail():
    assert sq.extract_document_name("IT制度管理办法一共有几章") == "IT制度管理办法"
    assert sq.extract_document_name("这份制度的目录") == "这份制度"
    # 目录 出现在文档名内部时不得误切
    assert sq.extract_document_name("政府信息公开目录管理办法有多少章") == "政府信息公开目录管理办法"


def test_extract_document_name_chapter_only_input_does_not_crash():
    name = sq.extract_document_name("第三章包含哪些条")
    assert isinstance(name, str) and name == "第三章"


@pytest.mark.asyncio
async def test_confirm_llm_maps_output():
    async def fake_en(p): return "enumerate"
    async def fake_st(p): return "structure"
    async def fake_rel(p): return "retrieval"
    async def fake_err(p): raise RuntimeError("boom")
    assert await sq.confirm_structured_with_llm("q", fake_en) == "enumerate"
    assert await sq.confirm_structured_with_llm("q", fake_st) == "structure"
    assert await sq.confirm_structured_with_llm("q", fake_rel) is None
    assert await sq.confirm_structured_with_llm("q", fake_err) is None


# ---- Task 5: handlers (outline / enumerate) ----

class FakeKB:
    def __init__(self, docs=None, outline=None):
        self._docs = docs or {}
        self._outline = outline or {}
        self.calls = []
    async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
        self.calls.append(("docs", kb_ids, search, category_id))
        return self._docs
    async def query_document_outline(self, doc_id):
        self.calls.append(("outline", doc_id))
        return self._outline.get(doc_id, {"structured": False})


def _docs_one_doc():
    return {"total": 1, "items": [{
        "kb_id": "kb1", "kb_name": "信科知识库",
        "categories": [{"category_id": "c1", "category_name": "网络安全",
                        "doc_count": 1, "items": [{"doc_id": "d1",
                        "filename": "13.关于印发《IT制度管理办法》的通知.pdf"}]}]}]}


@pytest.mark.asyncio
async def test_handle_structure_fuzzy_matches_prefixed_name():
    kb = FakeKB(docs=_docs_one_doc(),
                outline={"d1": {"structured": True, "chapter_count": 8,
                                "chapters": [{"title": "第一章 总则"}, {"title": "第八章 附则"}]}})
    res = await sq.handle_structure("IT制度管理办法一共有几章", ["kb1"], kb)
    assert res.kind == "structure"
    assert "共 8 章" in res.answer
    assert "第一章 总则" in res.answer
    assert ("outline", "d1") in kb.calls


@pytest.mark.asyncio
async def test_handle_structure_reports_section_count():
    kb = FakeKB(docs=_docs_one_doc(),
                outline={"d1": {"structured": True, "chapter_count": 8,
                                "section_count": 12,
                                "chapters": [{"title": "第一章 总则"}]}})
    res = await sq.handle_structure("IT制度管理办法有几节", ["kb1"], kb)
    assert res.kind == "structure"
    assert "12 节" in res.answer
    assert "共 8 章" in res.answer


@pytest.mark.asyncio
async def test_handle_structure_general_doc_degrades():
    kb = FakeKB(docs=_docs_one_doc(), outline={"d1": {"structured": False}})
    res = await sq.handle_structure("IT制度管理办法有几章", ["kb1"], kb)
    assert "未做章节结构解析" in res.answer


@pytest.mark.asyncio
async def test_handle_structure_not_found():
    kb = FakeKB(docs={"total": 0, "items": []})
    res = await sq.handle_structure("不存在的办法有几章", ["kb1"], kb)
    assert "未找到" in res.answer


def _docs_470():
    cats = [{"category_id": f"c{i}", "category_name": f"分类{i}",
             "doc_count": 26, "items": []} for i in range(18)]
    return {"total": 470, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": cats}]}


@pytest.mark.asyncio
async def test_handle_enumerate_summarizes_categories_not_dump():
    kb = FakeKB(docs=_docs_470())
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1"], kb)
    assert res.kind == "enumerate"
    assert "470" in res.answer and "18 类" in res.answer
    assert res.answer.count("份") >= 18  # 每类计数


@pytest.mark.asyncio
async def test_handle_enumerate_drill_caps_at_limit():
    drill = {"total": 25, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
        "category_id": "c1", "category_name": "网络安全", "doc_count": 25,
        "items": [{"doc_id": f"d{i}", "filename": f"制度{i}.pdf"} for i in range(20)]}]}]}
    kb = FakeKB(docs=drill)
    res = await sq.handle_enumerate("信科网络安全类有哪些制度", ["kb1"], kb)
    assert "等 25 份" in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_empty_kb_ids_degrades():
    kb = FakeKB()
    res = await sq.handle_enumerate("信科有哪些制度", [], kb)
    assert res.kind == "enumerate"
    assert "没有" in res.answer or "未" in res.answer


@pytest.mark.asyncio
async def test_handle_structure_multiple_candidates():
    docs = {"total": 2, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
        "category_id": "c1", "category_name": "x", "doc_count": 2,
        "items": [{"doc_id": "d1", "filename": "管理办法A.pdf"},
                  {"doc_id": "d2", "filename": "管理办法B.pdf"}]}]}]}
    res = await sq.handle_structure("管理办法有几章", ["kb1"], FakeKB(docs=docs))
    assert res.kind == "structure"
    assert ("候选" in res.answer) or ("请补充" in res.answer)


@pytest.mark.asyncio
async def test_handle_enumerate_kb_error_degrades():
    from app.regulations.services.kb_client import KBClientError
    class ErrKB:
        async def query_documents(self, *a, **k):
            raise KBClientError("boom")
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1"], ErrKB())
    assert res.kind == "enumerate"
    assert ("暂时" in res.answer) or ("稍后" in res.answer)


@pytest.mark.asyncio
async def test_handle_enumerate_filters_empty_uncategorized():
    docs = {"total": 3, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "网络安全", "doc_count": 3, "items": []},
        {"category_id": "uncategorized", "category_name": "未分类", "doc_count": 0, "items": []},
    ]}]}
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1"], FakeKB(docs=docs))
    assert "未分类" not in res.answer
    assert "1 类" in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_topic_drill_by_residual_topic():
    docs = {"total": 1, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "网络安全", "doc_count": 1,
         "items": [{"doc_id": "d1", "filename": "数据安全管理办法.pdf"}]},
    ]}]}
    kb = FakeKB(docs=docs)
    res = await sq.handle_enumerate("信科数据安全有哪些制度", ["kb1"], kb)
    assert res.kind == "enumerate"
    # 残留主题「数据安全」既非知识库名也非分类名 → 走主题下钻
    assert "数据安全" in res.answer
    assert any(call[2] == "数据安全" for call in kb.calls)


@pytest.mark.asyncio
async def test_handle_enumerate_summary_includes_examples():
    docs = {"total": 2, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "网络安全", "doc_count": 2,
         "items": [{"doc_id": "d1", "filename": "甲办法.pdf"},
                   {"doc_id": "d2", "filename": "乙办法.pdf"}]},
    ]}]}
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1"], FakeKB(docs=docs))
    assert "如" in res.answer and "《甲办法.pdf》" in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_converged_kb_total_not_aggregate():
    # 响应含两个 kb（信科 10 + 金科 5，聚合 total 15）；问题只点名信科
    docs = {"total": 15, "items": [
        {"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
            {"category_id": "c1", "category_name": "网络安全",
             "doc_count": 10, "items": []}]},
        {"kb_id": "kb2", "kb_name": "金科知识库", "categories": [
            {"category_id": "c2", "category_name": "网络运维",
             "doc_count": 5, "items": []}]},
    ]}
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1", "kb2"], FakeKB(docs=docs))
    assert res.kind == "enumerate"
    assert "共 10 份" in res.answer
    assert "15" not in res.answer      # 不得误用全体 kb 的聚合 total
    assert "金科" not in res.answer     # 只列被点名的信科


@pytest.mark.asyncio
async def test_handle_enumerate_short_category_name_no_false_drill():
    # 短分类名「安全」出现在问题里也不应据此下钻（len<3 不认），应回落汇总
    docs = {"total": 4, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "安全", "doc_count": 4, "items": []}]}]}
    res = await sq.handle_enumerate("信科安全有哪些制度", ["kb1"], FakeKB(docs=docs))
    assert res.kind == "enumerate"
    assert "分 1 类" in res.answer
    assert "「安全」" not in res.answer


# ---- 书名号展示：文件名已自带《》时不得重复包裹 ----

def test_quote_doc_name_avoids_double_brackets():
    # 已自带《》的文件名原样返回
    assert sq._quote_doc_name(
        "《中国人民银行执法检查程序规定》（中国人民银行令〔2022〕第2号）.docx"
    ) == "《中国人民银行执法检查程序规定》（中国人民银行令〔2022〕第2号）.docx"
    assert sq._quote_doc_name(
        "（银办发〔2013〕151号）《中国人民银行金融城域网入网管理办法》.pdf"
    ) == "（银办发〔2013〕151号）《中国人民银行金融城域网入网管理办法》.pdf"
    # 普通文件名补书名号；空名不包裹
    assert sq._quote_doc_name("甲办法.pdf") == "《甲办法.pdf》"
    assert sq._quote_doc_name("") == ""


_DOCS_WITH_BOOKMARKS = {"total": 1, "items": [{"kb_id": "kb1", "kb_name": "默认知识库",
    "categories": [{"category_id": "c1", "category_name": "未分类", "doc_count": 1,
        "items": [{"doc_id": "d1",
                   "filename": "《中国人民银行执法检查程序规定》（令〔2022〕第2号）.docx"}]}]}]}


@pytest.mark.asyncio
async def test_handle_enumerate_examples_no_double_brackets():
    # 真实库文件名常自带《》，分类汇总示例不得出现《《…》》
    res = await sq.handle_enumerate(
        "这个知识库都有哪些制度", ["kb1"],
        FakeKB(docs=_DOCS_WITH_BOOKMARKS),
    )
    assert "《《" not in res.answer and "》》" not in res.answer


@pytest.mark.asyncio
async def test_handle_structure_unique_answer_no_double_brackets():
    kb = FakeKB(docs=_DOCS_WITH_BOOKMARKS,
                outline={"d1": {"structured": True, "chapter_count": 7,
                                "chapters": [], "section_count": 3,
                                "article_count": 61, "attachment_count": 0}})
    res = await sq.handle_structure(
        "《中国人民银行执法检查程序规定》一共有几章", ["kb1"], kb,
    )
    assert res.status == "ok"
    assert "《《" not in res.answer and "》》" not in res.answer
    assert "共 7 章" in res.answer


@pytest.mark.asyncio
async def test_handle_structure_ambiguous_candidates_no_double_brackets():
    docs = {"total": 2, "items": [{"kb_id": "kb1", "kb_name": "默认知识库", "categories": [{
        "category_id": "c1", "category_name": "x", "doc_count": 2,
        "items": [{"doc_id": "d1", "filename": "《管理办法A》.pdf"},
                  {"doc_id": "d2", "filename": "《管理办法B》.pdf"}]}]}]}
    res = await sq.handle_structure("管理办法有几章", ["kb1"], FakeKB(docs=docs))
    assert res.status == "ambiguous"
    assert "《《" not in res.answer and "》》" not in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_prefers_longest_category_match():
    docs = {"total": 3, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "网络安全", "doc_count": 1, "items": []},
        {"category_id": "c2", "category_name": "网络安全审计", "doc_count": 2, "items": []},
    ]}]}
    res = await sq.handle_enumerate(
        "信科网络安全审计有哪些制度", ["kb1"], FakeKB(docs=docs))
    assert res.kind == "enumerate"
    assert "「网络安全审计」" in res.answer
    assert "「网络安全」" not in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_deictic_question_summarizes():
    # 「这个知识库/这个库」这类指代问法不应被当成主题下钻 → 应给分类汇总
    docs = {"total": 6, "items": [{"kb_id": "kb1", "kb_name": "默认知识库", "categories": [
        {"category_id": "c1", "category_name": "未分类", "doc_count": 6, "items": []}]}]}
    for q in ("这个知识库有哪些制度", "这个库都有什么制度"):
        res = await sq.handle_enumerate(q, ["kb1"], FakeKB(docs=docs))
        assert res.kind == "enumerate"
        assert "共" in res.answer and "类" in res.answer
        assert "0 份" not in res.answer and "「" not in res.answer


@pytest.mark.asyncio
async def test_handle_enumerate_topic_drill_zero_falls_back_to_summary():
    class _SearchAwareKB:
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            if search:
                return {"total": 0, "items": []}
            return {"total": 6, "items": [{"kb_id": "kb1", "kb_name": "默认知识库",
                    "categories": [{"category_id": "c1", "category_name": "未分类",
                                    "doc_count": 6, "items": []}]}]}
    res = await sq.handle_enumerate("网络安全的制度有哪些", ["kb1"], _SearchAwareKB())
    assert res.kind == "enumerate"
    assert "0 份" not in res.answer and "共" in res.answer and "类" in res.answer


# ---- 下钻作用域：点名某库时不得检索其它库 ----

_MULTI_KB_DOCS = {"total": 15, "items": [
    {"kb_id": "kb1", "kb_name": "信科知识库", "categories": [
        {"category_id": "c1", "category_name": "网络安全",
         "doc_count": 10, "items": []}]},
    {"kb_id": "kb2", "kb_name": "金科知识库", "categories": [
        {"category_id": "c2", "category_name": "网络运维",
         "doc_count": 5, "items": []}]},
]}


@pytest.mark.asyncio
async def test_handle_enumerate_topic_drill_scoped_to_named_kb():
    # 问题只点名信科；下钻检索不得带上未点名的金科 kb
    kb = FakeKB(docs=_MULTI_KB_DOCS)
    await sq.handle_enumerate("信科数据安全有哪些制度", ["kb1", "kb2"], kb)
    drill = [c for c in kb.calls if c[2] == "数据安全"]
    assert drill and drill[-1][1] == ["kb1"]


@pytest.mark.asyncio
async def test_handle_enumerate_category_drill_scoped_to_named_kb():
    kb = FakeKB(docs=_MULTI_KB_DOCS)
    await sq.handle_enumerate("信科网络安全有哪些制度", ["kb1", "kb2"], kb)
    assert kb.calls[-1][1] == ["kb1"]
    assert kb.calls[-1][3] == "c1"


# ---- 问句尾剥离 / 具体文档名判定 ----

@pytest.mark.parametrize("q", ["数据安全有哪些制度？", "数据安全有哪些制度?"])
@pytest.mark.asyncio
async def test_handle_enumerate_topic_drill_strips_trailing_punctuation(q):
    # 问句尾的问号不得进入主题检索词，否则会 0 命中并错误回落全库汇总
    docs = {"total": 3, "items": [{"kb_id": "kb1", "kb_name": "默认知识库", "categories": [
        {"category_id": "c1", "category_name": "未分类", "doc_count": 3, "items": [
            {"doc_id": f"d{i}", "filename": f"数据安全制度{i}.pdf"} for i in range(3)]}]}]}
    kb = FakeKB(docs=docs)
    res = await sq.handle_enumerate(q, ["kb1"], kb)
    drill = [c for c in kb.calls if c[2]]
    assert drill and drill[-1][2] == "数据安全"
    assert "相关文档" in res.answer

def test_extract_document_name_strips_youji_tail():
    assert sq.extract_document_name("IT制度管理办法有几章") == "IT制度管理办法"
    assert sq.extract_document_name("IT制度管理办法有几节") == "IT制度管理办法"


@pytest.mark.asyncio
async def test_enumerate_summary_examples_follow_largest_category():
    base = {"total": 180, "items": [{"kb_id": "kb1", "kb_name": "金科知识库", "categories": [
        {"category_id": "c1", "category_name": "人力资源", "doc_count": 19, "items": [
            {"doc_id": "d1", "filename": "员工行为规范.pdf"}]},
        {"category_id": "c5", "category_name": "开发指南", "doc_count": 118, "items": []},
    ]}]}

    class KB:
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            if category_id == "c5":
                return {"total": 118, "items": [{"kb_id": "kb1", "kb_name": "金科知识库", "categories": [{
                    "category_id": "c5", "category_name": "开发指南", "doc_count": 118,
                    "items": [{"doc_id": "g1", "filename": "开发指南A.pdf"}]}]}]}
            return base

    res = await sq.handle_enumerate("金科有哪些文档？", ["kb1"], KB())
    assert "开发指南最多" in res.answer
    assert "开发指南A.pdf" in res.answer
    assert "员工行为规范.pdf" not in res.answer


@pytest.mark.asyncio
async def test_enumerate_summary_labels_fallback_examples():
    base = {"total": 19, "items": [{"kb_id": "kb1", "kb_name": "金科知识库", "categories": [
        {"category_id": "c1", "category_name": "人力资源", "doc_count": 19, "items": [
            {"doc_id": "d1", "filename": "员工行为规范.pdf"}]},
        {"category_id": "c5", "category_name": "开发指南", "doc_count": 118, "items": []},
    ]}]}

    class KB:
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            return {"total": 0, "items": []} if category_id else base

    res = await sq.handle_enumerate("金科有哪些文档？", ["kb1"], KB())
    assert "示例（人力资源）" in res.answer
    assert "员工行为规范.pdf" in res.answer
    assert "开发指南最多，如" not in res.answer


def test_has_concrete_document_name_rejects_deictic():
    assert sq.has_concrete_document_name("IT制度管理办法有几章") is True
    assert sq.has_concrete_document_name("它有几章") is False
    assert sq.has_concrete_document_name("这个办法一共有几章") is False
    assert sq.has_concrete_document_name("这份制度的目录") is False


# ---- LLM 复核解析健壮性 ----

@pytest.mark.asyncio
async def test_confirm_llm_rejects_negated_and_ambiguous_answer():
    async def not_enum(p): return "This is not enumerate; it is a retrieval question."
    async def not_struct(p): return "Do not classify as structure. It is retrieval."
    async def prefixed(p): return "Answer: enumerate the documents."
    assert await sq.confirm_structured_with_llm("q", not_enum) is None
    assert await sq.confirm_structured_with_llm("q", not_struct) is None
    assert await sq.confirm_structured_with_llm("q", prefixed) == "enumerate"


# ---- Task 3: status 字段 ----

@pytest.mark.asyncio
async def test_handle_structure_status_not_found():
    kb = FakeKB(docs={"total": 0, "items": []})
    res = await sq.handle_structure("不存在的办法有几章", ["kb1"], kb)
    assert res.status == "not_found"


@pytest.mark.asyncio
async def test_handle_structure_status_ambiguous():
    docs = {"total": 2, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
        "category_id": "c1", "category_name": "x", "doc_count": 2,
        "items": [{"doc_id": "d1", "filename": "管理办法A.pdf"},
                  {"doc_id": "d2", "filename": "管理办法B.pdf"}]}]}]}
    res = await sq.handle_structure("管理办法有几章", ["kb1"], FakeKB(docs=docs))
    assert res.status == "ambiguous"


@pytest.mark.asyncio
async def test_handle_structure_status_no_outline():
    kb = FakeKB(docs=_docs_one_doc(), outline={"d1": {"structured": False}})
    res = await sq.handle_structure("IT制度管理办法有几章", ["kb1"], kb)
    assert res.status == "no_outline"


@pytest.mark.asyncio
async def test_handle_enumerate_status_not_found():
    res = await sq.handle_enumerate("信科有哪些制度", ["kb1"], FakeKB(docs={"total": 0, "items": []}))
    assert res.status == "not_found"


# ---- Task 4: 去噪 / 多路召回 / 包含优先匹配 ----

def test_denoise_title_strips_wrapper():
    raw = "中央国债登记结算有限责任公司关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf"
    out = sq.denoise_title(raw)
    assert "IT制度管理实施办法" in out
    assert "关于印发" not in out and "的通知" not in out and "113号" not in out


def test_match_candidates_prefers_containment_over_shared_prefix():
    name = "中央国债登记结算有限责任公司IT制度管理实施办法"
    cands = [
        {"doc_id": "target", "filename": "中央国债登记结算有限责任公司关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf"},
        {"doc_id": "a", "filename": "中央国债登记结算有限责任公司IT综合整治工作规则.pdf"},
        {"doc_id": "b", "filename": "中央国债登记结算有限责任公司IT供应商安全管理规程（试行）.pdf"},
        {"doc_id": "c", "filename": "中央国债登记结算有限责任公司IT固定资产管理规程.pdf"},
    ]
    best, _ = sq.match_candidates(name, cands)
    assert best["doc_id"] == "target"


@pytest.mark.asyncio
async def test_structure_uses_suffix_search_variant():
    class SearchKB(FakeKB):
        def __init__(self, target):
            super().__init__(docs={"total": 0, "items": []},
                             outline={"d1": {"structured": True, "chapter_count": 8,
                                             "chapters": [{"title": "第一章 总则"}]}})
            self.target = target
            self.searches = []
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            self.searches.append(search)
            if search == "IT制度管理实施办法":
                return {"total": 1, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
                    "category_id": "c1", "category_name": "未分类", "doc_count": 1,
                    "items": [self.target]}]}]}
            return {"total": 0, "items": []}
    target = {"doc_id": "d1", "filename": "中央国债登记结算有限责任公司关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf"}
    kb = SearchKB(target)
    res = await sq.handle_structure("中央国债登记结算有限责任公司IT制度管理实施办法一共有几章", ["kb1"], kb)
    assert "共 8 章" in res.answer
    assert "IT制度管理实施办法" in kb.searches


@pytest.mark.asyncio
async def test_structure_weak_search_results_trigger_full_scan():
    # search 返回非空的无关文档，仍必须拉全量后命中目标
    target = {"doc_id": "d1", "filename": "中央国债登记结算有限责任公司关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf"}
    unrelated = {"doc_id": "d9", "filename": "中央国债登记结算有限责任公司IT综合整治工作规则.pdf"}

    class WeakKB:
        def __init__(self):
            self.calls = []
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            self.calls.append((page, page_size, search))
            items = [unrelated] if search else [target]
            return {"total": 1, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
                "category_id": "c1", "category_name": "未分类", "doc_count": 1,
                "items": items}]}]}
        async def query_document_outline(self, doc_id):
            return {"structured": True, "chapter_count": 8,
                    "chapters": [{"title": "第一章 总则"}]}

    kb = WeakKB()
    res = await sq.handle_structure(
        "中央国债登记结算有限责任公司IT制度管理实施办法一共有几章", ["kb1"], kb)
    assert "共 8 章" in res.answer
    assert any(c[2] == "" for c in kb.calls)  # 触发全量分页（search 为空）


# ---- Task 5: LLM 文档选择兜底 ----

@pytest.mark.asyncio
async def test_llm_select_returns_valid_doc_id():
    async def llm(prompt):
        return '{"doc_id":"d1"}'
    cands = [{"doc_id": "d1", "filename": "a.pdf"},
             {"doc_id": "d2", "filename": "b.pdf"}]
    assert await sq.select_document_with_llm("q", cands, llm) == "d1"


@pytest.mark.asyncio
async def test_llm_select_invalid_or_exception_returns_none():
    async def bad(prompt):
        return '{"doc_id":"missing"}'
    async def boom(prompt):
        raise RuntimeError("x")
    cands = [{"doc_id": "d1", "filename": "a.pdf"}]
    assert await sq.select_document_with_llm("q", cands, bad) is None
    assert await sq.select_document_with_llm("q", cands, boom) is None


@pytest.mark.asyncio
async def test_unique_deterministic_match_does_not_call_llm():
    called = False
    async def llm(prompt):
        nonlocal called
        called = True
        return '{"doc_id":"d1"}'

    kb = FakeKB(docs=_docs_one_doc(),
                outline={"d1": {"structured": True, "chapter_count": 8, "chapters": []}})
    res = await sq.handle_structure(
        "IT制度管理办法有几章", ["kb1"], kb, llm_call_fn=llm)
    assert "共 8 章" in res.answer
    assert called is False


@pytest.mark.asyncio
async def test_ambiguous_candidates_use_llm_selection():
    docs = {"total": 2, "items": [{"kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
        "category_id": "c1", "category_name": "x", "doc_count": 2,
        "items": [{"doc_id": "d1", "filename": "管理办法A.pdf"},
                  {"doc_id": "d2", "filename": "管理办法B.pdf"}]}]}]}
    seen = []

    async def llm(prompt):
        seen.append(prompt)
        return '{"doc_id":"d2"}'

    kb = FakeKB(docs=docs,
                outline={"d2": {"structured": True, "chapter_count": 5, "chapters": []}})
    res = await sq.handle_structure("管理制度有几章", ["kb1"], kb, llm_call_fn=llm)
    assert seen  # LLM 被调用
    assert "共 5 章" in res.answer
    assert ("outline", "d2") in kb.calls


# ---- 全量扫描不得用歧义覆盖搜索阶段的唯一命中 ----

@pytest.mark.asyncio
async def test_full_scan_ambiguity_keeps_search_unique_best():
    """搜索阶段已唯一命中（非包含命中），全量扫描新增竞争文档时不得回退成候选。"""
    outline_calls = []

    class KB:
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            if search:
                items = [{"doc_id": "d1", "filename": "数据安全专项管理办法.pdf"}]
            else:
                # 全量扫描：新增一篇同分竞争文档，确定性匹配变歧义
                items = [
                    {"doc_id": "d1", "filename": "数据安全专项管理办法.pdf"},
                    {"doc_id": "d2", "filename": "数据安全应急管理办法.pdf"},
                ]
            return {"total": len(items), "items": [{
                "kb_id": "kb1", "kb_name": "信科知识库", "categories": [{
                    "category_id": "c1", "category_name": "x",
                    "doc_count": len(items), "items": items}]}]}

        async def query_document_outline(self, doc_id):
            outline_calls.append(doc_id)
            return {"structured": True, "chapter_count": 3, "chapters": []}

    res = await sq.handle_structure("数据安全管理办法有多少章", ["kb1"], KB())
    assert res.status == "ok"
    assert "共 3 章" in res.answer
    assert outline_calls == ["d1"]  # 保留搜索阶段唯一命中，不被全量歧义覆盖


# ---- 补充示例取数失败不降级整条汇总 ----

@pytest.mark.asyncio
async def test_summary_example_fetch_error_falls_back_to_labeled_examples():
    from app.regulations.services.kb_client import KBClientError

    base = {"total": 137, "items": [{"kb_id": "kb1", "kb_name": "金科知识库", "categories": [
        {"category_id": "c1", "category_name": "人力资源", "doc_count": 19, "items": [
            {"doc_id": "d1", "filename": "员工行为规范.pdf"}]},
        {"category_id": "c5", "category_name": "开发指南", "doc_count": 118, "items": []},
    ]}]}

    class KB:
        async def query_documents(self, kb_ids, page=1, page_size=20, search="", category_id=None):
            if category_id:
                raise KBClientError("drill down failed")
            return base

    res = await sq.handle_enumerate("金科有哪些文档？", ["kb1"], KB())
    assert res.status == "ok"
    assert "示例（人力资源）" in res.answer
    assert "员工行为规范.pdf" in res.answer
    assert "开发指南最多，如" not in res.answer
