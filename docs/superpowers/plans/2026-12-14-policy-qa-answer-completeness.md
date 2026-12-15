# 制度问答回答完整性与结构化 Prompt Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 重写制度问答最终答案生成 prompt（`GENERATION_SYSTEM_PROMPT`），让回答像旧 Dify 版一样更完整、步骤更细、带章节层次，引用继续用 `{n}` 角标。

**Architecture:** 只改 `app/regulations/graph/prompts.py` 中一个模块级常量；该常量由 `qa_graph.py:516-519` 经 `ChatPromptTemplate.from_messages` 注入系统消息，Agent 层要求原样输出工具结果，因此改 prompt 直接改变用户可见答案。测试补充模板渲染与规则关键词断言。

**Tech Stack:** Python 3.13、LangChain `ChatPromptTemplate`、pytest（`pytest-asyncio`）。

**Spec:** `docs/superpowers/specs/2026-12-14-policy-qa-answer-completeness-design.md`

## Global Constraints

- 仅修改 `GENERATION_SYSTEM_PROMPT` 与测试文件；不改检索参数、模型配置、Agent 配置、引用渲染、`GENERATION_STRUCTURED_SYSTEM_PROMPT`。
- prompt 源码中引用标记字面量必须写作 `{{n}}`（经 `ChatPromptTemplate` 渲染后为 `{n}`）；单花括号会让模板把 `n` 当变量，运行时报 `KeyError: 'n'`。
- 拒答句保留 `根据现有资料无法回答`（含 `无法回答`，`app/regulations/services/langfuse_meta.py:11` 的 `_EMPTY_MARKERS` 依赖它判定空应答）。
- 现有测试 `tests/test_regulations_structured_graph.py:172-178` 断言的关键词（`权威事实`、`改动`、`示例`、`分类`、`{n}`）必须继续存在。
- 新 prompt 文案以 spec 中"设计：新生成 Prompt"代码块为唯一准绳，逐字一致。

## Review Focus

- 混合路由（结构化 + 检索）下，权威事实块有答案但检索片段弱时可能误拒答——prompt 已把"依据判断"改为权威事实块优先，测试用关键词钉住该规则，真实模型行为需测试环境验证。
- Agent 层可能改写工具结果或换用自己的拒答措辞——`config/agent_config.yml` 的 `regulations_agent` 里存在措辞并存的旧指令，测试环境需核对最终输出未被改写。
- 简单事实问题仍被强行附加"要点回顾"——prompt 已把结尾总结限定为流程/多阶段/多条款问题，需真实模型抽查。
- 回答变长触到模型默认输出上限被截断——生成 LLM 当前未传 `max_tokens`，测试环境需记录回答长度、耗时与是否截断。
- 检索上下文上限 10 个片段（Dify 约 20）导致"缺的章节根本没进上下文"——验证时记录片段覆盖的章节/文档数；若属于此情况，prompt 无法补出，转 spec 的方案 B。

---

### Task 1: 重写生成 Prompt 并补充模板渲染测试

**Files:**
- Modify: `app/regulations/graph/prompts.py:17-25`（`GENERATION_SYSTEM_PROMPT` 常量整体替换）
- Test: `tests/test_regulations_structured_graph.py`（在 `test_generation_system_prompt_has_structured_authority_rules` 之后新增 2 个用例）

**Interfaces:**
- Consumes: `app/regulations/graph/qa_graph.py:516-519` 用 `ChatPromptTemplate.from_messages([("system", GENERATION_SYSTEM_PROMPT), ("user", GENERATION_USER_TEMPLATE)])` 构造链，输入变量为 `context`、`query`（`qa_graph.py:525-530`）。
- Produces: `app.regulations.graph.prompts.GENERATION_SYSTEM_PROMPT: str` 模块常量（`qa_graph.py:31` 导入）；经模板渲染后，系统消息中正文引用标记为单花括号 `{n}`。

- [ ] **Step 1: 追加两个失败的测试**

在 `tests/test_regulations_structured_graph.py` 的 `test_generation_system_prompt_has_structured_authority_rules` 函数之后追加：

```python
def test_generation_prompt_renders_single_brace_citation():
    from langchain_core.prompts import ChatPromptTemplate
    from app.regulations.graph.prompts import (
        GENERATION_SYSTEM_PROMPT,
        GENERATION_USER_TEMPLATE,
    )
    # 源码必须写转义后的 {{n}}，否则模板会把 n 当成输入变量
    assert "{{n}}" in GENERATION_SYSTEM_PROMPT
    prompt = ChatPromptTemplate.from_messages([
        ("system", GENERATION_SYSTEM_PROMPT),
        ("user", GENERATION_USER_TEMPLATE),
    ])
    assert set(prompt.input_variables) == {"context", "query"}
    rendered = prompt.invoke({"context": "c", "query": "q"}).to_messages()
    system_text = rendered[0].content
    # 发给模型的是单花括号 {n}，模型按此输出，前端按 {n} 渲染角标
    assert "{n}" in system_text
    assert "{{n}}" not in system_text


def test_generation_prompt_requires_complete_sectioned_answer():
    from app.regulations.graph.prompts import GENERATION_SYSTEM_PROMPT
    for keyword in (
        "依据判断",
        "完整性优先",
        "章节与结构",
        "步骤与细节",
        "冲突处理",
        "Markdown 表格",
        "结尾总结",
        "根据现有资料无法回答",
    ):
        assert keyword in GENERATION_SYSTEM_PROMPT
    # 旧的收缩性规则必须移除
    assert "回答简洁" not in GENERATION_SYSTEM_PROMPT
    assert "只引用最相关的那一个" not in GENERATION_SYSTEM_PROMPT
```

