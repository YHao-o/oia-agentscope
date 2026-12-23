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
| `tool_narration` | 工具调用全过程（原 `TOOL_*` 统一改写） | `narration_type`、`tool_call_id`、`tool_call_name`(START 时)、`delta`(入参/结果碎片)、`state`(`success`等，RESULT_END 时) |
| `text_narration` | 模型过程文本（该模型调用内有工具调用的文本块） | `reply_id`、`content`（整块完整文本） |
| `THINKING_BLOCK_START/DELTA/END` | 思考流 | `block_id`、`delta` |

`tool_narration.narration_type` 取值与语义：

| narration_type | 前端展示建议 |
|---|---|
| `TOOL_CALL_START` | 展开一行工具条目（名称 + description） |
| `TOOL_CALL_DELTA` | 入参流式碎片，累积拼 JSON |
| `TOOL_CALL_END` | 入参完整，解析 `description` 字段 |
| `TOOL_RESULT_START` | 工具开始执行 |
| `TOOL_RESULT_TEXT_DELTA` | 结果文本碎片 |
| `TOOL_RESULT_END` | 结束（`state`） |

### content（正文）

| type | 说明 | 关键字段 |
|---|---|---|
| `TEXT_BLOCK_START/DELTA/END` | 正文增量。**注意：按模型调用缓冲，调用结束才批量下发**（见第五节） | `block_id`、`delta` |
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
│  ├─ TEXT_BLOCK_START/DELTA…/END        # 若本调用有工具调用 → text_narration
│  ├─ tool_narration(TOOL_CALL_*)        # 折叠
│  └─ MODEL_CALL_END                     # ← 文本在此刻判定并下发
│  …（ReAct 循环重复 N 次）
├─ TEXT_BLOCK_START/DELTA…/END           # 最后一次调用（无工具）= 正文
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

- `tool_narration`：按 `tool_call_id` 聚合。`TOOL_CALL_END` 时解析累积入参 JSON，取 `description`（模型写的一句话步骤说明，≤10 字）作为条目标题；未传时显示命令本身。工具原始输出（RESULT_DELTA）默认折叠。
- `text_narration`：整块完整文本，按需折叠展示或直接忽略。
- `THINKING_BLOCK_*`：思考流，默认折叠。

### 2. 正文渲染

- 正文 = 最后一次（无工具调用的）模型调用的 `TEXT_BLOCK_*` + `CUSTOM_COMPONENT`/`FEEDBACK_COMPONENT`（按发生顺序穿插）。
- 正文**不再逐 token 流出**：每个模型调用的文本在该调用结束时一次性下发。执行期间用户看到的进度全在旁白区（工具 description）。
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
| 新增 `text_narration` | 过程文本不再进正文；旧逻辑若忽略未知类型即安全 |
| 正文按模型调用缓冲 | `TEXT_BLOCK_DELTA` 批量到达，无逐 token 效果 |
| `summary` 已过滤旁白 | 与落库一致，直接采用即可 |
| `files_generated` 收窄 | 仅 `deliver_files` 申报且实际生成的文件；模型未申报时回退默认全量规则（与旧行为一致） |
| 工具入参新增 `description` | 沙箱 6 件套、图表、导出、转换、上传读取、历史文件、搜索、问答、反馈、图生成均支持；MCP 动态工具除外 |

> 事件分层完整分析见 [sse-event-lanes.md](file:///f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/.trae/documents/sse-event-lanes.md)。
