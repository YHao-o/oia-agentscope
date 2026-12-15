import pytest
import app.regulations.graph.qa_graph as qa_graph


@pytest.mark.asyncio
async def test_intent_router_node_writes_routes(monkeypatch):
    async def fake_route(question, llm_fn, **kw):
        from app.regulations.services.structured_router import RouteDecision
        return RouteDecision(["structure", "retrieval"], "X办法", None, 0.9, False)
    monkeypatch.setattr(qa_graph, "route_question", fake_route)
    out = await qa_graph.intent_router_node({"query": "X办法有几章"}, {"configurable": {}})
    assert out["routes"] == ["structure", "retrieval"]


def test_route_after_router():
    assert qa_graph.route_after_router({"routes": ["structure"]}) == "structured_prepare"
    assert qa_graph.route_after_router({"routes": ["retrieval"]}) == "rewrite"


def test_route_after_structured_prepare():
    assert qa_graph.route_after_structured_prepare({"routes": ["structure", "retrieval"]}) == "rewrite"
    assert qa_graph.route_after_structured_prepare({"routes": ["structure"]}) == "generate"


@pytest.mark.asyncio
async def test_structured_prepare_sets_answer_for_pure_structure(monkeypatch):
    from app.regulations.services.structured_query import StructuredResult
    async def fake_handle(q, kb_ids, kb, **kw):
        return StructuredResult("《X》共 8 章", "structure", {}, "ok")
    monkeypatch.setattr(qa_graph, "handle_structure", fake_handle)
    out = await qa_graph.structured_prepare_node(
        {"query": "X有几章", "routes": ["structure"], "kb_ids": ["kb1"]},
        {"configurable": {"kb_client": object()}})
    assert out["structured_answer"] == "《X》共 8 章"
    assert out["structured_intent"] == "structure"


@pytest.mark.asyncio
async def test_structured_prepare_pure_failure_keeps_intent(monkeypatch):
    from app.regulations.services.structured_query import StructuredResult
    async def fake_handle(q, kb_ids, kb, **kw):
        return StructuredResult("未找到该文档", "structure", {}, "not_found")
    monkeypatch.setattr(qa_graph, "handle_structure", fake_handle)
    out = await qa_graph.structured_prepare_node(
        {"query": "X有几章", "routes": ["structure"], "kb_ids": ["kb1"]},
        {"configurable": {"kb_client": object()}})
    assert out["structured_answer"] == "未找到该文档"
    assert out["structured_intent"] == "structure"


@pytest.mark.asyncio
async def test_structured_prepare_mixed_drops_failed(monkeypatch):
    from app.regulations.services.structured_query import StructuredResult
    async def fake_handle(q, kb_ids, kb, **kw):
        return StructuredResult("找到多个候选文档", "structure", {}, "ambiguous")
    monkeypatch.setattr(qa_graph, "handle_structure", fake_handle)
    out = await qa_graph.structured_prepare_node(
        {"query": "X有几章，主要内容是什么",
         "routes": ["structure", "retrieval"], "kb_ids": ["kb1"]},
        {"configurable": {"kb_client": object()}})
    assert out["structured_answer"] == ""
    assert not out.get("structured_intent")


def test_graph_has_router_entry():
    g = qa_graph.build_qa_graph()
    assert g is not None


@pytest.mark.asyncio
async def test_intent_router_disabled_uses_keyword(monkeypatch):
    monkeypatch.setattr(qa_graph, "STRUCTURED_INTENT_ROUTER_ENABLED", False)
    # 关键词命中不应读取模型配置
    monkeypatch.setattr(
        qa_graph, "_require_model_cfg",
        lambda: (_ for _ in ()).throw(AssertionError("model cfg must not be read")),
    )
    out = await qa_graph.intent_router_node(
        {"query": "IT制度管理办法有几章"}, {"configurable": {}})
    assert out["routes"] == ["structure"]
    assert out["router_fallback"] is True


@pytest.mark.asyncio
async def test_intent_router_disabled_ambiguous_uses_llm_review(monkeypatch):
    """回滚开关 + 疑似结构化问题 → 走 LLM 复核并采用确认的意图。"""
    monkeypatch.setattr(qa_graph, "STRUCTURED_INTENT_ROUTER_ENABLED", False)
    monkeypatch.setattr(qa_graph, "STRUCTURED_INTENT_LLM_FALLBACK", True)
    seen = {}

    async def fake_confirm(question, llm_call_fn):
        seen["question"] = question
        return "structure"

    monkeypatch.setattr(qa_graph, "confirm_structured_with_llm", fake_confirm)
    out = await qa_graph.intent_router_node(
        {"query": "这个制度都有啥"}, {"configurable": {}})
    assert seen["question"] == "这个制度都有啥"
    assert out["routes"] == ["structure"]
    assert out["router_fallback"] is True


