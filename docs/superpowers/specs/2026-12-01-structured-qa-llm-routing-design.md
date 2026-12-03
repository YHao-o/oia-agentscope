# 结构化制度问答增强设计：LLM 多意图路由 + 文档匹配

- 日期：2026-12-01
- 状态：待评审
- 范围：`app/regulations`（制度问答工具链路），不涉及 KB 服务本身

## 1. 背景

截图问题：知识库里明明有《中央国债登记结算有限责任公司关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf》，用户问「中央国债登记结算有限责任公司IT制度管理实施办法一共有几章」，系统却返回「找到多个候选文档」，没有命中该文档。

同时，目前结构化意图由关键词正则判定，存在误分流风险（例如「这个制度都有哪些要求？」会被判成 enumerate），而现有 LLM 兜底只在关键词**未命中**时触发，无法纠正误命中。

生产单知识库最大文档量约 470 份；用户可访问文档量在此量级。

## 2. 根因

### 2.1 召回失败（search 是连续子串匹配）

本地 kb_app 实测：

| search 词 | 结果 |
|---|---|
| `银行业保险业突发事件信息报告办法`（标题核心） | 命中 |
| `中国银保监会银行业保险业突发事件信息报告办法`（发文方+标题，缺“关于印发”） | 0 条 |
| `中国银保监会关于印发…的通知`（完整文件名） | 命中 |

截图问法 = 发文方 + 标题，而库内文件名在中间插入了「关于印发」、结尾带「的通知 + 文号」，因此 search 返回 0。

### 2.2 匹配失败（公共前缀主导相似度）

当前 `fuzzy_pick_document` 打分 = 归一化后最长公共子串 ÷ 问题标题长度。用截图真实文件名模拟：

| 文档 | 公共子串 | 得分 |
|---|---|---|
| 目标：…关于印发IT制度管理实施办法的通知… | 14（仅公司名前缀） | 0.583 |
| …IT综合整治工作规则 | 16（公司名+IT） | 0.667 |
| …IT供应商安全管理规程 | 16 | 0.667 |
| …IT固定资产管理规程 | 16 | 0.667 |

目标排不进 top3，返回的候选恰好是截图中的三份。

### 2.3 关键词误分流

关键词命中后直接走结构化，无复核：

| 问题 | 关键词 | 实际 |
|---|---|---|
| 这个制度都有哪些要求？ | enumerate | 内容问答 |
| 制度目录更新流程是什么？ | structure | 内容问答 |
| 文件里都有哪些条款需要修改？ | enumerate | 内容问答 |

## 3. 目标 / 非目标 / 反目标

### 目标

1. 新增**独立的 LLM 意图路由节点**，支持多意图组合（retrieval / structure / enumerate 可多选）。
2. 组合结果合成**一条连贯答案**（流式）；**纯结构化结果也由模型润色**，不设开关，默认开启。
3. structure 类问题能命中「办法 vs 印发通知」这类标题变体。
4. 关键词规则退出主路径，仅作为 LLM 故障时的应急兜底。
5. **开启检索理解能力**：改写、HyDE、Step-back、对比型问题拆解全部启用；纯结构化/枚举不跑理解流水线。
6. 领域拒答**仅关闭开关**（代码保留）；不删除。
7. 保持现有 SSE 事件契约、`/api/v1/policy/qa` 响应契约和阻塞路径行为。

### 非目标

- 不改 KB 服务的 search/outline 接口。
- 不改前端。
- 不做跨会话历史记忆（当前服务无状态，`history=[]`）。
- 不在本期重写 RAG 生成 prompt 的其它规则。
- 不把意图路由合并进 `understand_query` 内部：路由保持独立节点，理解流水线只服务检索。

### 反目标（即使能跑也算失败）

- 结构化问题和内容问题被拼成两段互不相关的答案。
- 路由 LLM 抖动导致同一问题时而结构化、时而 RAG，且无兜底。
- 纯结构化问题仍返回未经模型组织的模板文本。

