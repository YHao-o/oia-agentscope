"""领域门禁开关单测：env 解析 / 门禁关闭不判域 / 门禁开启仍拒答 / 理解关闭纯透传。"""
import importlib
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.regulations.config as reg_config
import app.regulations.graph.qa_graph as qa_graph


@pytest.fixture
def reload_config(monkeypatch):
    """按测试指定 env 重载 config 模块；用例结束恢复未设置并重载。"""
    def _reload(value):
        if value is None:
            monkeypatch.delenv("REGULATIONS_DOMAIN_GATE_ENABLED", raising=False)
        else:
            monkeypatch.setenv("REGULATIONS_DOMAIN_GATE_ENABLED", value)
        return importlib.reload(reg_config)

    yield _reload

    monkeypatch.delenv("REGULATIONS_DOMAIN_GATE_ENABLED", raising=False)
    importlib.reload(reg_config)


def test_domain_gate_defaults_false(reload_config):
    mod = reload_config(None)
    assert mod.REGULATIONS_DOMAIN_GATE_ENABLED is False


def test_understanding_defaults_false_and_new_flags(monkeypatch):
    monkeypatch.delenv("REGULATIONS_QUERY_UNDERSTANDING_ENABLED", raising=False)
    monkeypatch.delenv("STRUCTURED_INTENT_LLM_FALLBACK", raising=False)
    monkeypatch.delenv("REGULATIONS_ENUM_LIST_LIMIT", raising=False)
    mod = importlib.reload(reg_config)
    assert mod.REGULATIONS_QUERY_UNDERSTANDING_ENABLED is False
    assert mod.STRUCTURED_INTENT_LLM_FALLBACK is True
    assert mod.REGULATIONS_ENUM_LIST_LIMIT == 20


@pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", "on"])
def test_domain_gate_true_values(reload_config, raw):
    mod = reload_config(raw)
    assert mod.REGULATIONS_DOMAIN_GATE_ENABLED is True


@pytest.mark.parametrize("raw", ["false", "FALSE", "0", "no", "off"])
def test_domain_gate_false_values(reload_config, raw):
    mod = reload_config(raw)
    assert mod.REGULATIONS_DOMAIN_GATE_ENABLED is False


@pytest.mark.asyncio
async def test_domain_gate_disabled_skips_check_and_refuse(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    check = AsyncMock(side_effect=AssertionError("check_domain 不应被调用"))
    monkeypatch.setattr(qa_graph, "check_domain", check)

    result = await qa_graph.understand_node(
        {"query": "什么是架构委", "history": [], "enable_query_understanding": False},
        {},
    )

    assert not result.get("refuse")
    assert result["standalone_query"] == "什么是架构委"
    assert result["retrieval_queries"] == ["什么是架构委"]
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_domain_gate_enabled_refuses_out_of_domain(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", True)
    monkeypatch.setattr(qa_graph, "_model_cfg", {"model_name": "test-model"})
    monkeypatch.setattr(qa_graph, "get_rewrite_llm", lambda cfg: MagicMock())
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(qa_graph, "check_domain", check)

    result = await qa_graph.understand_node({"query": "什么是架构委", "history": []}, {})

    assert result["refuse"] is True
    assert result["qtype"] == "out_of_domain"
    assert result["retrieval_queries"] == []
    check.assert_awaited_once()


@pytest.mark.asyncio
async def test_understanding_env_off_passes_query_through(monkeypatch):
    monkeypatch.setattr(qa_graph, "REGULATIONS_DOMAIN_GATE_ENABLED", False)
    monkeypatch.setattr(qa_graph, "REGULATIONS_QUERY_UNDERSTANDING_ENABLED", False)

    def _fail(_cfg):
        raise AssertionError("无历史时不应构建改写 LLM")

    monkeypatch.setattr(qa_graph, "get_rewrite_llm", _fail)

    result = await qa_graph.understand_node(
        {"query": "差旅报销标准是什么？", "history": []}, {}
    )

    assert result == {"standalone_query": "差旅报销标准是什么？"}
