# SSE 事件字段结构（前端对接文档）

> 适用：`POST /chat` 流式接口。每条事件格式为 `data: {JSON}\n\n`，本文档描述 JSON 内的字段结构。
> 事件按六层分类：**control**（生命周期）/ **process**（过程）/ **narration**（旁白）/ **content**（正文）/ **result**（结果校正）/ **data**（附属数据）。

---

## 一、通用字段（agentscope 原生事件均携带）

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | string | 事件类型，见下文总表 |
| `id` | string | 事件唯一 ID（UUID） |
| `created_at` | string | ISO8601 时间戳（含时区） |
| `reply_id` | string | 本条回复 ID；同一回复的所有模型调用共享此 ID |
| `block_id` | string | 块级 ID（TEXT/THINKING/HINT 块内相同） |
| `metadata` | object | 透传元数据，一般 `{}` |

后端自产事件（session_ready、summary、files_generated 等）**只有 `type` 及各自的业务字段**，无 `id`/`created_at`。

---

## 二、事件总表

### control（生命周期，每轮固定出现）

| type | 触发时机 | 关键字段 |
|---|---|---|
| `session_ready` | 会话建立 | `session_id` |
| `trace_ready` | 追踪就绪 | `trace_id` |
| `query_rewritten` | 查询改写命中 | `original`、`rewritten` |
| `intent_step` | 意图识别/编排各阶段 | `phase`(`recognition`/`orchestration`)、`status`(`started`/`done`)、`message`、`intents`(done 时) |
| `intents_recognized` | 意图确定 | `intents: [{id, agent, query}]`、`relation` |
| `orchestration_start` | 编排启动 | `mode`(`direct`/`pipeline`/`parallel`/`sensitive_block`)、`agent_id`(direct) 或 `intent_count`(pipeline) |
| `task_start` / `task_end` | 子任务边界（pipeline/parallel） | — |
| `REPLY_START` | 智能体回复开始 | `session_id`、`name`(智能体显示名)、`role` |
| `REPLY_END` | 回复结束 | `session_id`、`finished_reason`(`completed`等)、`error`(null) |
| `user_abort` | 中断收尾（总是最后一条） | `session_id`、`reason`(`user`/`lease_lost`/`redis_failure`/`client_disconnect`/`internal_error`)、`message`（“用户已停止”或“会话异常中断，请重试”） |
| `error` | 编排层错误（已替换为友好文案） | `message` |

### narration（旁白，前端折叠/忽略，不进正文与落库）

| type | 说明 | 关键字段 |
|---|---|---|
| `tool_narration` | 工具调用全过程（原 `TOOL_*` 统一改写） | `narration_type`、`tool_call_id`、`tool_call_name`(START 时)、`delta`(入参/结果碎片)、`description`(**CALL_END 时后端代提取**，见下)、`state`(`success`等，RESULT_END 时)。**等待上传解析的伪工具也走完整四事件**（CALL_START→CALL_END→RESULT_START→RESULT_END），CALL_END 的 `description` 说明结果（完成/超时仍在解析/状态未知），RESULT_END 的 `state=success` 供前端停转圈 |
| `text_narration_reclassify` | 过程文本改判通知：该模型调用有工具调用，其文本块已按正文渲染的需挪进折叠区 | `reply_id`、`blocks: [{block_id, content}]` |
| `THINKING_BLOCK_START/DELTA/END` | 思考流 | `block_id`、`delta` |

`tool_narration.narration_type` 取值与语义：

| narration_type | 前端展示建议 |
|---|---|
| `TOOL_CALL_START` | 展开一行工具条目（工具名） |
| `TOOL_CALL_DELTA` | 入参流式碎片（后端已在累积，前端无需自拼） |
| `TOOL_CALL_END` | **直接读 `description` 字段作折叠条目标题**：后端已代为累积入参并提取——模型写了用它；未写则按已知字段合成（Bash 取命令首行、Read/Write/Edit 取文件名、Glob/Grep 取 pattern、技能加载取中文短标签（本用户 merged_skills 优先，含 mng 动态技能中文名；本地 skill_config.yml 兜底；均未命中回退英文 ID）、query 取前缀）；无可用信息时不带该字段，回退显示工具名 |
| `TOOL_RESULT_START` | 工具开始执行 |
| `TOOL_RESULT_TEXT_DELTA` | 结果文本碎片 |
| `TOOL_RESULT_END` | 结束（`state`） |

### content（正文）

| type | 说明 | 关键字段 |
|---|---|---|
| `TEXT_BLOCK_START/DELTA/END` | 正文增量，逐 token 流式下发；带 `block_id`，配合 `text_narration_reclassify` 做块级改判（见第五节） | `block_id`、`delta` |
| `CUSTOM_COMPONENT` | 图表/卡片组件 | `component`（`type`: `chart`/`selectable_list`/`volume_chart`…，其余为组件数据） |
| `FEEDBACK_COMPONENT` | 交互反馈卡片（会暂停等待用户操作） | `component`（`type`: `feedback_chart`…） |

### result（结果校正）

| type | 说明 | 关键字段 |
|---|---|---|
| `summary` | 本轮最终全文（**已过滤过程旁白**）。落库正文以此为准，建议以此校正流式渲染 | `content` |
| `message_replace` | 输出安全拦截，替换已渲染正文 | 见敏感服务结构 |
| `bocha_sum` | 搜索来源总表快照（每次出现新 `citation_id` 全量下发） | `bocha_sum: [{citation_id, name, url, snippet, summary, siteName, dateLastCrawled}]` |
| `policy_qa_citations` | 制度问答引用 | `citations` |