## 4. 现状链路

```
Agent → policy_qa(question)
  → PolicyQAService.run_general_qa / run_general_qa_stream
    → LangGraph
      rewrite(understand_node)
        ├─ 领域门禁（默认关）
        ├─ detect_structured_intent（关键词）
        ├─ （未命中且疑似）LLM 复核
        └─ 条件路由：clarify / refuse / structured / retrieve
      structured_answer → handle_structure / handle_enumerate → END
      retrieve → generate → END
```

- `handle_structure`：extract_document_name → search(name) → 0 条才全量分页 → `fuzzy_pick_document` → outline。
- 流式映射只放行 `generate` 节点的 `on_chat_model_stream`；其它节点调 LLM 不会输出到前端（`policy_qa_service._map_event_to_sse`）。
- 结构化直答 `retrieved_docs=[]`，`resolve_result_type` 依赖 `structured_intent` 判 normal，避免空答/知识缺口污染。
- `understand_query` 是检索专用流水线：规则分类、实体、业务意图、改写、HyDE、Step-back、对比拆解子问题。

## 5. 方案对比与选择

| 方案 | 内容 | 结论 |
|---|---|---|
| 1. 纯 LLM 单意图 + 关键词故障兜底 | 每次请求一次分类，单意图 | 解决误分流，但不支持组合问法 |
| 2. 关键词主路径 + LLM 复核 | 关键词命中后复核 | 仍有规则盲区，否决 |
| **3. LLM 多意图路由（选中）** | 独立路由节点输出意图集合，组合执行 | 支持“几章 + 主要内容”这类混合问法 |

答案合成：

| 方式 | 内容 | 结论 |
|---|---|---|
| **A. 模型统一汇总（选中）** | 检索 + 结构化结果都交给最终回答节点，模型统一组织；纯结构化也由模型润色 | 体验一致，复用现有流式 |
| B. 两段答案拼接 | 模板段 + 生成段 | 割裂，否决 |

文档匹配：确定性逻辑为主（多路召回 + 去噪 + 包含优先），仅在歧义时用 LLM 选择 top30。理由：470 份全量扫描仅 5 页，确定性逻辑可覆盖本次案例，LLM 只处理真正的别名/简称。

## 6. 详细设计

### 6.1 图结构

新增节点：

```
intent_router（LLM 多意图路由，图入口）
  ├─ 仅 structure/enumerate → structured_prepare → generate → END
  ├─ 含 retrieval（纯检索或混合） → structured_prepare（若有结构化）→ rewrite → retrieve → generate → END
  └─ rewrite 内保留（默认关闭的）领域门禁 → refuse → END
```

说明：

- `intent_router` 是**独立节点**，不复用 `understand_query`；路由在进入理解流水线之前完成。
- `structured_prepare` 只在 routes 含 structure/enumerate 时执行：调用对应处理器，写 `structured_answer` / `structured_result` / `structured_intent`，不发最终答案。
- 纯结构化：`structured_prepare → generate`，由 generate 用模型润色。
- 混合：`structured_prepare → rewrite → retrieve → generate`；rewrite 即现有 `understand_node`，开启完整理解流水线。
- 纯检索：`intent_router → rewrite → retrieve → generate`，与现状一致（仅理解默认开启）。
- generate 节点名保持不变，SSE 映射无需改动。

新增状态字段：

```python
routes: list[str]              # retrieval / structure / enumerate 的集合
structured_answer: str         # 结构化/枚举处理器的模板结果（可多段拼接）
structured_result: dict        # {"structure": {...}, "enumerate": {...}}，观测/合成用
```

保留 `structured_intent: str`：纯结构化路由无论成败都写入（最终答案由它兜底）；混合路由仅在结构化 `status == ok` 时写入。

### 6.2 意图路由节点

调用方式：使用与改写复核相同的辅助 LLM（`get_rewrite_llm(_require_model_cfg())`），非流式，temperature=0，短输出。

