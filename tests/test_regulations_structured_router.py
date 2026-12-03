import logging

import pytest
from app.regulations.services import structured_router as sr


@pytest.mark.asyncio
async def test_route_multi_intent():
    async def llm(prompt):
        return '{"routes":["structure","retrieval"],"doc_name":"IT制度管理实施办法","topic":null,"confidence":0.9}'
    d = await sr.route_question("IT制度管理实施办法有几章，主要内容是什么", llm)
    assert d.routes == ["structure", "retrieval"]
    assert d.doc_name == "IT制度管理实施办法"
    assert d.fallback is False


@pytest.mark.asyncio
async def test_route_unknown_route_filtered_and_empty_becomes_retrieval():
    async def llm(prompt):
        return '{"routes":["unknown"],"confidence":0.9}'
    d = await sr.route_question("q", llm)
    assert d.routes == ["retrieval"]


@pytest.mark.asyncio
async def test_route_low_confidence_becomes_retrieval():
    async def llm(prompt):
        return '{"routes":["structure"],"confidence":0.3}'
    d = await sr.route_question("IT制度管理实施办法有几章", llm)
    assert d.routes == ["retrieval"]


@pytest.mark.asyncio
async def test_route_invalid_json_falls_back_to_keywords():
    async def llm(prompt):
        return "not json"
    d = await sr.route_question("IT制度管理实施办法一共有几章", llm)
    assert d.routes == ["structure"]
    assert d.fallback is True


@pytest.mark.asyncio
async def test_route_llm_error_without_keyword_is_retrieval():
    async def llm(prompt):
        raise RuntimeError("boom")
    d = await sr.route_question("差旅报销标准是多少", llm)
    assert d.routes == ["retrieval"]
    assert d.fallback is True


@pytest.mark.asyncio
async def test_route_llm_error_logs_warning_with_traceback(caplog):
    async def llm(prompt):
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger=sr.__name__):
        await sr.route_question("差旅报销标准是多少", llm)
    assert any(
        r.levelno == logging.WARNING and r.exc_info for r in caplog.records
    )


@pytest.mark.parametrize("confidence", ["NaN", "Infinity", "-Infinity"])
def test_parse_route_non_finite_confidence_is_zero(confidence):
    parsed = sr.parse_route_answer(
        '{"routes":["structure"],"confidence":%s}' % confidence
    )
    assert parsed["confidence"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence", ["NaN", "Infinity", "-Infinity"])
async def test_route_non_finite_confidence_cannot_bypass_low_confidence_guard(confidence):
    async def llm(prompt):
        return '{"routes":["structure"],"confidence":%s}' % confidence

    d = await sr.route_question("IT制度管理实施办法有几章", llm, min_confidence=0.6)
    assert d.routes == ["retrieval"]
    assert d.confidence == 0.0
