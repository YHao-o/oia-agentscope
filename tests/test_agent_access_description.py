"""登录返回 agent_access 附带 description / placeholder 的测试。

description 取 mng 登录接口 agent_whitelist 各项下发的智能体描述（原样透传）；
placeholder 取 /api/intents 意图 definition（前端输入框占位文案）。

覆盖：
- mng_service.build_agent_definition_map 的映射构建规则
- auth._enrich_agent_access 对 agent_whitelist 的 placeholder 注入与 Redis 持久化
- orchestrator 缺失 / 融合失败时的降级行为
"""
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.routes.auth import (
    _MERGED_REGULATIONS_AGENT,
    _build_agent_access,
    _build_auth_success,
    _enrich_agent_access,
    _merge_regulations_agents,
    _normalize_agent_access,
)
from app.services.mng_service import build_agent_definition_map


# ---------- build_agent_definition_map ----------

class TestBuildAgentDefinitionMap:
    def test_normal_mapping(self):
        intents = [
            {
                "id": 123,
                "name": "生成PPT",
                "intentCode": "generate_ppt",
                "definition": "用于生成精美ppt",
                "agent": {"id": "999", "name": "生成PPT智能体"},
                "skills": [],
            },
            {
                "id": 124,
                "name": "生成表格",
                "intentCode": "generate_table",
                "definition": "用于生成表格",
                "agent": {"id": "888", "name": "表格智能体"},
                "skills": [],
            },
        ]
        assert build_agent_definition_map(intents) == {
            "999": "用于生成精美ppt",
            "888": "用于生成表格",
        }

    def test_first_definition_wins_for_same_agent(self):
        intents = [
            {"definition": "第一个", "agent": {"id": "1"}},
            {"definition": "第二个", "agent": {"id": "1"}},
        ]
        assert build_agent_definition_map(intents) == {"1": "第一个"}

    def test_skip_invalid_entries(self):
        intents = [
            "not-a-dict",
            {"definition": "无 agent"},
            {"agent": {"id": "2"}},
            {"agent": {"id": ""}, "definition": "空 id"},
            {"agent": "not-a-dict", "definition": "agent 非 dict"},
            {"agent": {"id": "3"}, "definition": ""},
        ]
        assert build_agent_definition_map(intents) == {}

    def test_empty_input(self):
        assert build_agent_definition_map([]) == {}
        assert build_agent_definition_map(None) == {}


# ---------- _enrich_agent_access ----------

class TestEnrichAgentAccess:
    def test_enrich_matched_only(self):
        permissions = {
            "agent_whitelist": [
                {"id": "123", "name": "制度问答", "show": 1},
                {"id": "999", "name": "生成PPT智能体", "show": 0,
                 "description": "帮您生成精美PPT"},
            ],
            "skill_blacklist": [],
        }
        original = permissions["agent_whitelist"][0]
        _enrich_agent_access(permissions, {"999": "用于生成精美ppt"})
        enriched = permissions["agent_whitelist"]
        # 匹配项注入 placeholder；mng 下发的 description 原样保留
        assert enriched[1]["placeholder"] == "用于生成精美ppt"
        assert enriched[1]["description"] == "帮您生成精美PPT"
        assert enriched[1]["name"] == "生成PPT智能体"
        # 未匹配项保持原对象（无 placeholder 字段）
        assert enriched[0] is original
        assert "placeholder" not in enriched[0]

    def test_noop_on_empty_definitions(self):
        permissions = {"agent_whitelist": [{"id": "1"}]}
        _enrich_agent_access(permissions, {})
        assert permissions["agent_whitelist"] == [{"id": "1"}]

    def test_noop_on_invalid_whitelist(self):
        permissions = {"agent_whitelist": "not-a-list"}
        _enrich_agent_access(permissions, {"1": "d"})
        assert permissions["agent_whitelist"] == "not-a-list"


# ---------- _build_auth_success 集成 ----------

_RESULT = {
    "verification": True,
    "user_info": {
        "id": "u1",
        "username": "zhangsan",
        "name": "小张",
        "department": "后勤部",
        "role": "普通用户",
    },
    "permissions": {
        "agent_whitelist": [
            {"id": "123", "name": "制度问答", "show": 1,
             "description": "解答公司内部制度相关问题"},
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "description": "帮您生成精美PPT"},
        ],
        "skill_blacklist": [],
    },
}

_FUSED = {
    "merged_intents": [],
    "merged_agents": [],
    "merged_skills": [],
    "default_orchestration": {},
    "agent_definitions": {"999": "用于生成精美ppt"},
}


def _make_request(orchestrator=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                redis_client=AsyncMock(),
                orchestrator_service=orchestrator,
            )
        )
    )


def _make_orchestrator(fused=None, exc=None):
    async def build_and_cache_user_config(**kwargs):
        if exc:
            raise exc
        return fused
    return SimpleNamespace(build_and_cache_user_config=build_and_cache_user_config)