@pytest.mark.asyncio
async def test_intent_router_disabled_ambiguous_review_disabled(monkeypatch):
    """LLM 复核开关关闭时，疑似结构化问题不调用复核，回落 retrieval。"""
    monkeypatch.setattr(qa_graph, "STRUCTURED_INTENT_ROUTER_ENABLED", False)
    monkeypatch.setattr(qa_graph, "STRUCTURED_INTENT_LLM_FALLBACK", False)
    called = False

    async def fake_confirm(question, llm_call_fn):
        nonlocal called
        called = True
        return "structure"

    monkeypatch.setattr(qa_graph, "confirm_structured_with_llm", fake_confirm)
    out = await qa_graph.intent_router_node(
        {"query": "这个制度都有啥"}, {"configurable": {}})
    assert called is False
    assert out["routes"] == ["retrieval"]


@pytest.mark.asyncio
async def test_understand_ignores_clarification_for_mixed_routes(monkeypatch):
    async def fake_understand(**kwargs):
        return {"standalone_query": "q", "retrieval_queries": ["q"], "type": "simple",
                "entities": {}, "clarification": {"required": True, "questions": ["?"]}}
    monkeypatch.setattr(qa_graph, "understand_query", fake_understand)
    monkeypatch.setattr(qa_graph, "REGULATIONS_QUERY_UNDERSTANDING_ENABLED", True)
    monkeypatch.setattr(qa_graph, "_require_model_cfg", lambda: {"model_name": "x"})
    monkeypatch.setattr(qa_graph, "get_rewrite_llm", lambda cfg: object())
    out = await qa_graph.understand_node(
        {"query": "q", "routes": ["structure", "retrieval"],
         "enable_query_understanding": True, "history": []},
        {"configurable": {}})
    assert out["clarification"] is None
    assert out["retrieval_queries"] == ["q"]


