# 制度问答工具化对齐 + 领域门禁开关 — 设计

日期：2026-11-30
分支：feat/dev-wsb
状态：已批准
方案：A（工具化纯检索配置）

> 决策记录（2026-11-30）：采用环境变量控制，**不改工具调用代码**。门禁开关默认
> `true` 保持现状，生产通过 env（及 helm values）设为 `false` 后重启生效。唯一的一次性
> 代码改动是引入 `REGULATIONS_DOMAIN_GATE_ENABLED` 常量并接入 `qa_graph.understand_node`。
>
> 后续（2026-11-30）：按“直接按工具化配置”要求，chart 默认 `values.yaml` 也设为工具化
> （`domainGateEnabled=false`、`rerankTopKOverride=10`、`query.understandingEnabled=false`），
> `.env.example` 同步；代码在 env 未设置时仍默认 `true`。

## 背景与意图

制度问答已合并进综合智能应用，并以 `policy_qa` 工具被宿主智能体调用。当前调用链：

1. 宿主 `QueryRewriter` 结合会话历史把输入改写成独立问题；
2. `IntentRecognizer` 按 `config/intent_config.yml` 判意图（“制度问答”意图已限定
   公司内部规章，不含通用法规/外部政策）；
3. `regulations_agent`（`config/agent_config.yml:38-53`）决定是否调用工具；
4. `tools/policy_qa_tools.py:177` 的 `policy_qa(question)` 按用户权限 + 前端所选
   知识库解析 `kb_ids`，进程内调用 `PolicyQAService.run_general_qa`（调用点 :247）；
5. `run_general_qa` 无状态，`history=[]`（`app/regulations/services/policy_qa_service.py:118`）；
6. 工具返回“【制度问答回答】…”，`config/agent_config.yml:49-53` 要求**直接输出、不得
   改写**，并保留 `{n}` 引用标记。

问题在于工具内部又做了一遍宿主已经做过的事：

- **领域门禁**（`app/regulations/graph/qa_graph.py:106-127`）：只在
  `if not state.get("history")` 时判断。但工具无状态、`history` 永远为空，所以每次工具
  调用都被当作“首轮”重新判域；判为出域就 `refuse`，只调一次 LLM 生成引导语，不进检索。
  “什么是架构委”被拒答即此路径。
- **Query 理解**（`qa_graph.py:141-179`）：分类 + LLM 改写 + HyDE + Step-back。工具
  调用没传 `enable_query_understanding`，吃服务默认 `True`
  （`policy_qa_service.py:87`）；而对外 HTTP 接口请求默认是 `False`
  （`app/regulations/schemas.py:46-48`）。工具路径反而比 API 默认更重，且与宿主改写叠加。
- 工具无 history，`_legacy_rewrite` 在无历史时直接返回原 query，不产生 LLM 调用。

目标：让制度问答作为工具时退化为“检索 → 基于资料生成”的纯 RAG 原语——不二次拒答、
不二次改写；意图判断、领域判断、上下文改写交给宿主。

## 目标 / 非目标

目标：
- 新增 `REGULATIONS_DOMAIN_GATE_ENABLED`（代码默认 true，保持其他环境行为不变）。
- 生产部署设置：
  - `REGULATIONS_DOMAIN_GATE_ENABLED=false`
  - `REGULATIONS_QUERY_UNDERSTANDING_ENABLED=false`
  - `REGULATIONS_RERANK_TOP_K_OVERRIDE=10`（原诉求 top5→10）
- 改动落在配置与 Helm chart 上，不改工具调用代码。

非目标：
- 不删除 `refuse_node` / 领域门禁代码（保留开关能力）。
- 不修改 `tools/policy_qa_tools.py`、agent 提示词、知识库选择逻辑。
- 不修改领域判定 prompt、业务意图代码、大盘聚合、检索/生成/引用逻辑。
- 不改 `REGULATIONS_TOP_K_OVERRIDE`（保持 20 候选池）。

## 约束与已知影响

- 门禁位于 `enable_query_understanding`（:131）与 `REGULATIONS_QUERY_UNDERSTANDING_ENABLED`
  （:141）判断之前，必须单独加开关。
- env 判断在 per-request 开关之后：`QUERY_UNDERSTANDING_ENABLED=false` 时，即使请求传
  `enable_query_understanding=true` 也走 legacy 透传。当前前端未使用该参数，HTTP 接口
  默认也是 false，影响可接受；若未来独立 API 需要理解能力，再改为在工具调用处显式传 False。
