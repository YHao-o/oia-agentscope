# 结构化制度问答 LLM 路由实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用独立 LLM 路由节点 + 多路召回/去噪文档匹配 + 统一回答合成，修复“文档在库里但结构问题匹配不到”，并开启检索理解流水线。

**Architecture:** 新增 `intent_router` 图节点输出多意图集合；`structured_prepare` 执行结构化处理器；检索问题走现有 `understand_query` 全流水线（改写/HyDE/Step-back/对比拆解）后调 `/retrieval`；`generate` 节点统一用模型汇总检索与结构化结果（纯结构化也润色）。领域拒答代码保留但保持关闭。

**Tech Stack:** Python 3.13、FastAPI、LangGraph、httpx、pytest/pytest-asyncio、项目 `.venv`。

**Spec:** `docs/superpowers/specs/2026-12-01-structured-qa-llm-routing-design.md`

## Global Constraints

- 所有测试用项目虚拟环境：`.venv/Scripts/python.exe -m pytest ...`（系统 Python 缺 `gmssl`）。
- 不引入新依赖。
- 领域拒答代码**保留**，`REGULATIONS_DOMAIN_GATE_ENABLED` 保持 `false`。
- SSE 契约不变；只有图节点 `generate` 的 `on_chat_model_stream` 会透传，节点名必须保持 `generate`。
- KB 内部接口不变；`documents/query` 的 `page_size` 上限 100。
- 配置默认值与 spec 第 7 节完全一致。
- 关键词逻辑保留为 LLM 路由故障兜底，不得重新成为主路径。

## Review Focus

- 发文方 + 标题 + 「关于印发 / 的通知 / 文号」的文件名变体：必须唯一命中目标文档。
- 多分类枚举汇总：示例文档必须与来源分类绑定，不得被模型改挂到“文档数最多的分类”。
- 路由 LLM 返回否定句、多标签、非法 JSON、超时：不得错误分流。
- 纯结构化润色模型失败：必须回退模板答案，接口不能 500。
- 混合路由结构化失败：不得在最终答案里出现候选文档列表，应交给 RAG。

---

### Task 1: 路由模块（解析 / 校验 / 故障兜底）

**Files:**
- Create: `app/regulations/services/structured_router.py`
- Test: `tests/test_regulations_structured_router.py`

**Interfaces:**
- Produces:
  - `@dataclass class RouteDecision: routes: list[str]; doc_name: str | None; topic: str | None; confidence: float; fallback: bool`
  - `async def route_question(question: str, llm_call_fn: Callable[[str], Awaitable[str]], *, min_confidence: float = 0.6) -> RouteDecision`
  - `def parse_route_answer(raw: str) -> dict | None`
- Consumes: `detect_structured_intent` from `app.regulations.services.structured_query`.

- [ ] **Step 1: 写失败测试**

```python
# tests/test_regulations_structured_router.py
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_router.py -q`
Expected: FAIL（模块不存在）。

- [ ] **Step 3: 实现 `structured_router.py`**

提示词按 spec 6.2；`parse_route_answer` 解析 JSON（允许 ```json 包裹），过滤未知 route、去重、补默认值；`route_question` 在异常/解析失败/空结果时用 `detect_structured_intent` 兜底；`confidence < min_confidence` 时返回 `["retrieval"]`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_router.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/services/structured_router.py tests/test_regulations_structured_router.py
git commit -m "feat(regulations): add LLM structured-intent router"
```

---

### Task 2: 配置项与图状态字段

**Files:**
- Modify: `app/regulations/config.py`
- Modify: `app/regulations/graph/state.py`
- Test: `tests/test_regulations_config.py`, `tests/test_regulations_domain_gate.py`

**Interfaces:**
- Produces module constants（代码内置默认值，**不读环境变量**）：
  - `STRUCTURED_INTENT_ROUTER_ENABLED = True`
  - `STRUCTURED_ROUTER_TIMEOUT_SECONDS = 5`
  - `STRUCTURED_ROUTER_MIN_CONFIDENCE = 0.6`
  - `STRUCTURED_DOC_LLM_SELECT_ENABLED = True`
  - `STRUCTURED_DOC_LLM_TOP_K = 30`
  - `STRUCTURED_DOC_LLM_TIMEOUT_SECONDS = 5`
  - `STRUCTURED_DOC_SUFFIX_LEN = 10`
  - `REGULATIONS_QUERY_UNDERSTANDING_ENABLED` 默认改为 `true`（环境变量，保留）