**执行范围**：每次 `policy_qa` 调用都执行，**不受 `enable_query_understanding` / `REGULATIONS_QUERY_UNDERSTANDING_ENABLED` 控制**，仅由 `STRUCTURED_INTENT_ROUTER_ENABLED` 控制。原因：工具化生产链路理解开关可能被调用方关闭，但路由是结构化能力的前置条件，必须独立生效。

System prompt（要点）：

```
你是制度问答意图路由器。可多选：
- structure: 问某文档的章节/节/条/附件数量、目录、大纲、结构
- enumerate: 列举某范围（知识库/分类/主题）的制度或文档清单
- retrieval: 查找条款/要求/流程/标准/职责等具体内容
规则：
1. 问具体内容/要求/流程/标准 → retrieval，即使出现“制度/目录/文件”等词
2. 问某文档几章/几条/目录/大纲 → structure
3. 问有哪些制度/列出清单/包含哪些文件 → enumerate
4. 同时问结构与内容 → ["structure","retrieval"]
5. 不确定 → ["retrieval"]
只输出 JSON：
{"routes":["structure"],"doc_name":"...或null","topic":"...或null","confidence":0.0}
```

用户消息：`问题：{question}`

输出校验：

- JSON 解析失败、`routes` 非列表/含未知值 → 视为失败；
- 去重、过滤非法值；空集合 → `["retrieval"]`；
- `confidence < STRUCTURED_ROUTER_MIN_CONFIDENCE`（默认 0.6）→ `["retrieval"]`；
- `doc_name` / `topic` 仅作下游提示（structure 优先用 `doc_name`，为空则 `extract_document_name`）。

失败降级（LLM 超时/异常/输出非法）：

- 使用现有关键词 `detect_structured_intent` 作应急：命中 → `routes=[intent]`；未命中 → `["retrieval"]`；
- 不再调用旧的 `confirm_structured_with_llm`（避免二次失败）；
- 记录 `router_fallback=true` 与异常信息。

`STRUCTURED_INTENT_ROUTER_ENABLED=false` 时回退到现有「关键词 + LLM 复核」逻辑（回滚开关）。

### 6.3 结构化状态与执行

`StructuredResult` 增加 `status` 字段：

| status | 含义 |
|---|---|
| `ok` | structure：唯一命中且 outline 已解析，返回章节/条数；enumerate：正常产出汇总或下钻列表 |
| `no_outline` | structure：文档命中但未做章节解析 |
| `ambiguous` | structure：多候选，无法唯一确定 |
| `not_found` | structure：未找到文档；enumerate：无任何可枚举文档 |
| `error` | KB 调用失败 |

- **纯结构化路由**：无论 status 如何都返回对应 answer；`structured_intent` 始终写入（与现状一致，避免纯结构化场景被误判 empty）。
  - `status == ok` → generate 用模型润色；
  - 其它状态 → 直接返回模板提示（候选/未找到/未解析/错误），不做模型润色。
- **混合路由（含 retrieval）**：只有 `status == ok` 的结果拼入 `structured_answer` 并写 `structured_intent`；其它状态直接丢弃，由 RAG 正常回答，不输出候选提示。
- `structured_prepare` 按 routes 依次调用 `handle_structure` / `handle_enumerate`，成功结果用 `\n\n` 拼接。

### 6.4 structure 文档匹配

`resolve_document(question, routes, kb_client, llm_call_fn)`：

1. **名称**：优先路由 `doc_name`，否则 `extract_document_name(question)`。
2. **去噪**：
   - 去掉文号：`（…〔2024〕113号）`、`〔2019〕29号`、`[2019]29号` 等；
   - 去掉模板词：`关于印发`、`印发`、`的通知`、`通知`、`关于`；
   - 复用 `_normalize_name` 去标点/空白。
3. **多路召回**（按顺序，按 `doc_id` 去重）：
   - 原始名称；
   - 去噪后的名称；
   - 去噪名称的**末 10 个字符**（`STRUCTURED_DOC_SUFFIX_LEN`，默认 10）。
   每次 `query_documents(search=variant, page_size=50)`。
