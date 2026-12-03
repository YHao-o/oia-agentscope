"""LLM 结构/枚举意图路由（解析 / 校验 / 故障兜底）。

调用方注入 ``llm_call_fn``，本模块不读取模型配置、不构建客户端。

路由结果为 ``routes`` 列表（可多选），合法值：
- ``structure``：问某文档的章节/节/条/附件数量、目录、大纲、结构；
- ``enumerate``：列举某范围（知识库/分类/主题）的制度或文档清单；
- ``retrieval``：查找条款/要求/流程/标准/职责等具体内容。

输出校验与降级策略见 spec 6.2：JSON 解析失败、``routes`` 非列表、过滤后为空、
或 LLM 调用异常 → 使用 ``detect_structured_intent`` 关键词兜底并置
``fallback=True``；``confidence < min_confidence`` → ``["retrieval"]``。
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Awaitable, Callable

from app.regulations.services.structured_query import detect_structured_intent

logger = logging.getLogger(__name__)

_VALID_ROUTES = ("structure", "enumerate", "retrieval")

# spec 6.2 system prompt：规则 + 只输出 JSON
_ROUTER_PROMPT = (
    "你是制度问答意图路由器。可多选：\n"
    "- structure: 问某文档的章节/节/条/附件数量、目录、大纲、结构\n"
    "- enumerate: 列举某范围（知识库/分类/主题）的制度或文档清单\n"
    "- retrieval: 查找条款/要求/流程/标准/职责等具体内容\n"
    "规则：\n"
    "1. 问具体内容/要求/流程/标准 → retrieval，即使出现“制度/目录/文件”等词\n"
    "2. 问某文档几章/几条/目录/大纲 → structure\n"
    "3. 问有哪些制度/列出清单/包含哪些文件 → enumerate\n"
    "4. 同时问结构与内容 → [\"structure\",\"retrieval\"]\n"
    "5. 不确定 → [\"retrieval\"]\n"
    "只输出 JSON：\n"
    "{\"routes\":[\"structure\"],\"doc_name\":\"...或null\","
    "\"topic\":\"...或null\",\"confidence\":0.0}\n"
    "问题："
)


@dataclass
class RouteDecision:
    """一次路由判定的结果。"""

    routes: list[str]
    doc_name: str | None = None
    topic: str | None = None
    confidence: float = 0.0
    fallback: bool = False


# 外层 ```json ... ``` 围栏
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
# 围栏不完整时，退而取第一个 { 到最后一个 } 的子串
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_text(raw: str) -> str:
    text = raw.strip()
    m = _FENCE_RE.match(text)
    if m:
        return m.group(1).strip()
    if not text.startswith("{"):
        obj = _JSON_OBJECT_RE.search(text)
        if obj:
            return obj.group(0)
    return text


def _coerce_float(value: object) -> float:
    """转 float；非法值与非有限值（NaN/inf）一律视为 0.0。

    非有限置信度若原样保留，``confidence < min_confidence`` 对 NaN 恒为 False，
    会绕过低置信度守卫，故统一归零。
    """
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def _coerce_opt_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def parse_route_answer(raw: str) -> dict | None:
    """解析 LLM 路由回答；非法 JSON / ``routes`` 非列表 → ``None``。

    过滤未知 route、去重；返回 ``{"routes", "doc_name", "topic", "confidence"}``，
    其中 ``routes`` 可能为空列表（交由调用方兜底）。
    """
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(_extract_json_text(raw))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    routes_raw = data.get("routes")
    if not isinstance(routes_raw, list):
        return None

    routes: list[str] = []
    for item in routes_raw:
        if isinstance(item, str) and item in _VALID_ROUTES and item not in routes:
            routes.append(item)

    return {
        "routes": routes,
        "doc_name": _coerce_opt_str(data.get("doc_name")),
        "topic": _coerce_opt_str(data.get("topic")),
        "confidence": _coerce_float(data.get("confidence")),
    }


def _keyword_fallback(question: str) -> RouteDecision:
    """LLM 失败/输出非法时，用现有关键词判定兜底（命中 → 该意图，否则 retrieval）。"""
    intent = detect_structured_intent(question)
    routes = [intent] if intent else ["retrieval"]
    return RouteDecision(routes=routes, fallback=True)


async def route_question(
    question: str,
    llm_call_fn: Callable[[str], Awaitable[str]],
    *,
    min_confidence: float = 0.6,
) -> RouteDecision:
    """用 LLM 判定问题意图；异常/非法输出降级为关键词兜底。"""
    prompt = _ROUTER_PROMPT + question
    try:
        raw = await llm_call_fn(prompt)
    except Exception:  # noqa: BLE001 — 任何异常都降级为关键词兜底
        logger.warning(
            "[structured-route] LLM 路由调用失败，回退关键词判定", exc_info=True
        )
        return _keyword_fallback(question)

    parsed = parse_route_answer(raw)
    if parsed is None or not parsed["routes"]:
        return _keyword_fallback(question)

    if parsed["confidence"] < min_confidence:
        return RouteDecision(
            routes=["retrieval"],
            doc_name=parsed["doc_name"],
            topic=parsed["topic"],
            confidence=parsed["confidence"],
        )

    return RouteDecision(
        routes=parsed["routes"],
        doc_name=parsed["doc_name"],
        topic=parsed["topic"],
        confidence=parsed["confidence"],
    )