- Produces `QAState` 新字段：`routes: list[str]`、`doc_name: str | None`、`topic: str | None`、`router_confidence: float`、`router_fallback: bool`、`structured_answer: str`、`structured_result: dict`。

- [ ] **Step 1: 写失败测试**

```python
def test_understanding_default_and_structured_constants(monkeypatch):
    import importlib
    import app.regulations.config as c
    monkeypatch.delenv("REGULATIONS_QUERY_UNDERSTANDING_ENABLED", raising=False)
    c = importlib.reload(c)
    assert c.REGULATIONS_QUERY_UNDERSTANDING_ENABLED is True
    assert c.STRUCTURED_INTENT_ROUTER_ENABLED is True
    assert c.STRUCTURED_DOC_LLM_SELECT_ENABLED is True
    assert c.STRUCTURED_DOC_LLM_TOP_K == 30
```

同时把 `tests/test_regulations_domain_gate.py` 中原“understanding defaults false”的断言改为 `is True`。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_config.py tests/test_regulations_domain_gate.py -q`
Expected: FAIL（属性不存在 / 默认值不符）。

- [ ] **Step 3: 实现配置与状态字段**

按 Interfaces 添加 `os.getenv` 读取与 `QAState` 字段；不改领域门禁默认值（仍 false）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_config.py tests/test_regulations_domain_gate.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/config.py app/regulations/graph/state.py tests/test_regulations_config.py tests/test_regulations_domain_gate.py
git commit -m "feat(regulations): add structured routing config and state"
```

---

### Task 3: `StructuredResult.status` 与处理器状态

**Files:**
- Modify: `app/regulations/services/structured_query.py`
- Test: `tests/test_regulations_structured_query.py`

**Interfaces:**
- Produces：`struct StructuredResult(answer: str, kind: str, data: dict = {}, status: str = "ok")`
- 状态取值：`ok | no_outline | ambiguous | not_found | error`。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q -k status`
Expected: FAIL（`status` 不存在 / 断言失败）。

- [ ] **Step 3: 实现 status**

给 `StructuredResult` 增加 `status="ok"`；`handle_structure` 在无 KB/无候选/歧义/未解析/KB 异常处返回对应 status；`handle_enumerate` 在无 KB/无文档/KB 异常处返回 `not_found`/`error`，成功默认 `ok`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q`
Expected: PASS（含既有用例）。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/services/structured_query.py tests/test_regulations_structured_query.py
git commit -m "feat(regulations): add status to structured results"
```

---

### Task 4: 去噪 / 多路召回 / 包含优先匹配

**Files:**
- Modify: `app/regulations/services/structured_query.py`
- Test: `tests/test_regulations_structured_query.py`

**Interfaces:**
- Produces:
  - `def denoise_title(text: str) -> str`：去文号、`关于印发/印发/的通知/通知/关于`，复用 `_normalize_name`。
  - `def build_search_variants(name: str, suffix_len: int = 10) -> list[str]`：`[name, denoise_title(name), denoise_title(name)[-suffix_len:]]` 去重、长度 ≥4。
  - `def match_candidates(name: str, candidates: list[dict]) -> tuple[dict | None, list[dict]]`：去噪包含优先 → 1.0；否则 LCS/长度；唯一条件 0.5 且 1.5x。
  - `handle_structure(..., doc_name_hint: str | None = None, llm_call_fn=None)`：先按 variants 搜索合并；无唯一命中时**无论搜索结果是否为空**都拉全量再匹配。
- Consumes: `KBClient.query_documents`、`_fetch_all_candidates`。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q -k "denoise or containment or suffix or full_scan"`
Expected: FAIL。

- [ ] **Step 3: 实现去噪、变体、包含优先与弱结果全量兜底**