class TestBuildAuthSuccess:
    @pytest.mark.asyncio
    async def test_agent_access_with_description(self):
        orch = _make_orchestrator(fused=_FUSED)
        request = _make_request(orchestrator=orch)
        with patch("app.routes.auth.fire_notify_mng_active"), \
             patch("app.routes.auth.save_user_permissions", new=AsyncMock()) as save_mock:
            resp = await _build_auth_success(copy.deepcopy(_RESULT), request)

        agent_access = resp["data"]["agent_access"]
        by_id = {a["id"]: a for a in agent_access}
        # description 取 mng 下发的智能体描述，placeholder 取意图 definition
        assert by_id["999"]["description"] == "帮您生成精美PPT"
        assert by_id["999"]["placeholder"] == "用于生成精美ppt"
        # "制度问答" 项被合并为统一的 regulations_agent：
        # description 取首个非空 mng 描述；placeholder 无 definition 注入为空
        assert by_id["regulations_agent"]["description"] == "解答公司内部制度相关问题"
        assert by_id["regulations_agent"]["placeholder"] == ""
        assert "123" not in by_id
        # 返回前端保留 show（前端据此决定是否渲染入口）；合并项无 show
        assert by_id["999"]["show"] == 0
        assert "show" not in by_id["regulations_agent"]

        # 存 Redis 的是已 enrich（placeholder 注入）且未合并的 permissions
        saved = save_mock.await_args.args[2]
        saved_by_id = {a["id"]: a for a in saved["agent_whitelist"]}
        assert saved_by_id["999"]["placeholder"] == "用于生成精美ppt"
        assert saved_by_id["999"]["description"] == "帮您生成精美PPT"
        assert "123" in saved_by_id  # 原始制度问答项保留
        assert saved_by_id["123"]["description"] == "解答公司内部制度相关问题"
        assert "placeholder" not in saved_by_id["123"]
        # Redis 原始权限仍含 show、未做空串兜底
        assert all("show" in a for a in saved["agent_whitelist"])

    @pytest.mark.asyncio
    async def test_degrade_when_orchestrator_missing(self):
        request = _make_request(orchestrator=None)
        with patch("app.routes.auth.fire_notify_mng_active"), \
             patch("app.routes.auth.save_user_permissions", new=AsyncMock()):
            resp = await _build_auth_success(copy.deepcopy(_RESULT), request)

        agent_access = resp["data"]["agent_access"]
        # 制度问答合并为 1 项 + 生成PPT 1 项
        assert len(agent_access) == 2
        by_id = {a["id"]: a for a in agent_access}
        # 降级路径（无 enrich）：description 仍取 mng 下发，placeholder 兜底空串
        assert by_id["999"]["description"] == "帮您生成精美PPT"
        assert by_id["999"]["placeholder"] == ""
        assert by_id["regulations_agent"]["description"] == "解答公司内部制度相关问题"
        assert by_id["regulations_agent"]["placeholder"] == ""
        # 返回前端保留 show（前端据此决定是否渲染入口）；合并项无 show
        assert by_id["999"]["show"] == 0
        assert "show" not in by_id["regulations_agent"]

    @pytest.mark.asyncio
    async def test_degrade_when_fuse_fails(self):
        orch = _make_orchestrator(exc=RuntimeError("mng down"))
        request = _make_request(orchestrator=orch)
        with patch("app.routes.auth.fire_notify_mng_active"), \
             patch("app.routes.auth.save_user_permissions", new=AsyncMock()) as save_mock:
            resp = await _build_auth_success(copy.deepcopy(_RESULT), request)

        agent_access = resp["data"]["agent_access"]
        by_id = {a["id"]: a for a in agent_access}
        assert by_id["999"]["description"] == "帮您生成精美PPT"
        assert by_id["999"]["placeholder"] == ""
        assert by_id["regulations_agent"]["description"] == "解答公司内部制度相关问题"
        assert by_id["regulations_agent"]["placeholder"] == ""
        # 权限仍正常保存（未 enrich、未合并；mng description 原样保留）
        saved = save_mock.await_args.args[2]
        assert all("placeholder" not in a for a in saved["agent_whitelist"])
        assert all(a.get("description") for a in saved["agent_whitelist"])
        assert len(saved["agent_whitelist"]) == 2


# ---------- _merge_regulations_agents ----------

