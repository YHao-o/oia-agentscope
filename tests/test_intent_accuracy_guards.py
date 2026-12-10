"""意图准确率护栏单测。

覆盖四类改动：
1. 改写保真护栏（引用材料/长度/数字）与回退
2. 意图置信度解析、去重、数量上限、未知 id 低置信
3. 低置信澄清判据与事件短路
4. ReAct 的 agent 白名单、单步超时、重复动作收敛
5. 并行前依赖线索降级
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.services.orchestrator_service as orch_module
from app.intent.models import Intent, IntentConfig, IntentResult
from app.intent.recognizer import (
    MAX_INTENTS_PER_TURN,
    UNKNOWN_INTENT_CONFIDENCE,
    IntentRecognizer,
)
from app.intent.rewriter import (
    QueryRewriter,
    check_rewrite_faithfulness,
    detect_material_task,
)
from app.orchestrator.base import TaskResult
from app.orchestrator.react import ReActOrchestrator
from app.services.orchestrator_service import (
    CLARIFICATION_QUESTION,
    OrchestratorService,
)
from app.services.round_state import RoundState


# ==================== 1. 改写保真护栏 ====================


def test_faithfulness_rejects_dropped_quoted_material():
    original = "请帮我润色这段：「今天天气很好，我们出去走走吧」"
    assert check_rewrite_faithfulness(original, "请帮我润色") == "quoted-content-dropped"


def test_faithfulness_accepts_preserved_quoted_material():
    original = "请帮我润色这段：「今天天气很好」"
    rewritten = "请帮我润色以下内容：「今天天气很好」"
    assert check_rewrite_faithfulness(original, rewritten) == ""


def test_faithfulness_rejects_number_loss_without_time_words():
    original = "报销标准是每天300元，一共5天"
    rewritten = "报销标准是每天三百元"
    assert check_rewrite_faithfulness(original, rewritten) == "number-dropped"


def test_faithfulness_allows_relative_time_conversion():
    """近3个月 → 日期区间：属于合法改写，不应判为丢数字。"""
    original = "近3个月的报销记录"
    rewritten = "2026-09至2026-12的报销记录"
    assert check_rewrite_faithfulness(original, rewritten) == ""


def test_faithfulness_allows_time_pronoun_conversion():
    original = "今天的新闻"
    rewritten = "2026-12-10的新闻"
    assert check_rewrite_faithfulness(original, rewritten) == ""


def test_faithfulness_rejects_material_shrink():
    original = "请帮我翻译以下内容：" + "这是一段需要完整保留的材料。" * 3
    assert check_rewrite_faithfulness(original, "请帮我翻译") == "content-shrunk"


@pytest.mark.asyncio
async def test_rewriter_falls_back_on_conflict(monkeypatch):
    # 无冒号分隔：材料边界不可判定，走通用"引号材料"护栏
    original = "请帮我润色「今天天气很好，我们出去走走吧」"

    async def _fake_complete(*args, **kwargs):
        return "帮我润色一下"

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake_complete)
    rewriter = QueryRewriter(
        client=MagicMock(), model_config={}, rewrite_prompt="时间：{{current_date}}"
    )
    text, meta = await rewriter.rewrite(original, history=[{"role": "user", "content": "hi"}])

    assert text == original
    assert meta["guard"]["conflict"] == "quoted-content-dropped"


@pytest.mark.asyncio
async def test_rewriter_keeps_faithful_result(monkeypatch):
    rewritten = "请帮我润色这段内容：「今天天气很好，我们出去走走吧」"

    async def _fake_complete(*args, **kwargs):
        return rewritten

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake_complete)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")
    text, meta = await rewriter.rewrite(
        "请帮我润色这段：「今天天气很好，我们出去走走吧」",
        history=[{"role": "user", "content": "hi"}],
    )

    assert text == rewritten
    assert "guard" not in meta


# ==================== 2. 原文加工任务（跳过时间归一） ====================


def test_detect_material_task_translation_with_colon():
    is_task, material = detect_material_task("请帮我翻译以下内容:今天天气怎么样")
    assert is_task is True
    assert material == "今天天气怎么样"


def test_detect_material_task_translation_without_separator():
    is_task, material = detect_material_task("翻译今天的新闻")
    assert is_task is True
    assert material == ""


def test_detect_material_task_summary_instruction_only_is_not_protected():
    """总结今天的会议：时间词属于指令，应正常归一。"""
    is_task, material = detect_material_task("总结今天的会议")
    assert is_task is False
    assert material == ""


def test_detect_material_task_plain_time_question_is_not_protected():
    is_task, _ = detect_material_task("今天的新闻有哪些")
    assert is_task is False


@pytest.mark.asyncio
async def test_rewrite_skips_translation_task_without_history(monkeypatch):
    called = False

    async def _fake(*args, **kwargs):
        nonlocal called
        called = True
        return "不应被调用"

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")

    original = "请帮我翻译以下内容:今天天气怎么样"
    text, meta = await rewriter.rewrite(original, history=[])

    assert text == original
    assert meta == {}
    assert called is False


@pytest.mark.asyncio
async def test_rewrite_rejects_material_time_normalization(monkeypatch):
    """有历史时仍允许补全指代，但材料里的"今天"不能被改成日期。"""

    async def _fake(*args, **kwargs):
        return "请帮我翻译以下内容：2026-12-10天气怎么样"

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")

    original = "请帮我翻译以下内容:今天天气怎么样"
    text, meta = await rewriter.rewrite(
        original, history=[{"role": "assistant", "content": "上一轮内容"}]
    )

    assert text == original
    assert meta["guard"]["conflict"] == "material-altered"


@pytest.mark.asyncio
async def test_rewrite_keeps_material_and_appends_constraint(monkeypatch):
    rewritten = "请帮我翻译以下内容：今天天气怎么样"

    async def _fake(*args, **kwargs):
        return rewritten

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")

    text, meta = await rewriter.rewrite(
        "请帮我翻译以下内容:今天天气怎么样",
        history=[{"role": "assistant", "content": "上一轮内容"}],
    )

    assert text == rewritten
    assert "特别约束" in meta["system_prompt"]
    assert "guard" not in meta


@pytest.mark.asyncio
async def test_summary_instruction_still_normalizes_time(monkeypatch):
    """非原文加工任务（总结今天的会议）不应被误拦，时间归一仍生效。"""

    async def _fake(*args, **kwargs):
        return "2026-12-10的会议总结"

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")

    text, _ = await rewriter.rewrite("总结今天的会议", history=[])

    assert text == "2026-12-10的会议总结"


# ==================== 3. 意图解析 ====================


def _recognizer_with_intents() -> IntentRecognizer:
    rec = IntentRecognizer.__new__(IntentRecognizer)
    rec._intent_map = {
        "general_chat": IntentConfig(
            id="general_chat", name="通用问答", agent="general_agent"
        ),
        "render_chart": IntentConfig(
            id="render_chart", name="数据可视化", agent="chart_agent"
        ),
    }
    return rec


def test_parse_intents_reads_confidence_and_dedupes():
    rec = _recognizer_with_intents()
    data = {
        "intents": [
            {"id": "general_chat", "query": "那个怎么弄", "confidence": 0.2},
            {"id": "general_chat", "query": "那个怎么弄", "confidence": 0.2},
            {"id": "bogus_intent", "query": "随便问问"},
        ]
    }

    intents = rec._parse_intents(data, "那个怎么弄")

    assert [i.id for i in intents] == ["general_chat", "general_chat"]
    # 第一条保留模型置信度；未知 id 压到低置信
    assert intents[0].confidence == pytest.approx(0.2)
    assert intents[1].confidence == pytest.approx(UNKNOWN_INTENT_CONFIDENCE)


def test_parse_intents_defaults_missing_confidence_to_one():
    rec = _recognizer_with_intents()
    intents = rec._parse_intents(
        {"intents": [{"id": "render_chart", "query": "画图"}]}, "画图"
    )
    assert intents[0].confidence == pytest.approx(1.0)


def test_parse_intents_caps_max_count():
    rec = _recognizer_with_intents()
    data = {
        "intents": [
            {"id": "general_chat", "query": f"问题{i}", "confidence": 0.9}
            for i in range(MAX_INTENTS_PER_TURN + 4)
        ]
    }
    intents = rec._parse_intents(data, "x")
    assert len(intents) == MAX_INTENTS_PER_TURN


def test_parse_intents_empty_falls_back_to_general_chat():
    rec = _recognizer_with_intents()
    intents = rec._parse_intents({"intents": []}, "原始问题")
    assert len(intents) == 1
    assert intents[0].id == "general_chat"
    assert intents[0].confidence == pytest.approx(1.0)


# ==================== 3. 低置信澄清 ====================


def _clarify(intents, **kwargs):
    params = {
        "history": [],
        "has_upload": False,
        "enabled": True,
        "min_confidence": 0.5,
    }
    params.update(kwargs)
    return OrchestratorService._clarification_question(intents, **params)


def test_clarify_on_low_confidence_general_chat():
    intent = Intent(id="general_chat", query="那个怎么弄", agent="general_agent", confidence=0.2)
    assert _clarify([intent]) == CLARIFICATION_QUESTION


def test_no_clarify_for_high_confidence():
    intent = Intent(id="general_chat", query="你好", agent="general_agent", confidence=0.95)
    assert _clarify([intent]) is None


def test_no_clarify_for_specific_intent():
    intent = Intent(id="render_chart", query="画图", agent="chart_agent", confidence=0.2)
    assert _clarify([intent]) is None


def test_no_clarify_for_multi_intent():
    intents = [
        Intent(id="general_chat", query="a", agent="general_agent", confidence=0.2),
        Intent(id="render_chart", query="b", agent="chart_agent", confidence=0.2),
    ]
    assert _clarify(intents) is None


def test_no_clarify_when_upload_present():
    intent = Intent(id="general_chat", query="这个", agent="general_agent", confidence=0.2)
    assert _clarify([intent], has_upload=True) is None


def test_no_repeat_clarification():
    intent = Intent(id="general_chat", query="那个", agent="general_agent", confidence=0.2)
    history = [{"role": "assistant", "content": CLARIFICATION_QUESTION}]
    assert _clarify([intent], history=history) is None


def test_clarify_disabled_by_config():
    intent = Intent(id="general_chat", query="那个", agent="general_agent", confidence=0.1)
    assert _clarify([intent], enabled=False) is None


@pytest.mark.asyncio
async def test_low_confidence_short_circuits_before_orchestration(monkeypatch):
    """低置信澄清：不发编排 LLM、不执行编排器，直接 summary 收尾。"""

    async def _no_uploads(request, session_id):
        return False

    async def _no_hint(request, session_id):
        return ""

    monkeypatch.setattr(orch_module, "has_unbound_uploads", _no_uploads)
    monkeypatch.setattr(orch_module, "build_recognizer_file_hint", _no_hint)

    svc = OrchestratorService.__new__(OrchestratorService)
    svc._orchestrator_params = {
        "parallel_timeout": 5,
        "pipeline_step_timeout": 5,
        "react_max_steps": 3,
        "clarify_enabled": True,
        "clarify_min_confidence": 0.5,
    }
    svc._intent_client = object()
    svc._intent_model_cfg = {}
    svc._workspace_manager = MagicMock()
    fake_orch = MagicMock()
    svc._create_orchestrator = lambda mode, factory: fake_orch

    rec = MagicMock()
    rec.recognize_intents = AsyncMock(return_value=(
        [Intent(id="general_chat", query="那个怎么弄", agent="general_agent", confidence=0.2)],
        {},
    ))
    rec.plan_orchestration = AsyncMock()
    rec.get_orchestration_mode = MagicMock(return_value="pipeline")

    rewriter = MagicMock()
    rewriter.rewrite = AsyncMock(return_value=("那个怎么弄", {}))

    async def _ws_ok():
        return (MagicMock(), MagicMock())

    ws_task = asyncio.create_task(_ws_ok())
    events = [
        ev async for ev in svc._run_with_workspace_task(
            ws_task=ws_task,
            rewriter=rewriter,
            recognizer=rec,
            user_input="那个怎么弄",
            history=[],
            messages=[{"role": "user", "content": "那个怎么弄"}],
            session_id="s1",
            user_id="u1",
            session_service=MagicMock(),
            agent_id=None,
            langfuse_service=None,
            round_state=RoundState(),
        )
    ]
    await ws_task

    payloads = [json.loads(ev[6:].strip()) for ev in events if ev.startswith("data: ")]
    types = [p["type"] for p in payloads]
    assert "intent_clarification" in types
    summary = next(p for p in payloads if p["type"] == "summary")
    assert summary["content"] == CLARIFICATION_QUESTION
    rec.plan_orchestration.assert_not_awaited()
    fake_orch.run.assert_not_called()


# ==================== 4. ReAct 防护 ====================


def _react_orch(**kwargs):
    return ReActOrchestrator(
        agent_factory=kwargs.pop("agent_factory", MagicMock()),
        think_client=MagicMock(),
        think_model_config={},
        think_prompt="{{task}}{{scratch}}{{available_actions}}",
        max_steps=kwargs.pop("max_steps", 3),
        step_timeout=kwargs.pop("step_timeout", 5.0),
    )


def _ir(agents):
    return IntentResult(
        rewritten_query="q",
        intents=[Intent(id=f"i{k}", query="q", agent=a) for k, a in enumerate(agents)],
        relation="independent",
        execution_order=[],
    )


@pytest.mark.asyncio
async def test_react_rejects_unauthorized_agent():
    orch = _react_orch()
    orch._think = AsyncMock(side_effect=[
        {
            "thought": "t",
            "is_final": False,
            "next_action": {
                "name": "call_agent",
                "args": {"agent_id": "regulations_agent", "query": "查制度"},
            },
        },
        {"thought": "t", "is_final": True, "conclusion": "done"},
    ])

    events = [ev async for ev in orch.run(_ir(["general_agent"]), langfuse_service=None)]

    orch.agent_factory.create_for_agent.assert_not_called()
    observe = [e for e in events if '"react_observe"' in e]
    assert observe and "不允许调用智能体" in observe[0]


@pytest.mark.asyncio
async def test_react_step_timeout_converges():
    orch = _react_orch(step_timeout=0.01, max_steps=3)
    orch._think = AsyncMock(side_effect=[
        {
            "thought": "t",
            "is_final": False,
            "next_action": {
                "name": "call_agent",
                "args": {"agent_id": "general_agent", "query": "q"},
            },
        },
        {"thought": "t", "is_final": True, "conclusion": "done"},
    ])

    async def _slow(*args, **kwargs):
        await asyncio.sleep(1)
        yield None

    orch._run_single_agent = _slow

    loop = asyncio.get_running_loop()
    started = loop.time()
    events = [ev async for ev in orch.run(_ir(["general_agent"]), langfuse_service=None)]
    elapsed = loop.time() - started

    assert elapsed < 0.5
    assert any("react_observe" in e and "执行超时" in e for e in events)
    assert any('"summary"' in e and "done" in e for e in events)


@pytest.mark.asyncio
async def test_react_repeated_action_converges():
    orch = _react_orch(max_steps=5)
    action = {
        "thought": "t",
        "is_final": False,
        "next_action": {
            "name": "call_agent",
            "args": {"agent_id": "general_agent", "query": "q"},
        },
    }
    orch._think = AsyncMock(side_effect=[action, action, action])

    async def _ok(*args, **kwargs):
        yield TaskResult(
            intent_id="react_general_agent", agent_id="general_agent",
            success=True, output="结果",
        )

    orch._run_single_agent = _ok

    events = [ev async for ev in orch.run(_ir(["general_agent"]), langfuse_service=None)]

    # 第二次相同动作即收敛，不会跑满 max_steps
    assert sum(1 for e in events if '"react_act"' in e) == 1
    assert any('"react_final"' in e for e in events)


# ==================== 5. 依赖降级 ====================


def test_dependency_marker_downgrades_parallel():
    intents = [
        Intent(id="a", query="查询上季度差旅费用", agent="general_agent"),
        Intent(id="b", query="根据上述数据画趋势图", agent="chart_agent"),
    ]
    assert OrchestratorService._downgrade_unsafe_parallel("independent", intents) == "related_fixed"


def test_independent_without_marker_stays_parallel():
    intents = [
        Intent(id="a", query="查今天的新闻", agent="general_agent"),
        Intent(id="b", query="画一张销售柱状图", agent="chart_agent"),
    ]
    assert OrchestratorService._downgrade_unsafe_parallel("independent", intents) == "independent"


def test_single_intent_never_downgraded():
    intents = [Intent(id="a", query="根据上述数据画图", agent="chart_agent")]
    assert OrchestratorService._downgrade_unsafe_parallel("independent", intents) == "independent"
