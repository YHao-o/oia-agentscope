# SSE 事件分层映射（旁白 / 正文 / 过程 / 数据 / 控制）

> 目的：现有 `/chat` SSE 事件由 agentscope 原生事件、编排层业务事件、会话层事件三部分拼成，命名风格与语义层级不统一。本文给出完整 type 清单、分层（lane）映射、前端渲染建议与改造步骤，供前后端评审。
>
> 代码依据：`app/orchestrator/base.py`、`app/services/orchestrator_service.py`、`app/services/chat_service.py`、`app/utils/event_serialization.py`、`app/services/upload_context_provider.py`。

## 一、现状与问题

事件产生链路：

```
Agent 执行
  └─ agentscope 事件（TEXT_BLOCK_DELTA / TOOL_CALL_* / …）
       └─ serialize_agent_event(event)  # 仅 model_dump_json
            └─ orchestrator 原样 yield "data: {...}\n\n"
                 └─ chat_service 白名单特殊处理，其余原样透传
                      └─ /chat SSE → 前端
```

具体问题：

1. **三种命名风格并存**：agentscope 原生全大写（`TEXT_BLOCK_DELTA`）、业务事件小写下划线（`summary`、`files_generated`）、组件事件又是大写（`CUSTOM_COMPONENT`）。
2. **没有层次概念**：思考、工具参数、工具原始输出、正文、组件处于同一级，前端无法"只渲染正文"。
3. **工具结果重复**：`TOOL_RESULT_TEXT_DELTA` 中的组件 JSON 既被原样透传，又被提取为 `CUSTOM_COMPONENT`，前端收到两份。
4. **旁白不可丢弃**：前端要隐藏旁白，必须维护很长的 type 排除表，漏一个就串味。

## 二、当前 type 全景

### 2.1 agentscope 原生事件（大写，原样透传）

| type | 语义 | 关键字段 |
|---|---|---|
| `TEXT_BLOCK_START` / `TEXT_BLOCK_DELTA` / `TEXT_BLOCK_END` | 正文流式片段 | `delta`（DELTA） |
| `THINKING_BLOCK_START` / `THINKING_BLOCK_DELTA` / `THINKING_BLOCK_END` | 思考过程（旁白） | `delta`（DELTA） |
| `TOOL_CALL_START` / `TOOL_CALL_END` | 工具调用开始/结束（含参数） | 工具名与参数 |
| `TOOL_RESULT_TEXT_DELTA` / `TOOL_RESULT_END` | 工具原始输出（bash、JSON、报错栈） | `delta`（DELTA） |
| `MODEL_CALL_START` / `MODEL_CALL_END` | 模型调用边界（TTFT/token 统计用） | `input_tokens` / `output_tokens`（END） |

> 其余 agentscope 事件按同一机制原样透传，前端未知 type 应默认归入 `process` 并忽略。

### 2.2 编排层事件（小写）

| type | 语义 | 关键字段 |
|---|---|---|
| `orchestration_start` | 编排开始 | `mode` |
| `intent_step` | 意图识别/编排阶段进度 | `phase`、`status` |
| `intents_recognized` | 意图识别结果 | 意图列表 |
| `query_rewritten` | 问题改写结果 | 改写后 query |
| `summary` | 本轮最终正文汇总 | `content` |
| `react_final` | ReAct 终止结论（兜底正文） | `conclusion` |
| `pipeline_intercept` | 链路拦截（内嵌原始错误文本） | `message` |
| `bocha_sum` | 联网搜索来源列表（已合并去重） | `bocha_sum` |
| `policy_qa_citations` | 制度问答引用 | `citations` |
| `error` | 编排错误（原文只进日志，前端收友好文案） | `message` |
| `input_llm_403` | 输入围栏命中 | 无 |

### 2.3 会话层事件（小写）

| type | 语义 | 关键字段 |
|---|---|---|
| `files_generated` | 本轮产物列表（空列表也发，用于绑定点赞点踩） | `files`、`message_pair_id` |
| `recommended_questions` | 推荐追问 | `questions` |
| `trace_ready` | 链路追踪就绪 | `trace_id` |
| `user_abort` | 本轮中断（用户停止 / 系统原因 / 内部异常） | `session_id`、`reason`、`message` |
| `message_replace` | 敏感拦截后替换消息正文 | 由 `build_message_replace_event` 构造 |

### 2.4 组件事件（大写）

| type | 语义 | 关键字段 |
|---|---|---|
| `CUSTOM_COMPONENT` | 图表/卡片等可视化组件（正文） | `component` |
| `FEEDBACK_COMPONENT` | 交互反馈卡片（正文） | `component` |