- agent 提示词要求工具结果原样输出，因此“未检索到相关内容，无法回答。”会直接呈现给
  用户——这是检索结果，不是领域拒答；两者语义不同。
- 工具最新支持前端所选知识库过滤（`knowledge_bases`，:177-234），本设计不改变该逻辑。

## 方案

A. 环境变量组合（已选）：
`DOMAIN_GATE=false` + `QUERY_UNDERSTANDING=false` + `RERANK_TOP_K=10`。

考虑过但放弃：
- B. 只关门禁、保留 HyDE/Step-back：召回更强，但工具内多 2–6 次 LLM 调用、二次改写，
  与宿主叠加，延迟和不确定性高。
- C. 关门禁 + 保留改写但关 LLM 分类：仍是中间态，收益不明显。

## 改动点

1. `app/regulations/config.py`
   - 新增：
     `REGULATIONS_DOMAIN_GATE_ENABLED = os.getenv("REGULATIONS_DOMAIN_GATE_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")`
   - 注释：首轮出域拒答总开关；false 时所有问题一律进入理解/检索。

2. `app/regulations/graph/qa_graph.py`
   - import 增加该常量。
   - `if not state.get("history"):` → `if REGULATIONS_DOMAIN_GATE_ENABLED and not state.get("history"):`

3. Helm chart（k8s 部署入口）
   - `charts/cia-agentscope/values.yaml`（`api.regulations` 段，:172-188）：
     新增 `domainGateEnabled: true`（chart 默认保持现状）。
   - `charts/cia-agentscope/templates/config.tpl`（制度问答段，:198-211）：
     新增 `REGULATIONS_DOMAIN_GATE_ENABLED: {{ .Values.api.regulations.domainGateEnabled | quote }}`。
   - `charts/cia-agentscope/values-prod.yaml`：新增生产覆盖
     ```yaml
     api:
       regulations:
         domainGateEnabled: false
         rerankTopKOverride: 10
         query:
           understandingEnabled: false
     ```
   - `values.schema.json` 只校验顶层键，新增子键无需改。

4. `.env.example`（本地 compose / 参考，:92-100）
   - 新增 `REGULATIONS_DOMAIN_GATE_ENABLED=true` 并注释“工具化部署建议 false”。
   - 其余默认值保持不变。

5. 测试（新增 `tests/test_regulations_domain_gate.py`）
   - 开关 false + `enable_query_understanding=false`：`understand_node` 不调
     `check_domain`、不产生 `refuse`，返回原 query 作为检索 query。
   - 开关 true + `check_domain` 返回 False：返回 `refuse: true`。
   - 验证 `REGULATIONS_QUERY_UNDERSTANDING_ENABLED=False` 时走 `_legacy_rewrite`
     透传（无 LLM 调用）。
   - monkeypatch 模块常量与 `check_domain`，不触外部服务。

## 部署方式

- k8s：`helm upgrade --install oia-agentscope charts/cia-agentscope -n oia -f values.yaml -f values-prod.yaml`；
  用 `helm template ... | grep REGULATIONS_` 确认两个开关与 top10 已渲染。
- 本地 compose：`.env` 设 `REGULATIONS_DOMAIN_GATE_ENABLED=false`、
  `REGULATIONS_QUERY_UNDERSTANDING_ENABLED=false`、`REGULATIONS_RERANK_TOP_K_OVERRIDE=10`。

## 风险

- 关闭理解后失去 HyDE/Step-back 多路召回，短/模糊问题召回可能下降；先用 top10 观察，
  不够再评估按请求打开理解。
- 出域问题会走检索 + 生成；无资料时输出“未检索到相关内容，无法回答。”，不会编造。
- 大盘中领域拒答 trace 不再产生，相关查询按实际检索/应答计入指标。

## 验证

- `pytest tests/test_regulations_domain_gate.py`
- 本地/预发按上述配置提问“什么是架构委”：日志应出现检索与生成，不再出现 `refuse`
  分支；`[query-understand]` 日志消失；返回结果或“未检索到相关内容”。
- 制度问题回归：回答与 `{n}` 引用正常，引用来源完整；`[policy-qa]` 日志可见 top_k=20、
  rerank_top_k=10。

## 交付

- 代码与 chart 改动在 `feat/dev-wsb` 分支。
- 本设计文档位于 `docs/superpowers/specs/`，与实现一并提交。
