"""查询改写器：把口语化输入结合上下文改写为语义完整的规范查询。"""
import logging
import re
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Tuple

from openai import AsyncOpenAI

from app.intent.llm_client import chat_complete, create_async_client

logger = logging.getLogger(__name__)

# 东八区（Asia/Shanghai）
_SHANGHAI_TZ = timezone(timedelta(hours=8))

# 时间代词正则：覆盖常见中文时间指代词
_TIME_KEYWORDS_PATTERN = re.compile(
    r"今天|今日|明天|明日|后天|大后天|昨天|昨日|前天|大前天|"
    r"本周|这周|上周|下周|本周内|"
    r"本月|这个月|上个月|下个月|近几个月|最近几个月|"
    r"本季度|上季度|下季度|近几个季度|"
    r"今年|本年|去年|上一年|明年|下一年|近几年|"
    r"近几天|最近几天|近几周|最近几周|近几天内|"
    r"最近|近期|此刻|现在|当前|刚刚|刚才"
)


def _get_current_date_str() -> str:
    """获取 Asia/Shanghai 当前时间字符串，格式：2026-07-13 星期一 14:30。"""
    now = datetime.now(_SHANGHAI_TZ)
    weekday_cn = "星期" + "一二三四五六日"[now.weekday()]
    return now.strftime(f"%Y-%m-%d {weekday_cn} %H:%M")


# 引号内原文（≥4 字符）：改写必须原样保留，常见于"翻译/润色/纠正"类任务材料
_QUOTED_CONTENT_PATTERN = re.compile(r"[「『“\"]([^」』”\"]{4,})[」』”\"]")

# 代码围栏块：SQL/代码/配置等粘贴材料，改写必须原样保留
_FENCED_CODE_PATTERN = re.compile(r"```[\s\S]*?```")

# 无围栏的粘贴材料（如整段 SQL）：超长且带代码特征的行视为任务材料，
# 改写必须原样保留；纯中文/英文长句不算材料，避免误伤用户正常提问
_LONG_LINE_MIN_LEN = 80
_CODE_HINT_PATTERN = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|MERGE|WITH|FROM|"
    r"WHERE|JOIN|UNION|GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|VALUES)\b",
    re.IGNORECASE,
)
# 代码/日志/配置特征符号：括号、分号、等号、管道、反引号、制表符等
_CODE_SIGNAL_PATTERN = re.compile(r"[\[\]{};=<>|`\\]|::|\t")

# 数字：无时间代词时要求原样保留，防止改写吞掉金额/比例/数量
_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")

# 相对时间表达式（如"近3个月""前7天"）：改写会合法地转换为日期区间，
# 此时跳过数字校验，避免把正确的改写误判为"丢数字"
_RELATIVE_TIME_PATTERN = re.compile(
    r"(?:近|前|后|过去)\s*\d+\s*(?:天|日|周|个月|月|年|季度)"
)

# 改写最短保留比例：低于该比例的改写视为丢弃了任务材料
_MIN_KEEP_RATIO = 0.6


def _looks_like_pasted_material(line: str) -> bool:
    """判断超长行是否为粘贴材料（SQL/代码/日志/表格数据），避免误伤长句。"""
    if len(line) < _LONG_LINE_MIN_LEN:
        return False
    if _CODE_HINT_PATTERN.search(line):
        return True
    if _CODE_SIGNAL_PATTERN.search(line):
        return True
    # 逗号分隔的表格行（如 CSV 数据）
    return line.count(",") >= 3