### 2.5 非 JSON 帧

| 帧 | 说明 |
|---|---|
| `: ping\n\n` | 心跳注释行，SSE 客户端自动忽略，不产生事件 |

## 三、lane 分层映射

统一在 `chat_service` 透传处为每个 payload 补 `lane` 与 `seq`（单调递增，保证旁白与正文的穿插顺序），`type` 保持不变。

| lane | 含义 | 包含 type |
|---|---|---|
| `content` | 正文，主区域渲染 | `TEXT_BLOCK_DELTA`、`TEXT_BLOCK_START/END`、`CUSTOM_COMPONENT`、`FEEDBACK_COMPONENT`、`bocha_sum`、`policy_qa_citations` |
| `narration` | 旁白，折叠展示 | `THINKING_BLOCK_START/DELTA/END`、`tool_narration`（TOOL_* 已改写，见下）、`text_narration_reclassify`（工具调用轮次的过程文本改判通知，见下） |
| `process` | 过程，进度/工具细节 | `MODEL_CALL_*`、`orchestration_start`、`intent_step`、`intents_recognized`、`query_rewritten` |
| `result` | 结果校正 | `summary`、`react_final` |
| `data` | 附属数据 UI | `files_generated`、`recommended_questions`、`trace_ready` |
| `control` | 状态机 | `error`、`user_abort`、`input_llm_403`、`pipeline_intercept`、`message_replace` |

### 已落地：tool_narration

`chat_service` 透传处已把 agentscope 的 `TOOL_*` 事件（TOOL_CALL_START/END、TOOL_RESULT_TEXT_DELTA/END 及一切 `TOOL_` 前缀）统一改写为：

```json
{"type": "tool_narration", "narration_type": "TOOL_CALL_START", ...原始字段}
```

- 前端凭 `type=tool_narration` 折叠渲染工具调用旁白，`narration_type` 保留原始细分
- 这些事件**不进** `content_parts`（落库只有 text / custom_component / feedback_component）
- 可视组件例外：`TOOL_RESULT_TEXT_DELTA` 中的组件仍由后端提取为 `CUSTOM_COMPONENT` / `FEEDBACK_COMPONENT` 照常作为正文下发（提取判断用改写前的原始 type，不受影响）
- `bocha_sum` 走独立分支原样透传；`MODEL_CALL_*`（TTFT 依赖）与 `TEXT_BLOCK_DELTA` / `THINKING_BLOCK_*` 不在改写范围

### 已落地：文本级旁白后置改判

`TEXT_BLOCK_*` **照常逐 token 流式下发**（不缓冲、不延迟），后端同时按 `reply_id` 记账块文本。`MODEL_CALL_END` 时判定：本轮若发生工具调用，补发一条 `text_narration_reclassify`（含 `reply_id`、`blocks: [{block_id, content}]`），前端把已渲染的对应 block 挪进折叠区（或原地折叠降级）；无工具调用的文本不补发、保持正文。后端同步把已降级块从 `content_parts` 剔除（text part 打 `_bk` 内部标记，落库前剥离）。`summary` 同步精确剔除已降级文本，但保留 summary 比正文流多出的答案内容。正文首字恢复逐 token 直推；代价是前端需处理"已渲染内容改判搬家"。中断轮未判定块保持正文（用户已见状态，保守不回退）。

### 已落地：工具 description 参数

全部宿主工具的 schema 均带 `description` 可选参数（沙箱桥接 6 件套、图表渲染 7 个、Markdown 导出 4 个、格式转换 7 个、上传读取 3 个、历史文件 2 个、搜索 1 个、问答 1 个、反馈 1 个、图生成 1 个；例外：`render_confirm_action` 组件自带 `description` 操作说明字段为避免同名截走而跳过；MCP 动态工具无法加参，提示词已用"若该工具提供此参数"兜底）。模型用它写一句话过程说明（≤10 字）。**后端在 `tool_narration`（`narration_type=TOOL_CALL_END`）事件上代前端完成提取与合成**：模型写了 description 用之，未写则按已知字段合成（Bash 取命令首行、Read/Write/Edit 取文件名、Glob/Grep 取 pattern、技能加载取技能名、query 取前缀），前端直接读事件 `description` 字段、无需自行累积解析入参；agentscope 内置 skill 工具与 MCP 工具（加不了参数）也由此获得可读标题。系统提示词已约束"过程说明只写 description、不超过 10 字，正文不复述；步骤间过渡文字不超过 10 字"。

规则：

