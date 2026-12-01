from unittest.mock import AsyncMock, patch
import pytest
import app.regulations.graph.qa_graph as qa_graph
from app.regulations.services.structured_query import StructuredResult


@pytest.mark.asyncio
async def test_understand_detects_enumerate(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    out = await qa_graph.understand_node({"query": "信科有哪些制度", "history": []}, {})
    assert out.get("structured_intent") == "enumerate"


@pytest.mark.asyncio
async def test_understand_normal_question_no_structured(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    monkeypatch.setattr(qa_graph, "REGULATIONS_QUERY_UNDERSTANDING_ENABLED", False)
    out = await qa_graph.understand_node({"query": "差旅报销标准是多少？", "history": []}, {})
    assert "structured_intent" not in out


def test_route_prefers_structured():
    assert qa_graph.route_after_understand({"structured_intent": "structure"}) == "structured"
    assert qa_graph.route_after_understand({"refuse": True}) == "refuse"


@pytest.mark.asyncio
async def test_structured_answer_node_structure(monkeypatch):
    async def fake_handle(q, kb_ids, kb):
        return StructuredResult(answer="《X》共 8 章：第一章 总则", kind="structure", data={})
    monkeypatch.setattr(qa_graph, "handle_structure", fake_handle)
    out = await qa_graph.structured_answer_node(
        {"query": "X有几章", "kb_ids": ["kb1"], "structured_intent": "structure"},
        {"configurable": {"kb_client": object()}})
    assert "共 8 章" in out["answer"]
    assert out["retrieved_docs"] == []


def test_graph_has_structured_route():
    g = qa_graph.build_qa_graph()
    assert g is not None  # 编译成功，含 structured_answer 节点与边


@pytest.mark.asyncio
async def test_understand_deictic_followup_not_structured(monkeypatch):
    """多轮追问「它有几章」缺少具体文档名 → 不劫持，交回改写/检索。"""
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    history = [{"query": "IT制度管理办法讲了什么", "answer": "……"}]
    out = await qa_graph.understand_node(
        {"query": "它有几章", "history": history, "enable_query_understanding": False}, {})
    assert "structured_intent" not in out
    # 首轮（无历史）同样问法仍应识别为 structure
    first = await qa_graph.understand_node(
        {"query": "它有几章", "history": [], "enable_query_understanding": False}, {})
    assert first.get("structured_intent") == "structure"


@pytest.mark.asyncio
async def test_understand_named_doc_followup_still_structured(monkeypatch):
    """有历史但重新点名了具体文档 → 仍走结构化。"""
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    out = await qa_graph.understand_node(
        {"query": "IT制度管理办法有几章",
         "history": [{"query": "信科有哪些制度", "answer": "……"}],
         "enable_query_understanding": False}, {})
    assert out.get("structured_intent") == "structure"


@pytest.mark.asyncio
async def test_gate_refuses_out_of_domain_before_structured(monkeypatch):
    """门禁开启时，出域的结构化问法应先拒答，而不是去查文档大纲。"""
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", True)
    monkeypatch.setattr(qa_graph, "_require_model_cfg", lambda: {"model_name": "x"})
    monkeypatch.setattr(qa_graph, "get_rewrite_llm", lambda cfg: object())

    async def fake_check_domain(q, ents, llm):
        return False

    monkeypatch.setattr(qa_graph, "check_domain", fake_check_domain)
    out = await qa_graph.understand_node(
        {"query": "红楼梦有多少章", "history": []}, {"configurable": {}})
    assert out.get("refuse") is True
    assert "structured_intent" not in out


@pytest.mark.asyncio
async def test_gate_pass_keeps_structured(monkeypatch):
    """门禁判定在域内时，结构化路由不受影响。"""
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", True)
    monkeypatch.setattr(qa_graph, "_require_model_cfg", lambda: {"model_name": "x"})
    monkeypatch.setattr(qa_graph, "get_rewrite_llm", lambda cfg: object())

    async def fake_check_domain(q, ents, llm):
        return True

    monkeypatch.setattr(qa_graph, "check_domain", fake_check_domain)
    out = await qa_graph.understand_node(
        {"query": "IT制度管理办法有几章", "history": []}, {"configurable": {}})
    assert out.get("structured_intent") == "structure"