`handle_structure` 流程按 spec 6.4：名称（`doc_name_hint` 优先）→ variants 搜索合并 → `match_candidates` → 无唯一则 `_fetch_all_candidates` 再匹配。保持现有 outline 与 status 逻辑。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/services/structured_query.py tests/test_regulations_structured_query.py
git commit -m "fix(regulations): match document title variants with denoise and multi-search"
```

---

### Task 4b: 枚举汇总示例归属

**Files:**
- Modify: `app/regulations/services/structured_query.py`
- Test: `tests/test_regulations_structured_query.py`

**Interfaces:**
- `async def _summary_answer(kept: list[dict], data: dict, kb_client=None, scope_kb_ids: list[str] | None = None) -> StructuredResult`
- 示例来源：每个知识库组取 `doc_count` 最大的分类；若该分类首屏 `items` 为空，按 `category_id` 调一次 `query_documents([group["kb_id"]], category_id=..., page_size=REGULATIONS_ENUM_SUMMARY_EXAMPLES)`（组无 kb_id 时回退 `scope_kb_ids`）；仍无示例则退回“第一个有 items 的分类”，并**显式标注来源分类**。
- 文案：示例来自最大分类 → `其中{分类}最多，如…`；退化为其它分类 → `示例（{分类}）：…`。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q -k "examples_follow_largest or labels_fallback"`
Expected: FAIL（`_summary_answer` 仍是同步、无归属示例）。

- [ ] **Step 3: 实现**

把 `_summary_answer` 改为 async，`handle_enumerate` 的两处调用（默认汇总、主题 0 命中回落）都传入 `kb_client` 与 `scope_kb_ids`；按 Interfaces 实现最大分类取示例、按 category_id 补取、退化标注。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q`
Expected: PASS（含既有 enumerate 用例）。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/services/structured_query.py tests/test_regulations_structured_query.py
git commit -m "fix(regulations): bind enumerate summary examples to their category"
```

---

### Task 5: LLM 文档选择兜底

**Files:**
- Modify: `app/regulations/services/structured_query.py`
- Test: `tests/test_regulations_structured_query.py`

**Interfaces:**
- Produces `async def select_document_with_llm(question: str, candidates: list[dict], llm_call_fn, *, timeout: float = 5.0) -> str | None`。
- `handle_structure` 在确定性匹配仍无唯一结果且候选非空时调用；候选取 `STRUCTURED_DOC_LLM_TOP_K`（30）内；`STRUCTURED_DOC_LLM_SELECT_ENABLED=false` 时跳过。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q -k "llm_select or deterministic"`
Expected: FAIL。

- [ ] **Step 3: 实现**

prompt 只含问题与 `[{doc_id, filename}]`；严格 JSON；`asyncio.wait_for`；异常/非法返回 `None`。在 `handle_structure` 中接入，确定性命中时不调用。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_query.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/services/structured_query.py tests/test_regulations_structured_query.py
git commit -m "feat(regulations): add LLM document selection fallback"
```

---

### Task 6: `intent_router` / `structured_prepare` 节点与图路由

**Files:**
- Modify: `app/regulations/graph/qa_graph.py`
- Modify: `tests/test_regulations_structured_graph.py`

**Interfaces:**
- Produces:
  - `async def intent_router_node(state, config) -> dict`：调用 `route_question`，写 `routes/doc_name/topic/router_confidence/router_fallback`；`STRUCTURED_INTENT_ROUTER_ENABLED=false` 时只用 `detect_structured_intent`（无命中 → `["retrieval"]`）。
  - `async def structured_prepare_node(state, config) -> dict`：按 routes 调 `handle_structure` / `handle_enumerate`，写 `structured_answer`、`structured_result`、`structured_intent`。
  - `def route_after_router(state) -> str`：有结构化 route → `"structured_prepare"`，否则 `"rewrite"`。
  - `def route_after_structured_prepare(state) -> str`：含 retrieval → `"rewrite"`，否则 `"generate"`。
- 图：入口 `intent_router`；边 `intent_router → structured_prepare | rewrite`；`structured_prepare → rewrite | generate`；`rewrite` 保持现有 `clarify/refuse/retrieve` 分支；`retrieve → generate`。
- 删除 `structured_answer` 节点与 `route_after_understand` 中的 `"structured"` 分支。