@pytest.mark.asyncio
async def test_understand_no_longer_detects_structure_by_keyword(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_QUERY_UNDERSTANDING_ENABLED", False)
    out = await qa_graph.understand_node(
        {"query": "IT制度管理办法一共有几章", "routes": ["retrieval"],
         "enable_query_understanding": False, "history": []}, {})
    assert "structured_intent" not in out


def test_generation_structured_prompt_requirements():
    from app.regulations.graph.prompts import (
        GENERATION_STRUCTURED_SYSTEM_PROMPT,
        GENERATION_STRUCTURED_USER_TEMPLATE,
    )
    assert "{query}" in GENERATION_STRUCTURED_USER_TEMPLATE
    assert "{structured_answer}" in GENERATION_STRUCTURED_USER_TEMPLATE
    assert "问题" in GENERATION_STRUCTURED_USER_TEMPLATE
    assert "结构化结果" in GENERATION_STRUCTURED_USER_TEMPLATE
    assert "数字" in GENERATION_STRUCTURED_SYSTEM_PROMPT
    assert "引用" in GENERATION_STRUCTURED_SYSTEM_PROMPT
    assert "分类" in GENERATION_STRUCTURED_SYSTEM_PROMPT


def test_build_generation_context_includes_structured_block():
    state = {"query": "q", "structured_answer": "《X》共 8 章",
             "structured_result": {"structure": {"status": "ok"}},
             "retrieved_docs": [{"document_name": "a", "content": "c", "page_start": 1, "page_end": 2}]}
    ctx = qa_graph.build_generation_context(state)
    assert "《X》共 8 章" in ctx and "c" in ctx
    # 结构化块须标记为权威事实，供混合路径模型识别
    assert "权威事实" in ctx


def test_generation_system_prompt_has_structured_authority_rules():
    from app.regulations.graph.prompts import GENERATION_SYSTEM_PROMPT
    assert "权威事实" in GENERATION_SYSTEM_PROMPT
    assert "改动" in GENERATION_SYSTEM_PROMPT
    assert "示例" in GENERATION_SYSTEM_PROMPT and "分类" in GENERATION_SYSTEM_PROMPT
    # 仍要求只对检索片段标注 {n} 引用
    assert "{n}" in GENERATION_SYSTEM_PROMPT


def test_generation_prompt_renders_single_brace_citation():
    from langchain_core.prompts import ChatPromptTemplate
    from app.regulations.graph.prompts import (
        GENERATION_SYSTEM_PROMPT,
        GENERATION_USER_TEMPLATE,
    )
    # 源码必须写转义后的 {{n}}，否则模板会把 n 当成输入变量
    assert "{{n}}" in GENERATION_SYSTEM_PROMPT
    prompt = ChatPromptTemplate.from_messages([
        ("system", GENERATION_SYSTEM_PROMPT),
        ("user", GENERATION_USER_TEMPLATE),
    ])
    assert set(prompt.input_variables) == {"context", "query"}
    rendered = prompt.invoke({"context": "c", "query": "q"}).to_messages()
    system_text = rendered[0].content
    # 发给模型的是单花括号 {n}，模型按此输出，前端按 {n} 渲染角标
    assert "{n}" in system_text
    assert "{{n}}" not in system_text


def test_generation_prompt_requires_complete_sectioned_answer():
    from app.regulations.graph.prompts import GENERATION_SYSTEM_PROMPT
    for keyword in (
        "依据判断",
        "完整性优先",
        "章节与结构",
        "步骤与细节",
        "冲突处理",
        "Markdown 表格",
        "结尾总结",
        "根据现有资料无法回答",
    ):
        assert keyword in GENERATION_SYSTEM_PROMPT
    # 旧的收缩性规则必须移除
    assert "回答简洁" not in GENERATION_SYSTEM_PROMPT
    assert "只引用最相关的那一个" not in GENERATION_SYSTEM_PROMPT


def test_structured_ok_false_on_failure_status():
    assert not qa_graph.structured_ok({"structured_answer": "未找到",
                                       "structured_result": {"structure": {"status": "not_found"}}})


@pytest.mark.asyncio
async def test_generate_polishes_pure_structured(monkeypatch):
    seen = {}
    class FakePrompt:
        def __or__(self, llm):
            class Chain:
                async def astream(self, inputs):
                    seen.update(inputs)
                    from types import SimpleNamespace
                    yield SimpleNamespace(content="润色答案", additional_kwargs={})
            return Chain()
    monkeypatch.setattr(qa_graph.ChatPromptTemplate, "from_messages", lambda *a, **k: FakePrompt())
    out = await qa_graph.generate_node(
        {"query": "X有几章", "retrieved_docs": [], "structured_answer": "《X》共 8 章",
         "structured_result": {"structure": {"status": "ok"}}},
        {"configurable": {"llm": object()}})
    assert out["answer"] == "润色答案"
    assert "《X》共 8 章" in seen["structured_answer"]


@pytest.mark.asyncio
async def test_generate_falls_back_to_template_on_error(monkeypatch):
    class FakePrompt:
        def __or__(self, llm):
            class Chain:
                async def astream(self, inputs):
                    raise RuntimeError("llm down")
                    yield
            return Chain()
    monkeypatch.setattr(qa_graph.ChatPromptTemplate, "from_messages", lambda *a, **k: FakePrompt())
    out = await qa_graph.generate_node(
        {"query": "X有几章", "retrieved_docs": [], "structured_answer": "《X》共 8 章",
         "structured_result": {"structure": {"status": "ok"}}},
        {"configurable": {"llm": object()}})
    assert out["answer"] == "《X》共 8 章"


@pytest.mark.asyncio
async def test_generate_mixed_ignores_failed_structured(monkeypatch):
    seen = {}
    class FakePrompt:
        def __or__(self, llm):
            class Chain:
                async def astream(self, inputs):
                    seen.update(inputs)
                    from types import SimpleNamespace
                    yield SimpleNamespace(content="仅内容答案", additional_kwargs={})
            return Chain()
    monkeypatch.setattr(qa_graph.ChatPromptTemplate, "from_messages", lambda *a, **k: FakePrompt())
    out = await qa_graph.generate_node(
        {"query": "q",
         "retrieved_docs": [{"document_name": "a", "content": "c", "page_start": 1, "page_end": 2}],
         "structured_answer": "找到多个候选文档：A、B",
         "structured_intent": "structure",
         "structured_result": {"structure": {"status": "ambiguous"}}},
        {"configurable": {"llm": object()}})
    assert out["answer"] == "仅内容答案"
    assert "找到多个候选" not in seen["context"]


@pytest.mark.asyncio
async def test_generate_returns_template_for_failed_pure_structure():
    out = await qa_graph.generate_node(
        {"query": "X有几章", "retrieved_docs": [],
         "structured_answer": "未找到该文档，请补充更准确的文档名。",
         "structured_intent": "structure",
         "structured_result": {"structure": {"status": "not_found"}}},
        {"configurable": {"llm": object()}})
    assert out["answer"] == "未找到该文档，请补充更准确的文档名。"


@pytest.mark.asyncio
async def test_gate_refuses_out_of_domain(monkeypatch):
    """门禁开启时，出域问题应先拒答，而不是进入路由/检索。"""
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", True)
    monkeypatch.setattr(qa_graph, "_require_model_cfg", lambda: {"model_name": "x"})
    monkeypatch.setattr(qa_graph, "get_rewrite_llm", lambda cfg: object())

    async def fake_check_domain(q, ents, llm):
        return False

    monkeypatch.setattr(qa_graph, "check_domain", fake_check_domain)
    out = await qa_graph.understand_node(
        {"query": "红楼梦有多少章", "history": []}, {"configurable": {}})
    assert out.get("refuse") is True