def check_rewrite_faithfulness(original: str, rewritten: str) -> str:
    """改写保真护栏：返回冲突原因，空串表示通过。

    只做高精度、低误伤的校验（宁可放过，不可误杀）：
    1. 代码围栏块必须原样出现在改写结果中（防止 SQL/代码被删）
    2. 带代码特征的长行（如无围栏的整段 SQL）必须原样保留
    3. 引号内材料必须原样保留（防止翻译/润色对象被删）
    4. 原文长度明显收缩（≥20 字符时低于 60%）视为任务材料丢失
    5. 原文不含时间代词时，多位数字必须原样保留（含时间代词时改写会
       合法地生成日期，故跳过数字校验；单位数允许转写为中文数字，
       如"Q3"→"第三季度"）
    """
    for block in _FENCED_CODE_PATTERN.findall(original):
        if block not in rewritten:
            return "code-block-dropped"
    for line in original.splitlines():
        line = line.strip()
        if _looks_like_pasted_material(line) and line not in rewritten:
            return "material-dropped"
    for match in _QUOTED_CONTENT_PATTERN.finditer(original):
        if match.group(1) not in rewritten:
            return "quoted-content-dropped"
    if len(original) >= 20 and len(rewritten) < len(original) * _MIN_KEEP_RATIO:
        return "content-shrunk"
    if (
        not _TIME_KEYWORDS_PATTERN.search(original)
        and not _RELATIVE_TIME_PATTERN.search(original)
    ):
        missing = [
            n for n in _NUMBER_PATTERN.findall(original)
            if len(n) >= 2 and n not in rewritten
        ]
        if missing:
            return "number-dropped"
    return ""


class QueryRewriter:
    """查询改写器。

    根据历史上下文把用户口语化、省略、指代的输入改写为语义完整的查询。
    若无历史上下文或改写失败，原样返回（降级）。
    """

    def __init__(self, client: AsyncOpenAI, model_config: dict, rewrite_prompt: str):
        """
        Args:
            client: AsyncOpenAI 客户端（复用 intent_recognizer 的客户端）
            model_config: models.xxx 配置段
            rewrite_prompt: 查询改写 prompt 模板（来自 model_config.prompts.rewrite）
        """
        self._client = client
        self._model_config = model_config
        self._rewrite_prompt = rewrite_prompt

    async def rewrite(self, user_input: str, history: Optional[List[dict]] = None) -> Tuple[str, dict]:
        """改写用户输入。

        Args:
            user_input: 用户原始输入
            history: 历史对话上下文 [{role, content}, ...]，可选

        Returns:
            (改写后的查询, {"system_prompt": ..., "user_prompt": ...})；
            无需改写或失败时返回 (原始输入, {})。
        """
        # 无上下文时，仅在含时间代词时才改写（避免每条首条消息都调 LLM）
        if not history:
            if not _TIME_KEYWORDS_PATTERN.search(user_input):
                return user_input, {}

        # 拼接最近若干轮上下文摘要
        recent = history[-6:] if history else []  # 最近 3 轮（user+assistant）
        context_str = "\n".join(
            [f"{m.get('role', 'user')}: {m.get('content', '')}" for m in recent]
        )

        user_prompt = (
            f"【历史对话上下文】\n{context_str}\n\n"
            f"【用户输入】\n{user_input}\n\n"
            f"请输出改写后的查询："
        )

        try:
            # 注入服务器当前时间到 system prompt
            system_prompt = self._rewrite_prompt.replace(
                "{{current_date}}", _get_current_date_str()
            )
            rewritten = await chat_complete(
                self._client,
                self._model_config,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                stage="llm-query-rewrite",
            )
            rewritten = rewritten.strip()
            # 改写为空则降级
            if rewritten:
                # 保真护栏：用户粘贴的材料（SQL/代码/引号内容等）被删减或
                # 整体明显收缩时回退原文，否则下游智能体将拿不到任务材料
                conflict = check_rewrite_faithfulness(user_input, rewritten)
                if conflict:
                    logger.warning(
                        "[QueryRewriter] 改写保真校验未通过(%s)，回退原文: 原始=%r 改写=%r",
                        conflict, user_input[:200], rewritten[:200],
                    )
                    return user_input, {
                        "system_prompt": system_prompt,
                        "user_prompt": user_prompt,
                        "guard": {"conflict": conflict, "candidate": rewritten[:500]},
                    }
                logger.info(f"[QueryRewriter] 原始: {user_input} → 改写: {rewritten}")
                return rewritten, {"system_prompt": system_prompt, "user_prompt": user_prompt}
        except Exception:
            logger.exception("[QueryRewriter] 改写失败，使用原始输入")

        return user_input, {}
