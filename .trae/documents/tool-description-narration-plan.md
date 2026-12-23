# 工具 description 参数：过程旁白结构化方案

## Summary

给沙箱桥接工具与图像生成工具增加 `description` 参数，让模型把执行过程的步骤说明（"读取配置文件""生成钢铁侠配图"）写进工具调用的入参，前端从工具入参中提取渲染成折叠区的一行短语——替代目前在聊天正文里输出大段过程旁白的做法。同时用系统提示词约束"过程说明只写 description，正文不复述"。

## 方案评估：是不是最优解

基于真实 SSE 日志（2482 条事件）的证据：

- 正文 33 个文本块中 **31 块是过程旁白**（1424/1918 字，74%），只有最后 1 块是交付内容
- 工具调用 61 次全部成功配合提示词（`deliver_files` 无人引导也正确调用），说明**提示词约束在该模型上是有效的**

三个候选方案对比：

| 方案 | 改动量 | 机制保证 | 风险 |
|---|---|---|---|
| **A：description 参数** | 小（工具签名 + 提示词） | 无（靠提示词引导） | 模型可能仍写正文；但证据显示提示词有效性高 |
| B：延迟判定（服务端按 model call 边界把 text 块分类为旁白） | 大（改流式核心路径） | 有 | 首字延迟 2-5 秒；`summary`/`content` 含旁白需另动编排层；前端要处理已渲染内容搬家 |
| C：A+B 同时上 | 最大 | 双保险 | 过度设计 |

**结论：A 是当前最优解**——工业界标准做法（Trae / Claude Code / Cursor 均此路子）、改动集中在工具签名与提示词、不动流式核心路径、前端零后端依赖。B 留作兜底，触发条件：上线后重跑 PPT 类任务，若正文 text 块仍 >5 段过程旁白再评估 B。

## Proposed Changes

### 1. [opensandbox_tool_bridge.py](f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/app/services/opensandbox_tool_bridge.py)

6 个工具函数签名各加 `description: str = ""` 参数（Bash/Read/Write/Edit/Glob/Grep），docstring Args 段补充说明。以 Bash 为例：

```python
async def opensandbox_bash(command: str, description: str = "", timeout: int = 120000) -> ToolChunk:
    """Executes a bash command in the OpenSandbox sandbox and returns its output.

    Args:
        command: The bash command to execute.
        description: 一句话说明本条命令的目的（不超过 30 字），将展示给用户。
        timeout: Optional timeout in milliseconds (default: 120000).
    """
```

- agentscope `FunctionTool` 按函数签名自动生成参数 schema，模型即可传该字段（与现有 `timeout` 参数同机制，无需改 FunctionTool 包装）
- `description` 不参与任何执行逻辑（熔断 key、输出拼接均不引用），纯展示字段
- 其余 5 个工具同样模式

### 2. [image_gen_tools.py](f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/tools/image_gen_tools.py#L121-L126)

`generate_image` 加 `description: str = ""` 参数（日志中 9 次调用，均为过程步骤）。

### 3. [registry.py](f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/app/agents/registry.py#L452)

系统提示词在 `# 文件输出与修改` 前新增一段：

```
# 过程说明与正文分离

执行过程中的步骤说明（如"正在读取配置文件""开始生成配图"）一律写入工具调用的
description 参数（一句话、不超过 30 字，会展示给用户），不要在聊天正文中复述
操作过程或中间进展。聊天正文只保留：对用户问题的直接回应、阶段性结论、最终
交付说明；步骤之间没有需要告知用户的内容时，正文可以为空。
```

### 4. [sse-event-lanes.md](f:/系统默认/桌面/workspace/综合智能应用门户/cia-agentscope/.trae/documents/sse-event-lanes.md)

补充前端取 `description` 的方法：累积 `tool_narration` 的 `narration_type=TOOL_CALL_DELTA` 入参碎片，在 `TOOL_CALL_END` 时解析出 `description` 字段渲染；空则回退显示命令本身（现状不变）。

## Assumptions & Decisions

- **不改事件结构**：description 在工具入参里自然流经 `TOOL_CALL_DELTA`，后端不新增透传逻辑，前端累积入参即可提取
- **范围控制**：`deliver_files`（已有 `note` 参数且只在最后调一次）、图表渲染工具（是交付内容不是过程步骤）、格式转换工具不加；本轮只覆盖桥接 6 件套 + `generate_image`（覆盖日志中 60/61 次工具调用）
- **不做 B 方案**（延迟判定），设定可度量的回退触发条件
- 前端适配属协调项，不阻塞后端合入（模型不传 description 时一切照旧，纯增量参数）

## Verification

1. `py_compile` 全部改动文件
2. 复查：6 个工具的 docstring Args、熔断 key 与 description 无耦合、`generate_image` 空参防御分支不受影响
3. 提示词 f-string 无花括号冲突（纯文本段落）
4. 容器内补跑：`pytest tests/test_upload_persist.py tests/test_upload_inject_and_bind.py -q`（确认无回归）
5. 上线后验证：重跑 PPT 生成任务，统计 `TEXT_BLOCK_*` 块数与正文字数，预期从 33 块/1918 字降到 ≤3 块（首次确认 + 交付总结）；观察 `TOOL_CALL_DELTA` 入参中出现 `description` 字段
