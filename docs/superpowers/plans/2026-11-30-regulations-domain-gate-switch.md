# 制度问答领域门禁开关 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让制度问答在工具化部署下可通过环境变量关闭"首轮出域拒答"门禁，避免宿主已判意图后工具内二次拒答。

**Architecture:** 新增模块级常量 `REGULATIONS_DOMAIN_GATE_ENABLED`（默认 `true`，行为不变），在 `qa_graph.understand_node` 领域门禁条件前做短路。生产通过 Helm values / env 设为 `false` 后重启生效；不修改工具调用代码、不改门禁实现本身。

**Tech Stack:** Python 3 / pytest / pytest-asyncio / Helm（ConfigMap env 渲染）

**Spec:** `docs/superpowers/specs/2026-11-30-regulations-tool-mode-alignment-design.md`

## Global Constraints

- 新常量名固定为 `REGULATIONS_DOMAIN_GATE_ENABLED`，默认值 `"true"`，布尔解析与 `app/regulations/config.py` 现有开关一致：`.strip().lower() in ("1", "true", "yes", "on")`。
- 生产目标值：`REGULATIONS_DOMAIN_GATE_ENABLED=false`、`REGULATIONS_QUERY_UNDERSTANDING_ENABLED=false`、`REGULATIONS_RERANK_TOP_K_OVERRIDE=10`。
- 不修改 `tools/policy_qa_tools.py`、`config/agent_config.yml`、知识库选择逻辑、领域判定 prompt。
- 不删除 `refuse_node` / 领域门禁代码。
- 不修改 `REGULATIONS_TOP_K_OVERRIDE`（保持 `20`）。
- 所有文件操作使用完整 Windows 绝对路径。

## Review Focus

- env 未设置 → 必须仍为 `true`，否则升级即改变所有环境行为。
- env 大小写/多种写法（`false`/`FALSE`/`0`/`no`/`off`）→ 必须都为 `false`。
- 门禁关闭且 `enable_query_understanding=false` → `check_domain` 绝不调用、不产生 `refuse`、原 query 直接作为检索 query。
- 门禁开启且 `check_domain` 返回 `False` → 仍 `refuse: true` 且不检索（保留原能力）。
- 理解 env 关闭 → 无历史时完全不构建改写 LLM，原 query 透传。
- Helm 生产渲染必须同时出现 `"false"`、`"10"`、`"false"` 三个值；基础 values 仍为 `"true"`。

---

### Task 1: 配置开关 + QA 图接入（含测试）

**Files:**
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\app\regulations\config.py:16-20`
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\app\regulations\graph\qa_graph.py:13-20`
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\app\regulations\graph\qa_graph.py:108-110`
- Test: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\tests\test_regulations_domain_gate.py`
- Docs: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\docs\superpowers\specs\2026-11-30-regulations-tool-mode-alignment-design.md`
- Docs: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\docs\superpowers\plans\2026-11-30-regulations-domain-gate-switch.md`

**Interfaces:**
- Consumes: 现有 `extract_entities` / `check_domain` / `get_rewrite_llm` / `_legacy_rewrite`（均在 `qa_graph` 已导入）。
- Produces: `app.regulations.config.REGULATIONS_DOMAIN_GATE_ENABLED: bool`；`qa_graph` 门禁条件受其控制。

- [ ] **Step 1: Write the failing test**

创建 `tests/test_regulations_domain_gate.py`：

```python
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


def test_domain_gate_defaults_true(reload_config):
    mod = reload_config(None)
    assert mod.REGULATIONS_DOMAIN_GATE_ENABLED is True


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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_regulations_domain_gate.py -v`
Expected: FAIL（`AttributeError: module 'app.regulations.config' has no attribute 'REGULATIONS_DOMAIN_GATE_ENABLED'` 或 `qa_graph` 无该属性）

- [ ] **Step 3: Add the config constant**

在 `app/regulations/config.py` 的 `REGULATIONS_RERANK_TOP_K_OVERRIDE` 之后、`# ---- query 理解与改写开关 ----` 之前插入：

```python
# ---- 领域门禁开关 ----
# 首轮出域拒答总开关；false 时所有问题一律进入理解/检索。
# 工具化部署（宿主已做意图/领域判断）建议设为 false。
REGULATIONS_DOMAIN_GATE_ENABLED = os.getenv(
    "REGULATIONS_DOMAIN_GATE_ENABLED", "true"
).strip().lower() in ("1", "true", "yes", "on")
```

- [ ] **Step 4: Wire the flag into the graph**