### data（附属数据）

| type | 说明 | 关键字段 |
|---|---|---|
| `files_generated` | 本轮交付文件（**仅申报且实际生成的文件**，见第五节） | `files: [{name, path, url, size, media_type, message_id, message_pair_id}]`、`message_pair_id` |
| `recommended_questions` | 推荐问题 | `questions: [string]` |
| `HINT_BLOCK` | 系统运行态提示 | `source`、`hint` |

---

## 三、典型事件时序（direct 模式）

```
session_ready
trace_ready
[query_rewritten]                        # 可选
intent_step(recognition started/done)
intents_recognized
intent_step(orchestration started)
orchestration_start(mode)
REPLY_START
├─ MODEL_CALL_START
│  ├─ THINKING_BLOCK_START/DELTA…/END    # 折叠
│  ├─ TEXT_BLOCK_START/DELTA…/END        # 照常逐 token 流式渲染
│  ├─ tool_narration(TOOL_CALL_*)        # 折叠
│  └─ MODEL_CALL_END                     # ← 若本调用有工具调用，
│                                          补发 text_narration_reclassify
│  …（ReAct 循环重复 N 次）
├─ TEXT_BLOCK_START/DELTA…/END           # 最后一次调用（无工具）= 正文，不补发
MODEL_CALL_END
CUSTOM_COMPONENT / FEEDBACK_COMPONENT    # 随工具结果穿插（如有）
REPLY_END
summary                                  # 已过滤旁白
recommended_questions
files_generated                          # 交付文件（如有）
（正常结束；异常/停止则：user_abort 最后一条）
```

---

## 四、前端处理要点

### 1. 旁白折叠区

- `tool_narration`：按 `tool_call_id` 聚合。**`TOOL_CALL_END` 时直接读事件自带的 `description` 字段**作为条目标题（后端已代为累积入参、提取模型描述、缺失时按已知字段合成，前端无需再解析入参 JSON）；事件未带该字段时回退显示工具名。工具原始输出（RESULT_DELTA）默认折叠。
- `text_narration_reclassify`：把 `blocks` 里列出的 `block_id` 对应的**已渲染正文块**挪进折叠区（建议原地折叠降级、保留位置，避免视觉跳动；`content` 为该块完整文本，可直接作折叠区内容）。未收到过对应块或无法定位时静默忽略。
- `THINKING_BLOCK_*`：思考流，默认折叠。

### 2. 正文渲染

- 正文照常**逐 token 流式渲染**；须维护 `block_id` → DOM 节点映射以支持改判搬移。
- 过程文本会先以正文形式出现、该轮 `MODEL_CALL_END` 后被改判挪走——这是"逐 token 直推 + 块级改判"的固有表现；无工具调用的最终轮文本不会被改判。
- `summary` 到达后建议以其为准覆盖流式渲染（已剔除旁白，与落库一致）。

### 3. 文件

- `files_generated.files[].url`：持久化地址 `/persist-files/{session_id}/{path}`（沙箱直读回退 `/files/{session_id}/{path}`）。
- 依赖 `message_pair_id` 绑定该轮消息（点赞/点踩）。
- 中断轮也会收到一条 `files_generated`（`files: []`，仅绑定用）。

### 4. 引用

- `bocha_sum` 是覆盖式全量快照（citation_id 只增不减），每次到达整体替换本地列表即可；正文 `{n}` 角标 n = `citation_id`。

### 5. 中断收尾

- `user_abort.reason` 区分用户停止与系统异常；`message` 已给好展示文案。
- 中断前已判定的正文（缓冲中文本）会先于 `user_abort` 补发，不丢已见内容。

---

## 五、近期行为变更（对接前必读）

| 变更 | 影响 |
|---|---|
| `TOOL_*` → `tool_narration` | 前端判断从 `type === "TOOL_CALL_START"` 改为 `type === "tool_narration" && narration_type === "TOOL_CALL_START"`；工具进度、“等待文件解析”卡片同理 |
| 新增 `text_narration_reclassify` | 过程文本改判通知：收到后把对应 `block_id` 的已渲染正文块挪进折叠区；未实现时忽略该事件则过程文本留在正文（降级为旧行为，不报错） |
| 正文逐 token 直推（恢复流式） | `TEXT_BLOCK_DELTA` 逐条到达；需维护 `block_id` → DOM 映射以支持改判搬移 |
| `summary` 已过滤旁白 | 与落库一致，直接采用即可 |
| `files_generated` 收窄 | 仅 `deliver_files` 申报且实际生成的文件；模型未申报时回退默认全量规则（与旧行为一致） |
| 工具入参新增 `description` | 沙箱 6 件套、图表、导出、转换、上传读取、历史文件、搜索、问答、反馈、图生成均支持；MCP 动态工具除外 |
| `TOOL_CALL_END` 自带 `description` | 后端代提取/合成（模型描述优先，缺失按命令/文件名/中文技能标签合成——本地技能取 skill_config.yml，mng 动态技能取本用户 merged_skills 的中文名），前端不再需要自己累积解析入参；agentscope 内置 skill 工具、MCP 工具也由此获得可读标题 |

> 事件分层完整分析见 [sse-event-lanes.md](file:///f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/.trae/documents/sse-event-lanes.md)。
