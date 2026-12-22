# 后端工具与技能清单

> 范围：`cia-agentscope` 后端当前实际注册到 Agent Toolkit 的全部工具，以及工具/技能各自的来源。
> 代码入口：`app/services/workspace_assembler.py`（工具汇总）、`app/agents/registry.py`（按智能体过滤）。

## 一、来源划分

| 类别 | 来源 | 说明 |
|---|---|---|
| 工具实现 | 后端代码 `tools/*.py` | 35 个 `FunctionTool`，随镜像发布，不通过 mng 下发 |
| MCP 工具 | mng `agent_access[].mcpClientConfig` | 运行时按 `transport_url` / `authorization` 建 stateless HTTP MCP 客户端，工具清单由 MCP Server 决定 |
| 内置技能 | `config/skill_config.yml` + `./skills/*` | 技能说明（SKILL.md）与脚本，随镜像发布 |
| 外部技能 | mng `/api/intents` 的 `skills[].code` | mng 只下发 code，SKILL.md 目录须预置在 `EXTERNAL_SKILLS_DIR`，建沙箱时注入 `/workspace/skills/{code}/` |
| 智能体 / 意图 | `config/agent_config.yml`、`config/intent_config.yml` + mng `/api/intents` | 基础配置来自 YAML，外部意图来自 mng，登录时融合后写 Redis `user_config:{user_id}` |

要点：

- mng 只提供**元数据与绑定关系**（意图、智能体、技能 code、system_prompt、MCP 端点），不自带工具实现。
- `EXTERNAL_SKILLS_DIR` 未配置时，外部技能整体跳过，外部智能体仍可无工具运行。
- 会话阶段只读 Redis 缓存，不会实时请求 mng。

## 二、后端工具清单（35 个）

### 1. 沙箱基础操作（6 个）

与 agentscope 内置工具等价，适配 OpenSandbox。

| 工具名 | 说明 | 实现 |
|---|---|---|
| `Bash` | 沙箱内执行命令 | `app/services/opensandbox_tool_bridge.py` |
| `Read` | 读取文件 | 同上 |
| `Write` | 写入文件 | 同上 |
| `Edit` | 文本替换编辑 | 同上 |
| `Glob` | 文件匹配 | 同上 |
| `Grep` | 内容检索 | 同上 |

### 2. 图表与交互卡片（8 个）

实现：`tools/chart_tools.py`

| 工具名 | 说明 |
|---|---|
| `render_line_chart` | 折线图 |
| `render_bar_chart` | 柱状图 |
| `render_pie_chart` | 饼图 |
| `render_indicator_table` | 指标表格 |
| `render_metric_card` | 指标卡 |
| `render_generic_card` | 通用卡片 |
| `render_selectable_list` | 可选列表 |
| `render_confirm_action` | 确认操作 |

### 3. 业务工具（2 个）

| 工具名 | 说明 | 实现 | 注入条件 |
|---|---|---|---|
| `policy_qa` | 制度问答，知识库 ID 由用户权限映射 | `tools/policy_qa_tools.py` | `intent_config.yml` 的 `agent_bound_tools` 限定仅 `regulations_agent` 可用 |
| `render_feedback_card` | 二选一确认卡片，同轮暂停-恢复 | `tools/feedback_tools.py` | 全局；闭包注入 session_id |

### 4. Markdown 导出（4 个）

实现：`tools/md_export_tools.py`

| 工具名 | 说明 |
|---|---|
| `md_to_docx` | Markdown → Word |
| `md_to_pdf` | Markdown → PDF |
| `md_to_xlsx` | Markdown → Excel |
| `md_to_png` | Markdown → 长图 |

读写经沙箱 adapter，落盘走 `SandboxFileCheckpoint` 包装。

### 5. 上传文件读取（3 个）

实现：`tools/upload_reader_tools.py`

| 工具名 | 说明 | 注入条件 |
|---|---|---|
| `ReadDoc` | 读取 .doc 原件 | 全局 |
| `ReadXls` | 读取 .xls 原件 | 全局 |
| `RestoreUploadOriginal` | 恢复上传原件到 `uploads_raw/` | 存在 `upload_file_dao` 时 |

### 6. 历史文件（2 个）

实现：`tools/history_file_tools.py`

| 工具名 | 说明 | 注入条件 |
|---|---|---|
| `ListHistoryFiles` | 查询历史生成文件清单 | 存在 `session_service` 时 |
| `RestoreHistoryFile` | 恢复历史文件到工作区 | 同上 |

### 7. 联网搜索（1 个）

实现：`tools/bocha_search_tools.py`

| 工具名 | 说明 | 注入条件 |
|---|---|---|
| `bocha_web_search` | 博查搜索 + 来源编号 | `search_enabled=true` 且不在 `skill_blacklist` |

### 8. 图像生成（1 个）

实现：`tools/image_gen_tools.py`

| 工具名 | 说明 | 注入条件 |
|---|---|---|
| `generate_image` | 文生图 / 图生图，产物落盘工作区 | 不在 `skill_blacklist`（权限码 `image_gen`） |

### 9. 格式转换（7 个）

实现：`tools/format_convert_tools.py`，转换在宿主侧完成，输入经沙箱 `read_bytes`、结果经 `write_export` 落盘。

| 工具名 | 说明 |
|---|---|
| `pdf_to_docx` | PDF → Word（保版面） |
| `pdf_to_markdown` | PDF → Markdown（含图片） |
| `pdf_to_images` | PDF → 图片 |
| `extract_pdf_assets` | 导出 PDF 内嵌图片 |
| `docx_to_pdf` | Word → PDF（LibreOffice） |
| `xlsx_to_pdf` | Excel → PDF |
| `pptx_to_pdf` | PPT → PDF |

注入条件：不在 `skill_blacklist`（权限码 `format_convert`）。

## 三、工具可见性收口

工具是**全局注入后再按智能体过滤**，不是从 mng 拉取：

1. `workspace_assembler` 把全部工具塞进 `all_tools`。
2. `AgentRegistry._build_toolkit_for` 按 `AgentDefinition.skills` ∪ 请求级附加技能，筛选对应 skill loader；无绑定技能的智能体得到空 Toolkit（纯对话）。
3. `_filter_tools_for_agent` 再按 `intent_config.yml` 的 `agent_bound_tools` 收窄，未声明的工具保持全局可见。
4. `skill_blacklist` 对 `image_gen`、`format_convert`、`bocha_search` 三项**同时**收口「工具注入」与「技能显隐」，避免只隐藏技能但工具仍可调用的越权。

## 四、未接入的遗留代码

以下函数有定义但未注册为 `FunctionTool`，前端/模型均不可见：

| 名称 | 位置 | 说明 |
|---|---|---|
| `get_card_config` | `tools/card_config_tools.py` | 仅被同文件内部引用 |
| `get_custom_component_config` | `tools/card_config_tools.py` | 同上 |
| `load_skill_detail` | `tools/tool_constants.py` | 仅剩常量，技能加载已由 agentscope Toolkit 的 `skills_or_loaders` 承担 |

## 五、统计

| 分组 | 数量 |
|---|---|
| 沙箱基础操作 | 6 |
| 图表与交互卡片 | 8 |
| 业务工具 | 2 |
| Markdown 导出 | 4 |
| 上传文件读取 | 3 |
| 历史文件 | 2 |
| 联网搜索 | 1 |
| 图像生成 | 1 |
| 格式转换 | 7 |
| **合计** | **35** |

另：MCP 工具数量动态，取决于 mng 为对应智能体配置的 MCP Server。
