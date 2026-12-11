"""按智能体收窄生成产物白名单的单测。

覆盖：
1. resolve_allowed_extensions：单命中 / 全命中交集 / 缺配置不收窄 / 空值
2. filter_allowed 显式白名单覆盖全局白名单
3. intent_config.yml 的 artifact_whitelist_agents 段可解析且格式正确
"""
import yaml

from app.services.file_change_detector import (
    ALLOWED_EXTENSIONS,
    filter_allowed,
    resolve_allowed_extensions,
)

_PER_AGENT = {
    "agent_ppt": ["ppt", "pptx", "pdf", "png"],
    "agent_chart": ["png", "jpg", "jpeg"],
}


def test_single_agent_hit_returns_own_set():
    allowed = resolve_allowed_extensions(["agent_ppt"], _PER_AGENT)
    assert allowed == frozenset({"ppt", "pptx", "pdf", "png"})


def test_all_agents_hit_intersect():
    allowed = resolve_allowed_extensions(["agent_ppt", "agent_chart"], _PER_AGENT)
    assert allowed == frozenset({"png"})


def test_unconfigured_agent_keeps_global():
    # 混编场景：任一 agent 未配置专属白名单 → 不收窄
    assert resolve_allowed_extensions(["agent_ppt", "general_agent"], _PER_AGENT) is None
    assert resolve_allowed_extensions(["general_agent"], _PER_AGENT) is None


def test_empty_inputs_keep_global():
    assert resolve_allowed_extensions([], _PER_AGENT) is None
    assert resolve_allowed_extensions(["agent_ppt"], {}) is None
    assert resolve_allowed_extensions(["agent_ppt"], None) is None


def test_config_extensions_normalized():
    # 带点 / 大小写 / 字符串化均归一为不带点小写
    allowed = resolve_allowed_extensions(["a"], {"a": [".PPT", "Pptx"]})
    assert allowed == frozenset({"ppt", "pptx"})


def test_filter_allowed_with_explicit_set_overrides_global():
    paths = ["out/report.pptx", "out/slide.html", "out/preview.png", "out/debug.log"]
    ppt_only = frozenset({"ppt", "pptx"})
    assert filter_allowed(paths, ppt_only) == ["out/report.pptx"]
    # 不传显式集合时维持全局白名单（html 在全局白名单内）
    assert "out/slide.html" in filter_allowed(paths)
    # 显式集合可以比全局更宽（log 全局屏蔽，显式集合放行）
    assert filter_allowed(paths, frozenset({"log"})) == ["out/debug.log"]


def test_intent_config_artifact_whitelist_section_parses():
    from app.config import INTENT_CONFIG_PATH

    with open(INTENT_CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    section = raw.get("artifact_whitelist_agents")
    assert isinstance(section, dict) and section, "artifact_whitelist_agents 段缺失"
    for agent_id, exts in section.items():
        assert isinstance(agent_id, str) and agent_id
        assert isinstance(exts, list) and exts
        for e in exts:
            assert isinstance(e, str) and e.lstrip(".").lower() not in ("",)
            # 配置约定：不带点、全小写（resolve 会归一，但配置本身保持规整）
            assert e == e.lstrip(".").lower()


def test_global_whitelist_unchanged_default_behavior():
    # 回归：不配置专属白名单时，全局白名单行为不变
    assert "pptx" in ALLOWED_EXTENSIONS
    assert "html" in ALLOWED_EXTENSIONS
    assert "svg" not in ALLOWED_EXTENSIONS
