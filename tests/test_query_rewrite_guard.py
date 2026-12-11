"""查询改写保真护栏单测：守住用户粘贴的 SQL/代码等任务材料。"""
from unittest.mock import MagicMock

import pytest

from app.intent.rewriter import QueryRewriter, check_rewrite_faithfulness

# 无围栏的单行 SQL（贴近线上真实输入：整段 SQL 贴在一行里）
_SQL_ONE_LINE = (
    "SELECT T_STMT_F_INDEX_NAME, T_STMT_S_INDEX_NAME, T1.STAT_VOL_MONTH "
    "FROM T_APS_ITEM_CALIBER_INFO T LEFT JOIN T_APS_MONTH_BSR_WEB_MID T1 "
    "ON T.STMT_ID = T1.STMT_ID WHERE T.STMT_ID = 7 AND T1.CALIBER_CODE = 'BSR_MONTH_STMT'"
)

_HISTORY = [{"role": "user", "content": "上一轮内容"}]


def test_sql_collapsed_into_instruction_is_rejected():
    original = f"请分析这段SQL查询：\n{_SQL_ONE_LINE}"
    rewritten = "请分析这段SQL查询"
    assert check_rewrite_faithfulness(original, rewritten) in (
        "material-dropped",
        "content-shrunk",
    )


def test_fenced_code_block_dropped_is_rejected():
    original = "帮我优化这段代码：\n```sql\nSELECT 1 FROM DUAL\n```"
    assert check_rewrite_faithfulness(original, "帮我优化这段代码") == "code-block-dropped"


def test_sql_preserved_passes_guard():
    rewritten = f"请分析以下这段SQL查询：\n{_SQL_ONE_LINE}"
    assert check_rewrite_faithfulness(_SQL_ONE_LINE, rewritten) == ""


def test_long_chinese_sentence_is_not_material():
    """纯中文长句不是粘贴材料，允许改写重述，避免误杀正常提问。"""
    original = (
        "请帮我梳理一下数据治理专项检查工作开始之前，本部门需要提前准备的全部材料清单、"
        "相关注意事项、检查重点以及可能被问到的问题，并按优先级给出准备顺序和建议安排"
    )
    rewritten = (
        "请帮我系统梳理数据治理专项检查工作开始之前，本部门需要提前准备的全部材料清单、"
        "相关注意事项、检查重点以及可能被问到的问题，并按优先级给出准备顺序和建议安排"
    )
    assert check_rewrite_faithfulness(original, rewritten) == ""


def test_long_english_question_is_not_material():
    """纯英文长句提问同样不是材料，允许改写重述。"""
    original = (
        "Could you please review the deployment configuration file and "
        "point out any risky settings"
    )
    rewritten = "Please review the deployment config and flag risky settings"
    assert check_rewrite_faithfulness(original, rewritten) == ""


def test_single_digit_chinese_numeral_conversion_allowed():
    """Q3 → 第三季度 属于合法改写，不应判为丢数字。"""
    original = "Q3的销售数据帮我汇总一下，看看同比变化"
    rewritten = "2026年第三季度的销售数据汇总及同比变化分析"
    assert check_rewrite_faithfulness(original, rewritten) == ""


@pytest.mark.asyncio
async def test_rewrite_falls_back_to_original_when_sql_dropped(monkeypatch):
    original = f"请分析这段SQL查询：\n{_SQL_ONE_LINE}"

    async def _fake_complete(*args, **kwargs):
        return "请分析这段SQL查询"

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake_complete)
    rewriter = QueryRewriter(
        client=MagicMock(), model_config={}, rewrite_prompt="时间：{{current_date}}"
    )

    text, meta = await rewriter.rewrite(original, history=_HISTORY)

    # 护栏命中后回退原文：下游智能体仍能拿到完整 SQL
    assert text == original
    assert meta["guard"]["conflict"] in ("material-dropped", "content-shrunk")


@pytest.mark.asyncio
async def test_rewrite_keeps_sql_when_preserved(monkeypatch):
    original = f"请分析这段SQL查询：\n{_SQL_ONE_LINE}"
    rewritten = f"请分析以下这段SQL查询：\n{_SQL_ONE_LINE}"

    async def _fake_complete(*args, **kwargs):
        return rewritten

    monkeypatch.setattr("app.intent.rewriter.chat_complete", _fake_complete)
    rewriter = QueryRewriter(client=MagicMock(), model_config={}, rewrite_prompt="")

    text, meta = await rewriter.rewrite(original, history=_HISTORY)

    assert text == rewritten
    assert "guard" not in meta