1. 未知 type 一律归 `process`，前端静默忽略。
2. `bocha_sum` 与 `policy_qa_citations` 属于正文的附注（引用角标/来源列表），归 `content` 但与正文增量分开渲染。
3. `summary` 归 `result`：它是最终全文，与流式正文重复，前端通常只用它做校正或落库，不重复渲染。

## 四、旁白与正文的边界

### 4.1 正文

- `TEXT_BLOCK_DELTA`：模型面向用户的文字增量。
- `CUSTOM_COMPONENT` / `FEEDBACK_COMPONENT`：图表、卡片等可视化组件，是正文的可视部分，占据正文流中的位置。
- `bocha_sum` / `policy_qa_citations`：不占正文文字位，作为角标与来源列表挂在正文旁。

### 4.2 旁白

- `THINKING_BLOCK_*`：模型思考过程，默认折叠。
- `TOOL_CALL_*`、`TOOL_RESULT_*`：工具名、入参、原始输出（含 JSON、bash 输出、报错堆栈），默认折叠为过程日志。
- `MODEL_CALL_*`、`intent_step`、`orchestration_start`、`intents_recognized`、`query_rewritten`：进度信息，建议以状态条呈现，不进入消息正文。

### 4.3 图表类工具的特殊处理

现状：图表工具的返回值文本里内嵌组件 JSON，`TOOL_RESULT_TEXT_DELTA` 会被原样透传，同时后端又提取出 `CUSTOM_COMPONENT`，导致前端可能同时收到「一段 JSON 文本」和「一个组件」。

建议：

1. `TOOL_RESULT_TEXT_DELTA` 中的组件 JSON 片段**不再原样透传**（或标记 `lane=process` 且 `hidden=true`），组件只通过 `CUSTOM_COMPONENT` / `FEEDBACK_COMPONENT` 下发。
2. 若某些工具需要给正文补一句可读摘要（如「已导出 12 张图片」），由工具结果携带结构化 `display` 字段，后端转成 `lane=content` 的 `tool_summary` 事件，而不是让前端从原始文本里猜。
3. 未带 `display` 的工具结果统一视为过程信息，只进旁白。

## 五、前端渲染建议

| lane | 渲染位置 | 交互 |
|---|---|---|
| `content` | 消息主区域，按 `seq` 与组件穿插 | 流式追加；组件占位后异步渲染 |
| `narration` | 正文上方的「思考中」折叠块 | 默认折叠，生成中可展开 |
| `process` | 底部进度/工具日志折叠区 | 默认折叠，展示工具名与耗时 |
| `result` | 不直接渲染 | 用于校正正文、落库回放 |
| `data` | 消息附属区（文件卡片、推荐问题、trace 入口） | 独立组件 |
| `control` | 全局状态机 | 错误/中断提示、禁止继续输出 |

## 六、改造步骤（方案 A：补 lane，不改 type）

1. `chat_service` 新增 `_LANE_BY_TYPE` 映射与 `seq` 计数器（每轮重置）。
2. 在透传点统一改写 payload：`{"...原始字段", "lane": lane, "seq": n}`；白名单特殊处理的事件（`error`、`bocha_sum`、组件提取）同样补字段。
3. 组件 JSON 去重：`TOOL_RESULT_TEXT_DELTA` 透传前剔除已提取的组件 JSON 片段。
4. `content_parts` 落库逻辑不变（当前只存 text / custom_component / feedback_component），旁白与过程不入库；并行编排轮落库前按 reply_id 归组：各智能体正文按首次出现顺序聚拢、相邻 text 合并成一段，组件跟着所属智能体搬（实时 SSE 仍交错透传，前端不受影响）。
5. 前端按 `lane` 分流渲染，`type` 继续用于细分样式；未识别 `lane` 时回退旧逻辑。
6. 观察一个版本后，再评估是否执行方案 B（type 收敛为六类）。

## 七、风险与注意事项

| 风险 | 说明 | 对策 |
|---|---|---|
| 前端未知字段 | 多出的 `lane`/`seq` 不影响旧解析 | 前端可先忽略，渐进接入 |
| 事件顺序 | 旁白与正文交错，组件需按位置插入 | 依赖 `seq` 保序 |
| 工具结果去重 | 剔除组件 JSON 后，依赖原文的前端逻辑可能失效 | 保留一个版本开关，灰度切换 |
| 中断/错误轮 | `user_abort`、`error` 已在控制层，需保证收尾事件仍在最后 | 控制类事件不参与 `seq` 排序约束 |
| 落库一致性 | 旁白不入库，回放时看不到思考过程 | 属预期；如需回放需扩展 `content_parts` 结构 |
| 心跳帧 | `: ping` 不产生事件 | 前端无需处理 |