class TestMergeRegulationsAgents:
    def test_merge_multiple_regulations_agents(self):
        whitelist = [
            {"id": "111", "name": "通用问答", "show": 1,
             "placeholder": "有什么可以帮您", "description": "通用问答描述"},
            {"id": "123", "name": "金科制度问答", "show": 1,
             "placeholder": "", "description": ""},
            {"id": "456", "name": "信科制度问答", "show": 1,
             "placeholder": "请输入您想咨询的制度问题",
             "description": "解答信科制度相关问题"},
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "placeholder": "请输入您想生成的PPT主题",
             "description": "帮您生成精美PPT"},
        ]
        merged = _merge_regulations_agents(whitelist)

        # 金科+信科合并为 1 项，位于首个命中原项位置；其余项原顺序保留；
        # 合并项 placeholder/description 均取各项首个非空值
        assert merged == [
            {"id": "111", "name": "通用问答", "show": 1,
             "placeholder": "有什么可以帮您", "description": "通用问答描述"},
            {"id": "regulations_agent", "name": "制度问答",
             "description": "解答信科制度相关问题",
             "placeholder": "请输入您想咨询的制度问题"},
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "placeholder": "请输入您想生成的PPT主题",
             "description": "帮您生成精美PPT"},
        ]
        # 多个制度问答智能体：placeholder 与 description 各取首个非空
        assert merged[1]["placeholder"] == "请输入您想咨询的制度问题"
        assert merged[1]["description"] == "解答信科制度相关问题"

    def test_merge_placeholder_all_empty(self):
        merged = _merge_regulations_agents([
            {"id": "123", "name": "金科制度问答",
             "placeholder": "", "description": "解答金科制度相关问题"},
            {"id": "456", "name": "信科制度问答",
             "placeholder": "", "description": ""},
        ])
        assert len(merged) == 1
        assert merged[0]["placeholder"] == ""
        # placeholder 全空为空串；description 取首个非空 mng 描述
        assert merged[0]["description"] == "解答金科制度相关问题"

    def test_merge_all_empty_fallback_constant(self):
        # placeholder 与 description 全为空：placeholder 空串，
        # description 兜底统一文案（保持前端显示不退化）
        merged = _merge_regulations_agents([
            {"id": "123", "name": "金科制度问答", "show": 1},
        ])
        assert merged[0]["placeholder"] == ""
        assert merged[0]["description"] == _MERGED_REGULATIONS_AGENT["description"]

    def test_no_hit_returns_original(self):
        whitelist = [{"id": "1", "name": "通用问答"}]
        assert _merge_regulations_agents(whitelist) is whitelist

    def test_empty_list(self):
        assert _merge_regulations_agents([]) == []

    def test_non_dict_items_robustness(self):
        merged = _merge_regulations_agents([
            "bad-item",
            {"id": "123", "name": "制度问答"},
            None,
        ])
        assert merged == [
            "bad-item",
            dict(_MERGED_REGULATIONS_AGENT, placeholder=""),
            None,
        ]

    def test_returned_item_not_polluting_constant(self):
        merged = _merge_regulations_agents([{"id": "123", "name": "制度问答"}])
        merged[0]["name"] = "被修改"
        assert _MERGED_REGULATIONS_AGENT["name"] == "制度问答"

    def test_input_not_modified(self):
        whitelist = [{"id": "123", "name": "金科制度问答"}]
        _merge_regulations_agents(whitelist)
        assert whitelist == [{"id": "123", "name": "金科制度问答"}]


# ---------- _normalize_agent_access ----------
class TestNormalizeAgentAccess:
    def test_fill_empty_description_and_keep_show(self):
        items = [
            {"id": "111", "name": "通用问答", "show": 1},
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "description": "用于生成精美ppt", "placeholder": "请输入您想生成的PPT主题"},
            {"id": "222", "name": "无show无描述"},
        ]
        normalized = _normalize_agent_access(items)
        assert normalized == [
            {"id": "111", "name": "通用问答", "show": 1, "description": "", "placeholder": ""},
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "description": "用于生成精美ppt", "placeholder": "请输入您想生成的PPT主题"},
            {"id": "222", "name": "无show无描述", "description": "", "placeholder": ""},
        ]

    def test_drop_mcp_client_config(self):
        items = [{
            "id": "999", "name": "生成PPT智能体", "show": 0,
            "mcpClientConfig": {"authorization": "Bearer secret"},
        }]
        assert _normalize_agent_access(items) == [
            {"id": "999", "name": "生成PPT智能体", "show": 0,
             "description": "", "placeholder": ""}
        ]

    def test_none_description_filled_with_empty_string(self):
        assert _normalize_agent_access(
            [{"id": "1", "name": "a", "show": 1, "description": None}]
        ) == [{"id": "1", "name": "a", "show": 1, "description": "", "placeholder": ""}]

    def test_keeps_other_fields(self):
        item = {"id": "1", "name": "a", "show": 1, "extra": "keep-me"}
        assert _normalize_agent_access([item]) == [
            {"id": "1", "name": "a", "show": 1, "extra": "keep-me",
             "description": "", "placeholder": ""}
        ]

    def test_non_dict_items_kept_as_is(self):
        assert _normalize_agent_access(["bad", None]) == ["bad", None]

    def test_empty_and_invalid_input(self):
        assert _normalize_agent_access([]) == []
        assert _normalize_agent_access("not-a-list") == "not-a-list"

    def test_input_not_modified(self):
        items = [{"id": "1", "name": "a", "show": 1}]
        _normalize_agent_access(items)
        assert items == [{"id": "1", "name": "a", "show": 1}]