在 `app/regulations/graph/qa_graph.py` 的 `from app.regulations.config import (...)` 块首项加入 `REGULATIONS_DOMAIN_GATE_ENABLED,`。

将 `understand_node` 中：

```python
    if not state.get("history"):
```

改为：

```python
    if REGULATIONS_DOMAIN_GATE_ENABLED and not state.get("history"):
```

- [ ] **Step 5: Run test to verify it passes**

Run: `python -m pytest tests/test_regulations_domain_gate.py -v`
Expected: 全部 PASS

- [ ] **Step 6: Commit**

```bash
git add app/regulations/config.py app/regulations/graph/qa_graph.py tests/test_regulations_domain_gate.py docs/superpowers/specs/2026-11-30-regulations-tool-mode-alignment-design.md docs/superpowers/plans/2026-11-30-regulations-domain-gate-switch.md
git commit -m "feat(regulations): 新增 REGULATIONS_DOMAIN_GATE_ENABLED 开关，工具化部署可关闭二次拒答"
```

---

### Task 2: 部署配置（Helm + .env.example）

**Files:**
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\charts\cia-agentscope\values.yaml:178-180`
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\charts\cia-agentscope\templates\config.tpl:202-203`
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\charts\cia-agentscope\values-prod.yaml:26-29`
- Modify: `D:\pycharm_project\OIA-Agentscope\oia-agentscope\.env.example:91-95`

**Interfaces:**
- Consumes: `REGULATIONS_DOMAIN_GATE_ENABLED` from Task 1.
- Produces: Helm 渲染出 `REGULATIONS_DOMAIN_GATE_ENABLED`；生产覆盖 `false` + `rerankTopKOverride: 10` + `query.understandingEnabled: false`。

- [ ] **Step 1: Add chart default (behavior unchanged)**

在 `values.yaml` 的 `rerankTopKOverride: 5` 之后插入：

```yaml
    # 首轮出域拒答总开关；工具化部署建议 false（宿主已判意图/领域）
    domainGateEnabled: true
```

- [ ] **Step 2: Render the env in the ConfigMap template**

在 `config.tpl` 的 `REGULATIONS_RERANK_TOP_K_OVERRIDE` 行之后插入：

```
REGULATIONS_DOMAIN_GATE_ENABLED: {{ .Values.api.regulations.domainGateEnabled | quote }}
```

- [ ] **Step 3: Add production overrides**

在 `values-prod.yaml` 的 `api:` 段、`opensandbox.poolSize: 0` 之后插入：

```yaml
  # 制度问答：工具化部署关闭二次门禁与二次改写，扩大重排召回
  regulations:
    domainGateEnabled: false
    rerankTopKOverride: 10
    query:
      understandingEnabled: false
```

- [ ] **Step 4: Document the env in .env.example**

在 `.env.example` 的 `REGULATIONS_RERANK_TOP_K_OVERRIDE=5` 之后插入：

```
# 首轮出域拒答总开关；工具化部署建议 false（宿主已判意图/领域）
REGULATIONS_DOMAIN_GATE_ENABLED=true
```

- [ ] **Step 5: Verify rendered values**

Run:

```bash
helm template oia-agentscope charts/cia-agentscope -f charts/cia-agentscope/values.yaml -f charts/cia-agentscope/values-prod.yaml | grep -E "REGULATIONS_(DOMAIN_GATE_ENABLED|RERANK_TOP_K_OVERRIDE|QUERY_UNDERSTANDING_ENABLED)"
```

Expected:

```
REGULATIONS_DOMAIN_GATE_ENABLED: "false"
REGULATIONS_RERANK_TOP_K_OVERRIDE: "10"
REGULATIONS_QUERY_UNDERSTANDING_ENABLED: "false"
```

Run:

```bash
helm template oia-agentscope charts/cia-agentscope -f charts/cia-agentscope/values.yaml | grep REGULATIONS_DOMAIN_GATE_ENABLED
```

Expected: `REGULATIONS_DOMAIN_GATE_ENABLED: "true"`

（若本机无 helm，改为人工核对四处修改的键名与缩进，并在提交信息里注明未执行渲染验证。）

- [ ] **Step 6: Commit**

```bash
git add charts/cia-agentscope/values.yaml charts/cia-agentscope/templates/config.tpl charts/cia-agentscope/values-prod.yaml .env.example
git commit -m "feat(deploy): 制度问答门禁开关接入 helm 与环境变量示例，生产关闭门禁并调大重排召回"
```