4. **确定性匹配**（对问题名与文件名都先去噪）：
   - 去噪问题名是文件名连续子串 → 1.0；
   - 否则 `最长公共子串 ÷ 去噪问题名长度`；
   - 唯一条件：最高分 ≥0.5 且 ≥ 次高分 ×1.5；包含 1.0 但多篇包含 → 视为歧义。
5. **全量兜底**：没有唯一命中时，`_fetch_all_candidates`（page_size=100，最多 50 页；470 份≈5 页）后重新匹配。
6. **LLM 文档选择**（`STRUCTURED_DOC_LLM_SELECT_ENABLED` 默认开）：
   - 仅当仍无唯一命中且候选非空；
   - 候选：按去噪分数取 top `STRUCTURED_DOC_LLM_TOP_K`（默认 30），库小则全部；
   - 输入：问题 + `[{doc_id, filename}]`（不传正文）；
   - 输出：`{"doc_id": "..."}` 或 `{"doc_id": null}`；
   - 校验 doc_id ∈ 候选，否则无效；
   - 超时 `STRUCTURED_DOC_LLM_TIMEOUT_SECONDS`（默认 5s），异常/解析失败回退确定性结果。
7. 选中 → `query_document_outline(doc_id)`；未解析 → `no_outline`。

截图回归用例（单测 fixture）：目标 `…关于印发IT制度管理实施办法的通知（中债字〔2024〕113号）.pdf` + 三份 `…IT…规程/规则`，断言目标被唯一选中。

### 6.5 enumerate

保持现有分类汇总 / 分类下钻 / 主题下钻逻辑不变（含问句尾标点清洗、下钻跟随知识库收敛、0 命中回落）。路由的 `topic` 暂不覆盖现有残留主题提取，仅记录日志。

**汇总示例必须与分类绑定（修复截图问题）**：当前 `_summary_answer` 会把第一个有 items 的分类的示例拼在整段分类列表末尾，下游模型会把它们误挂到“文档数最多的分类”上（例如把人力资源示例说成开发指南）。改为：

1. 取该知识库 `doc_count` 最大的分类作为示例来源；
2. 若该分类在首屏 `items` 为空，按 `category_id` 额外调用一次 `documents/query` 取示例（`kb_ids` 取该组自身的 `kb_id`，page_size = 示例条数）；
3. 取不到时退化为“示例（实际来源分类）：…”，**禁止无归属地追加示例**；
4. 文案：示例来自最大分类时用“其中{分类}最多，如…”，否则用“示例（{分类}）：…”。

### 6.6 检索理解流水线（开启）

- 配置默认：`REGULATIONS_QUERY_UNDERSTANDING_ENABLED=true`；HyDE / Step-back / LLM 分类此前默认已开。
- Agent 工具移除 `enable_query_understanding=False` 的显式传参，使用服务默认 `True`；HTTP 调用方仍可按请求关闭。
- routes 含 retrieval（纯检索或混合）时执行完整 `understand_query`：分类 → 实体 → 业务意图（保持默认关闭）→ 改写 → HyDE → 对比拆解 → Step-back，产出 `retrieval_queries`。
- routes 只有结构化时不执行理解流水线。
- 混合路由若理解产生 `clarification.required`：**忽略澄清**，继续检索（避免结构化结果被丢弃）；澄清仅对纯检索路由生效。业务意图默认关闭，正常情况下不会触发。
- 领域门禁：代码保留，`REGULATIONS_DOMAIN_GATE_ENABLED=false` 直接关闭；纯结构化路由不经过门禁（无影响）。

### 6.7 最终回答节点

仍使用 `generate` 节点（保持 SSE 映射不变），统一处理三种结果组合：