- [ ] **Step 1: 写失败测试**

```python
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
    out = await qa_graph.intent_router_node(
        {"query": "IT制度管理办法有几章"}, {"configurable": {}})
    assert out["routes"] == ["structure"]
```

Existing tests for the old `structured_answer_node` and keyword detection must be replaced by the above.

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q`
Expected: FAIL。

- [ ] **Step 3: 实现节点与图**

`intent_router_node` 用 `config["configurable"].get("llm")` 构造 `llm_call_fn`（`ainvoke` → content），无则 `get_rewrite_llm(_require_model_cfg())`；**llm_call_fn 惰性解析**（第一次调用时才构建），保证测试传 `{}` 配置、或路由开关关闭时不需要模型配置。超时 `STRUCTURED_ROUTER_TIMEOUT_SECONDS`。`structured_prepare_node` 复用 `_run_structured`：纯结构化把全部 answer 拼接并写 `structured_intent`；混合只拼 `status=="ok"` 的结果，失败结果丢弃且不写 `structured_intent`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/graph/qa_graph.py tests/test_regulations_structured_graph.py
git commit -m "feat(regulations): add router and structured-prepare graph nodes"
```

---

### Task 7: `understand_node` 去除关键词分流，开启理解

**Files:**
- Modify: `app/regulations/graph/qa_graph.py`
- Modify: `tests/test_regulations_structured_graph.py`

**Interfaces:**
- `understand_node` 不再调用 `detect_structured_intent` / `_confirm_intent`（删除该函数与相关 import）。
- routes 含结构化时，理解产出的 `clarification` 置为 `None`（混合路由不被澄清打断）。
- 纯检索/混合路由在理解开启时执行完整 `understand_query`；`enable_query_understanding=False` 仍短路为原 query。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q -k "clarification or no_longer"`
Expected: FAIL。

- [ ] **Step 3: 实现**

移除结构化判定块与 `_confirm_intent`；保留领域门禁（默认关）；理解结果写入状态后，若 `routes` 含 structure/enumerate 则 `clarification=None`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/graph/qa_graph.py tests/test_regulations_structured_graph.py
git commit -m "refactor(regulations): move intent detection out of understand node"
```

---

### Task 8: `generate` 统一合成（含纯结构化润色）

**Files:**
- Modify: `app/regulations/graph/qa_graph.py`
- Modify: `app/regulations/graph/prompts.py`
- Test: `tests/test_regulations_structured_graph.py`

**Interfaces:**
- Produces:
  - `def structured_ok(state: QAState) -> bool`：任一 `structured_result[*].status == "ok"` 且有 `structured_answer`。
  - `def build_generation_context(state: QAState) -> str`：结构化块（若 ok）+ 检索片段。
  - `GENERATION_STRUCTURED_SYSTEM_PROMPT` / `GENERATION_STRUCTURED_USER_TEMPLATE` 加入 `prompts.py`。
- `generate_node` 行为：
  - 无 docs + 结构化 ok → 模型润色 `structured_answer`；异常回退模板。
  - 有 docs + 结构化 ok → prompt 同时包含两者。
  - 无 docs + 无 ok 结构化但有 `structured_answer` → 直接返回模板（候选/未找到等）。
  - 无 docs 且无结构化 → 现有「未检索到相关内容，无法回答。」。

- [ ] **Step 1: 写失败测试**

```python
def test_build_generation_context_includes_structured_block():
    state = {"query": "q", "structured_answer": "《X》共 8 章",
             "structured_result": {"structure": {"status": "ok"}},
             "retrieved_docs": [{"document_name": "a", "content": "c", "page_start": 1, "page_end": 2}]}
    ctx = qa_graph.build_generation_context(state)
    assert "《X》共 8 章" in ctx and "c" in ctx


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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q -k "generation_context or polishes or falls_back"`
Expected: FAIL。

- [ ] **Step 3: 实现 helpers、prompt 与 generate 分支**

