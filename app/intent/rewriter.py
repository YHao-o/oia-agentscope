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


def get_current_date_str() -> str:
    """获取 Asia/Shanghai 当前时间字符串，格式：2026-07-13 星期一 14:30。"""
    now = datetime.now(_SHANGHAI_TZ)
    weekday_cn = "星期" + "一二三四五六日"[now.weekday()]
    return now.strftime(f"%Y-%m-%d {weekday_cn} %H:%M")


# 引号内原文（≥4 字符）：改写必须原样保留，常见于"翻译/润色/纠正"类任务材料
_QUOTED_CONTENT_PATTERN = re.compile(r"[「『“\"]([^」』”\"]{4,})[」』”\"]")

# 数字：无时间代词时要求原样保留，防止改写吞掉金额/比例/数量
_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")

# 相对时间表达式（如"近3个月""前7天"）：改写会合法地转换为日期区间，
# 此时跳过数字校验，避免把正确的改写误判为"丢数字"
_RELATIVE_TIME_PATTERN = re.compile(
    r"(?:近|前|后|过去)\s*\d+\s*(?:天|日|周|个月|月|年|季度)"
)

# 改写最短保留比例：低于该比例的改写视为丢弃了任务材料
_MIN_KEEP_RATIO = 0.6

# 原文加工类任务：处理对象就是文本本身，文本里的时间词属于待加工内容，
# 不能做"今天→日期"的归一（否则翻译/润色结果会变样）
_VERBATIM_TASK_PATTERN = re.compile(
    r"翻译|译成|译为|润色|校对|纠错|改错|订正|校订|改写|重写|转写|复述|释义"
)
# 内容加工类任务：只有存在"冒号/换行后的待处理材料"时才保护材料；
# 指令中的时间词（如"总结今天的会议"）仍应正常归一
_CONTENT_TASK_PATTERN = re.compile(r"摘要|概括|总结|提炼|缩写|扩写")
# 材料分隔符：冒号或换行之后视为待处理材料
_MATERIAL_SEPARATOR_PATTERN = re.compile(r"[：:\n\r]")

# 原文加工类任务追加给模型的行为约束
_VERBATIM_TASK_CONSTRAINT = (
    "\n\n【本次任务特别约束】\n"
    "用户本次任务是对原文进行加工（翻译/润色/校对等）。你只能补全指令中的"
    "指代与省略，禁止修改待处理原文的文字、措辞、标点与时间词，尤其禁止把"
    "原文中的“今天/本周/最近”等替换为具体日期。"
)


def detect_material_task(text: str) -> Tuple[bool, str]:
    """识别"以原文为对象"的加工任务，返回 (是否跳过时间归一, 待处理材料)。

    Args:
        text: 用户原始输入

    Returns:
        (True, 材料) 时改写阶段禁止对材料做时间归一；
        材料为空表示无法确定材料边界（如"翻译今天的新闻"），仍按原文任务处理。
    """
    head = text[:40]
    is_verbatim = bool(_VERBATIM_TASK_PATTERN.search(head))
    separator = _MATERIAL_SEPARATOR_PATTERN.search(text)
    material = text[separator.end():].strip() if separator else ""
    if len(material) < 2:
        material = ""

    if is_verbatim:
        return True, material
    if material and _CONTENT_TASK_PATTERN.search(head):
        return True, material
    return False, ""


def check_rewrite_faithfulness(original: str, rewritten: str) -> str:
    """改写保真护栏：返回冲突原因，空串表示通过。

    只做高精度、低误伤的三类校验（宁可放过，不可误杀）：
    1. 原文引号内材料必须出现在改写结果中（防止翻译/润色对象被删）
    2. 原文长度明显收缩（≥20 字符时低于 60%）视为任务材料丢失
    3. 原文不含时间代词时，数字必须原样保留（含时间代词时改写会
       合法地生成日期，故跳过数字校验）
    """
    for match in _QUOTED_CONTENT_PATTERN.finditer(original):
        if match.group(1) not in rewritten:
            return "quoted-content-dropped"
    if len(original) >= 20 and len(rewritten) < len(original) * _MIN_KEEP_RATIO:
        return "content-shrunk"
    if (
        not _TIME_KEYWORDS_PATTERN.search(original)
        and not _RELATIVE_TIME_PATTERN.search(original)
    ):
        missing = [n for n in _NUMBER_PATTERN.findall(original) if n not in rewritten]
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
        # 原文加工类任务（翻译/润色/校对等）：材料里的时间词属于原文，
        # 改写时必须跳过时间归一，避免把要翻译的"今天"替换成日期
        is_material_task, material = detect_material_task(user_input)

        # 无上下文时，仅在含时间代词时才改写（避免每条首条消息都调 LLM）；
        # 原文加工类任务无需消解指代，直接使用原文
        if not history:
            if is_material_task or not _TIME_KEYWORDS_PATTERN.search(user_input):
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
                "{{current_date}}", get_current_date_str()
            )
            # 原文加工类任务：追加"禁止改动材料/时间词"的硬约束
            if is_material_task:
                system_prompt += _VERBATIM_TASK_CONSTRAINT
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
                # 保真护栏：原文加工类任务先校验材料是否被改动（如时间词被归一），
                # 其余情况走通用护栏；命中冲突一律回退原文
                if is_material_task and material and material not in rewritten:
                    conflict = "material-altered"
                else:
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