| 场景 | 行为 |
|---|---|
| 有检索结果 + 有结构化 `ok` 结果 | context 前追加「结构化查询结果（权威事实）」，再拼检索片段；模型流式回答 |
| 有检索结果、无结构化结果 | 现有生成逻辑 |
| 无检索结果 + 结构化 `ok` | **模型润色结构化答案**（无开关，默认开）；无引用 |
| 无检索结果 + 结构化非 ok | 返回模板提示（候选/未找到/未解析/错误），不调模型 |
| 无检索结果 + 无结构化 | 现有「未检索到相关内容」 |

纯结构化润色 prompt 要点：

```
system: 你是制度问答助手。请基于结构化查询结果用简洁自然的中文回答；数字/清单必须与结果一致，不得编造，不要输出引用编号。
        分类计数与示例的归属必须保持结构化结果原样：不得把某分类的示例改挂到另一分类下。
user: 问题: {query}
结构化结果:
{structured_answer}
回答:
```

- 模型调用失败时：纯结构化回退为模板答案；检索场景沿用现有错误处理。
- 混合场景的结构化结果未命中时：不追加，不输出候选提示。
- 引用仍只来自 `retrieved_docs`；结构化结果不产生 citation。
- `structured_intent` 写入规则见 6.3；`resolve_result_type` 现有逻辑即可让结构化场景归 normal，避免空答/知识缺口污染。

### 6.8 流式兼容

- `intent_router`、`structured_prepare` 的 LLM 流不会被透传（`_map_event_to_sse` 只放行 `langgraph_node == "generate"`）。
- 纯结构化润色发生在 generate 节点，正常流式输出。
- 不新增 SSE 事件类型；`structured_prepare` 期间由现有 15s 心跳保活。
- 可选增强（非本期必做）：为 `structured_prepare` 增加 stage label「正在读取文档结构…」。

## 7. 配置项

### 7.1 代码内置常量（暂不通过环境变量暴露）

| 参数 | 默认 | 说明 |
|---|---|---|
| `STRUCTURED_INTENT_ROUTER_ENABLED` | `True` | 关闭则回退关键词+LLM 复核（回滚需改代码） |
| `STRUCTURED_ROUTER_TIMEOUT_SECONDS` | `5` | 路由 LLM 超时 |
| `STRUCTURED_ROUTER_MIN_CONFIDENCE` | `0.6` | 低于则按 retrieval |
| `STRUCTURED_DOC_LLM_SELECT_ENABLED` | `True` | 文档歧义时是否用 LLM 选择 |
| `STRUCTURED_DOC_LLM_TOP_K` | `30` | 送模型的候选数 |
| `STRUCTURED_DOC_LLM_TIMEOUT_SECONDS` | `5` | 文档选择超时 |
| `STRUCTURED_DOC_SUFFIX_LEN` | `10` | 末 N 字检索变体长度 |

Query 理解细项同样使用代码常量：

| 参数 | 默认 | 说明 |
|---|---|---|
| `REGULATIONS_QUERY_REWRITE_HYDE_ENABLED` | `True` | HyDE 假设性答案检索 |
| `REGULATIONS_QUERY_REWRITE_STEPBACK_ENABLED` | `True` | Step-back 抽象问题检索 |
| `REGULATIONS_QUERY_REWRITE_LLM_CLASSIFY_ENABLED` | `True` | 规则判为 simple 时的 LLM 细分 |
| `REGULATIONS_QUERY_REWRITE_BUSINESS_CLASSIFY_ENABLED` | `False` | 业务意图开启时的 LLM 业务分类 |
| `REGULATIONS_QUERY_REWRITE_BUSINESS_INTENTS_ENABLED` | `False` | 业务意图分析 + 业务改写 + 澄清门 |

### 7.2 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `REGULATIONS_QUERY_UNDERSTANDING_ENABLED` | `true`（改为默认开） | 检索理解总开关 |
| `REGULATIONS_DOMAIN_GATE_ENABLED` | `false`（保持） | 领域拒答关闭，代码保留 |
| `STRUCTURED_INTENT_LLM_FALLBACK` | 保留 | 仅回滚模式/旧路径使用 |