纯结构化 prompt 必须包含 `问题` 与 `结构化结果` 两个占位，并在 system prompt 中增加“分类计数与示例的归属必须保持结构化结果原样，不得把某分类的示例改挂到另一分类”；模型异常时捕获并返回 `structured_answer`。混合场景将结构化块放在检索 `context` 之前。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/graph/qa_graph.py app/regulations/graph/prompts.py tests/test_regulations_structured_graph.py
git commit -m "feat(regulations): synthesize structured and retrieval answers"
```

---

### Task 9: 工具与部署配置

**Files:**
- Modify: `tools/policy_qa_tools.py`
- Modify: `tests/test_regulations_tool.py`
- Modify: `.env.example`
- Modify: `charts/cia-agentscope/templates/config.tpl`
- Modify: `charts/cia-agentscope/values.yaml`
- Modify: `charts/cia-agentscope/values-prod.yaml`

**Interfaces:**
- 工具调用 `run_general_qa` 不再传 `enable_query_understanding=False`（使用服务默认 True）。
- `.env.example`：仅保留/确认 `REGULATIONS_QUERY_UNDERSTANDING_ENABLED=true`；**不新增**结构化路由参数（使用代码内置常量）。
- helm：`understandingEnabled: true`；**不新增** `structured` 配置块，`config.tpl` 不输出结构化路由开关。

- [ ] **Step 1: 写失败测试**

更新 `tests/test_regulations_tool.py` 两处 `assert_awaited_once_with(...)`：移除 `enable_query_understanding=False`，断言只含 `question/kb_ids/user_id/user_department`。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_tool.py -q`
Expected: FAIL（实际仍带旧参数）。

- [ ] **Step 3: 修改工具与部署模板**

删掉工具里的注释与参数；更新 `.env.example` 与 helm 的 `understandingEnabled`（不新增结构化参数）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_tool.py -q`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add tools/policy_qa_tools.py tests/test_regulations_tool.py .env.example charts/cia-agentscope
git commit -m "chore(regulations): enable query understanding for policy-qa tool"
```

---

### Task 10: 回归与本地端到端验证

**Files:** 无新增（只修失败用例）。

- [ ] **Step 1: 跑法规测试**

Run: `.venv/Scripts/python.exe -m pytest tests -k "regulations" -q`
Expected: PASS（含新增 router/status/graph 用例）。

- [ ] **Step 2: 跑全量回归**

Run: `.venv/Scripts/python.exe -m pytest tests -q`
Expected: 除 4 个已知环境失败（`test_md_export_tools` ×3、`test_task_completion_guard` ×1）外全部 PASS；若出现新失败，修到绿。

- [ ] **Step 3: 本地 6183 端到端**

启动本地 KB（6183），用真实 token 构造 `KBClient`，执行：
1. `handle_structure("《中国银保监会关于印发银行业保险业突发事件信息报告办法的通知…》有几章", ...)` 或同款标题变体 → 返回章数；
2. 截图 fixture 的四个文件名跑 `match_candidates` → 目标唯一命中；
3. 用 fake LLM 跑 `intent_router_node` + `understand_node` + `structured_prepare_node` + `generate_node`，验证 routes/答案合成；
4. 用多分类 fixture 跑 `handle_enumerate`，确认示例标注为“其中{最大分类}最多”或“示例（{实际分类}）”，不再出现无归属拼接。

Expected：目标文档命中；纯结构化走润色分支（fake LLM）；混合路由 prompt 同时含事实与片段；枚举示例与分类一致。

- [ ] **Step 4: Commit（如有修复）**

```bash
git add app tests .env.example charts
git commit -m "test(regulations): regression for structured routing and title matching"
```

---

## 自检记录

- **Spec 覆盖**：路由（Task 1/6）、配置（Task 2）、状态（Task 3）、标题匹配（Task 4）、枚举示例归属（Task 4b）、LLM 选择（Task 5）、理解开启（Task 7/9）、回答合成（Task 8）、拒答保留（Global Constraints）、端到端（Task 10）均有对应任务。
- **类型一致性**：`RouteDecision`、`StructuredResult.status`、`structured_answer/structured_result/routes` 在任务间名称一致。
- **Review Focus**：5 条均绑定到 Task 4/1/8 的测试。
- **未覆盖/留给 builder**：prompt 最终措辞、路由缓存、阈值调优、stage 文案、`topic` hint。