- [ ] **Step 2: 运行测试确认按预期失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -k "generation_prompt" -v`

Expected: `test_generation_prompt_renders_single_brace_citation` PASS（旧 prompt 已使用 `{{n}}`，作为回归护栏）；`test_generation_prompt_requires_complete_sectioned_answer` FAIL（`assert '依据判断' in ...`）。

- [ ] **Step 3: 整体替换 `GENERATION_SYSTEM_PROMPT`**

将 `app/regulations/graph/prompts.py:17-25` 的旧常量（从 `GENERATION_SYSTEM_PROMPT = """你是制度问答助手。` 到 `- 回答简洁、结构清晰，使用 Markdown 格式。"""`）替换为以下内容，与 spec 逐字一致：

```python
GENERATION_SYSTEM_PROMPT = """你是制度问答助手。请严格基于以下参考资料回答用户问题。

规则：
- 依据判断：参考资料中若出现【结构化查询结果（权威事实）】块且其内容能回答问题，必须以它为依据作答；检索片段中与问题相关的内容同样必须使用。只有当权威事实块与检索片段都不足以回答时，才明确回答"根据现有资料无法回答"，不得从无关内容推断或编造。
- 完整性优先：在相关资料范围内，完整覆盖与问题有关的全部条款、阶段、环节和条件，不得只回答其中一部分；不同资料或片段分别涉及同一主题的不同方面时，合并成完整回答，而不是只取其中一个。
- 章节与结构：按内容层次分章节、分阶段作答；参考资料中带有"一、二、三""第X章""第X条"等原文标题或编号的，保留其层级与名称。使用 Markdown 标题和列表组织内容，层次清晰。
- 步骤与细节：涉及流程、办理、审批、操作的问题，按顺序写出具体步骤，并写明适用范围、前提条件、所需材料、时限、审批层级、例外情形和注意事项——资料中有才写，没有就不写。
- 冲突处理：若不同片段对同一事项的规定不一致（如新旧版本、不同适用范围或对象），分别写明各自内容并指出存在冲突，不要自行融合或二选一。
- 表格：资料中的表格（含 HTML 表格）统一用 Markdown 表格输出，不输出 HTML 标签。
- 结尾总结：涉及流程、多阶段或多条款的问题，资料支持时在结尾用一小段"整体流程"或"要点回顾"总结关键顺序或结论；简单事实问题直接作答即可。
- 篇幅：以把问题讲清楚为准，不刻意压缩；避免重复和与问题无关的内容。
- 引用规则：正文中用 {{n}} 序号标注引用来源（n 对应参考资料中的 [n] 编号），编号必须与资料编号严格一致，标注前逐条核对 {{n}} 对应的内容确实支撑了该句；只引用实际使用的资料，不要为了凑数输出所有编号。多个片段内容相同或同源时合并叙述，但不同章节、不同阶段的独立内容不得省略。
- 权威事实优先：若参考资料中出现【结构化查询结果（权威事实）】块，其中的数字、计数、列表等为权威事实，不得改动、补充或编造；分类计数与示例的归属必须保持原样，不得把某分类的示例改挂到另一分类。
- 该结构化块不是检索片段，不要为它标注 {{n}} 引用；引用编号只用于检索片段。
- 直接给出答案，不使用"根据您提供的文档"等前言；不加入与问题无关的内容凑篇幅。"""
```

- [ ] **Step 4: 运行测试确认全部通过**

Run: `.venv/Scripts/python.exe -m pytest tests/test_regulations_structured_graph.py -v`

Expected: 23 passed（21 个既有用例 + 2 个新增用例）。

- [ ] **Step 5: Commit**

```bash
git add app/regulations/graph/prompts.py tests/test_regulations_structured_graph.py
git commit -m "feat(regulations): 重写制度问答生成 prompt，提升回答完整性与结构化"
```

---

## 验证（人工，测试环境）

代码改动不涉及可本地运行的真实模型调用，合并前在测试环境用 2~3 个真实问题对比改动前后，至少包含「项目实施流程是什么」：

- 通过标准：相关阶段/条款完整覆盖、有章节层级与办理步骤、`{n}` 角标正常渲染、无编造。
- 同时记录：检索片段数及覆盖章节/文档数、回答长度、耗时、是否截断、Agent 是否原样输出工具结果。
- 若"缺的章节根本没进上下文"而非"模型没写"，转入 spec 中的方案 B。