现有 `REGULATIONS_ENUM_LIST_LIMIT`、`REGULATIONS_ENUM_SUMMARY_EXAMPLES` 不变。`.env.example` 与 helm 仅保留理解总开关，不暴露 7.1 的参数。

## 8. 失败与降级矩阵

| 场景 | 行为 |
|---|---|
| 路由 LLM 超时/异常/非法 JSON | 关键词应急判定；无命中 → retrieval |
| 路由 confidence 低 | retrieval |
| 纯 structure，status=ok | 模型润色后返回 |
| 纯 structure，status=ambiguous/not_found/no_outline/error | 模板提示，不调模型；写 `structured_intent` |
| 混合路由，status≠ok | 丢弃结构化结果，不输出候选提示；由 RAG 回答 |
| 纯结构化润色模型失败 | 回退模板答案 |
| 文档选择 LLM 超时/非法 doc_id | 回退确定性 top3 候选 |
| KB 调用失败 | 纯结构化返回友好错误；混合路由交由 RAG |
| 检索为空 + 结构化 ok | 模型润色结构化答案 |
| 检索为空 + 无结构化 | 现有「未检索到相关内容」 |

## 9. 可观测性

- Langfuse metadata/日志新增：`routes`、`router_confidence`、`router_fallback`、`doc_select_used`、`doc_id`、`structured_kind`、各阶段耗时。
- 日志示例：`[structured-route] routes=['structure','retrieval'] confidence=0.92 fallback=False`。
- 关注理解流水线开启后的 LLM 调用次数与首 token 延迟。

## 10. 测试计划（TDD）

1. 路由解析：多意图、非法 JSON、未知 route、低置信、超时 → 预期 routes。
2. 路由执行范围：`enable_query_understanding=False` 时路由仍执行；`STRUCTURED_INTENT_ROUTER_ENABLED=false` 回退关键词。
3. 图路由（mock LLM/KB）：retrieval / structure / enumerate / structure+retrieval / enumerate+retrieval / 低置信 / 路由失败。
4. 结构化状态：ok / no_outline / ambiguous / not_found / error 的 `structured_intent` 写入与混合路由丢弃行为。
5. 文档匹配：
   - 截图 fixture（真实文件名）→ 目标唯一命中；
   - search 变体：完整名 0 条 → 末 10 字命中；
   - 弱结果触发全量扫描；
   - LLM 选择：命中/非法/超时；确定性唯一时不调用 LLM。
6. 回答合成：
   - 纯结构化 ok → generate 调模型并流式输出；模型异常回退模板；
   - 混合 → prompt 同时包含结构化事实与检索片段；
   - 混合结构化失败 → 不出现候选提示；
   - 检索为空 + 结构化 ok → 直接润色输出。
7. 理解开启：纯检索/混合路由执行 `understand_query`（改写/HyDE/对比），纯结构化不执行。
8. 结果类型：纯结构化 normal；混合且检索空 + 结构化 ok normal；纯检索空仍 empty。
9. 回归：现有 regulations 用例全绿；本地 6183 用「银保监会…办法」同款文档端到端验证。
10. 流式：路由/结构化准备的 LLM chunk 不出现在 SSE；generate 输出照旧。

## 11. 实施拆分建议

1. 配置 + 状态 + 独立 `intent_router` 节点 + 图路由（保留关键词回滚开关）。
2. structure 多路召回 + 去噪匹配 + 全量兜底。
3. LLM 文档选择节点（top30）。
4. `structured_prepare` + generate 合成（含纯结构化润色、失败回退）。
5. 开启理解默认值、移除工具 `enable_query_understanding=False`；确认拒答仍关闭。
6. 测试与本地端到端，回归后按开关灰度。

## 12. 留给 builder 的决定

- 路由/文档选择/润色 prompt 的最终措辞与 few-shot 数量；
- 是否对路由结果做短期缓存（同问题重复调用）；
- 置信度阈值与 top-K 的线上调优；
- 是否增加 structured stage 前端文案；
- 枚举路由是否使用 `topic` hint 替代现有残留主题提取。
