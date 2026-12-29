"""会话搜索测试。

覆盖：
- _build_snippet：命中词前10后20窗口 / 截断省略号 / 未命中兜底
- DAO search_messages：ngram 短语分支（≥2字）/ 单字符 LIKE 分支 /
  MATCH 不可用回退 LIKE / 分页 offset / SQL 去重契约（GROUP BY COALESCE
  + MIN(id)）/ 结果映射与 total
- session_service 透传与 getattr 兜底
- 路由：关键词空白 400 / 分页响应结构 / strip 后下发
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.dao.mysql_session_dao import SessionDAO


# ---------------------------------------------------------------------------
# 摘要窗口
# ---------------------------------------------------------------------------


def test_build_snippet_window():
    content = "A" * 15 + "关键词" + "B" * 30
    # 命中位 15 → 前 10（含省略号）/ 后 20（含省略号）
    assert SessionDAO._build_snippet(content, "关键词") == (
        "…AAAAAAAAAA关键词BBBBBBBBBBBBBBBBBBBB…"
    )


def test_build_snippet_edges():
    # 命中在开头：无前缀省略号
    assert SessionDAO._build_snippet("关键词" + "尾" * 21, "关键词") == (
        "关键词" + "尾" * 20 + "…"
    )
    # 命中在结尾：无后缀省略号
    assert SessionDAO._build_snippet("头" * 15 + "关键词", "关键词") == (
        "…" + "头" * 10 + "关键词"
    )
    # 命中词前后都不足 10/20 字符：无省略号
    assert SessionDAO._build_snippet("看关键词呀", "关键词") == "看关键词呀"


def test_build_snippet_not_found_fallback():
    # 未找到（理论上仅 LIKE 单字分支外不出现）：从头截取
    result = SessionDAO._build_snippet("无关内容" * 10, "关键词")
    assert not result.startswith("…")
    assert result.endswith("…")
    assert result.startswith("无关内容")


# ---------------------------------------------------------------------------
# DAO：假 pool / conn / cursor
# ---------------------------------------------------------------------------


class _SearchCursor:
    def __init__(self, rows=None, total=0, fail_match_once=False):
        self.rows = rows or []
        self.total = total
        self.fail_match_once = fail_match_once
        self.executed = []

    async def execute(self, sql, args=None):
        if self.fail_match_once and "MATCH" in sql:
            self.fail_match_once = False
            raise RuntimeError("fulltext index missing")
        self.executed.append((sql, args))

    async def fetchone(self):
        return {"total": self.total}

    async def fetchall(self):
        return self.rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, cursor_obj):
        self.cursor_obj = cursor_obj

    def cursor(self, cursor_class=None):
        return self.cursor_obj

    async def begin(self):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, cursor_obj):
        self.conn = _FakeConn(cursor_obj)

    def acquire(self):
        return self.conn


def _row(id_, pair, content, name="会话A", ts="2026-12-28 10:00:00"):
    return {
        "id": id_, "role": "user", "content": content,
        "message_pair_id": pair, "timestamp": ts,
        "session_id": "s1", "name": name,
    }


@pytest.mark.asyncio
async def test_search_fulltext_branch_and_sql_contract():
    """≥2 字走 ngram 布尔短语；SQL 按 pair+行兜底去重（MIN(id)=首次命中）。"""
    cur = _SearchCursor(
        rows=[_row(80, "P1", "第一次命中关键词开头的内容", name="会话A")],
        total=7,
    )
    dao = SessionDAO(_FakePool(cur))

    result = await dao.search_messages("u1", "适当性")

    assert result["total"] == 7
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["session_id"] == "s1"
    assert item["session_name"] == "会话A"
    assert item["message_pair_id"] == "P1"
    assert item["hit_at"] == "2026-12-28 10:00:00"

    # 两次查询：先 COUNT（组数）后分页
    count_sql, count_args = cur.executed[0]
    page_sql, page_args = cur.executed[1]
    assert "MATCH(m2.content) AGAINST (%s IN BOOLEAN MODE)" in count_sql
    assert "GROUP BY COALESCE(m2.message_pair_id, CONCAT('__id_', m2.id))" in count_sql
    assert count_args == ("u1", '"适当性"')
    assert "MIN(m2.id) AS first_id" in page_sql
    assert "ORDER BY m.id DESC" in page_sql
    assert page_args == ("u1", '"适当性"', 20, 0)


@pytest.mark.asyncio
async def test_search_pagination_offset():
    """page=3、page_size=10 → OFFSET 20。"""
    cur = _SearchCursor(total=0)
    dao = SessionDAO(_FakePool(cur))

    await dao.search_messages("u1", "关键词", page=3, page_size=10)

    _, page_args = cur.executed[1]
    assert page_args == ("u1", '"关键词"', 10, 20)


@pytest.mark.asyncio
async def test_search_like_branch_for_single_char():
    """单字符无法建 bigram → LIKE 分支并转义通配符。"""
    cur = _SearchCursor(total=0)
    dao = SessionDAO(_FakePool(cur))

    await dao.search_messages("u1", "税")

    for sql, args in cur.executed:
        assert "m2.content LIKE %s" in sql
        assert "MATCH" not in sql
    assert cur.executed[0][1] == ("u1", "%税%")
    assert cur.executed[1][1] == ("u1", "%税%", 20, 0)


@pytest.mark.asyncio
async def test_search_match_fallback_to_like():
    """MATCH 首次执行失败（如全文索引缺失）→ 回退 LIKE，接口不 500。"""
    cur = _SearchCursor(fail_match_once=True, total=3)
    dao = SessionDAO(_FakePool(cur))

    result = await dao.search_messages("u1", "适当性")

    assert result["total"] == 3
    # 重试的两次查询全部走 LIKE
    assert len(cur.executed) == 2
    for sql, _ in cur.executed:
        assert "m2.content LIKE %s" in sql


@pytest.mark.asyncio
async def test_search_empty_keyword():
    cur = _SearchCursor()
    dao = SessionDAO(_FakePool(cur))
    result = await dao.search_messages("u1", "  ")
    assert result == {"items": [], "total": 0}
    assert cur.executed == []


@pytest.mark.asyncio
async def test_service_getattr_fallback():
    """DAO 未实现 search_messages → 空分页结果，不报错。"""
    from app.services.session_service import SessionService

    svc = SessionService(MagicMock(spec=["list_user_sessions"]))
    assert await svc.search_messages("u1", "关键词") == {"items": [], "total": 0}


# ---------------------------------------------------------------------------
# 路由（直接调用路由函数，绕过鉴权）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_rejects_blank_keyword():
    from app.routes.sessions import search_sessions

    request = MagicMock()
    # keyword 仅空白 → 400 error_response（不抛异常）
    resp = await search_sessions(
        request=request, keyword="   ", page=1, page_size=20,
        user={"user_id": "u1"},
    )
    assert resp["code"] == 400


@pytest.mark.asyncio
async def test_route_pagination_shape():
    from app.routes.sessions import search_sessions

    fake_service = MagicMock()
    fake_service.search_messages = AsyncMock(return_value={
        "total": 45,
        "items": [
            {"session_id": "s1", "session_name": "会话A",
             "message_pair_id": "P1", "role": "user",
             "snippet": "…命中关键词…", "hit_at": "2026-12-28 10:00:00"},
        ],
    })
    request = MagicMock()
    request.app.state.session_service = fake_service

    resp = await search_sessions(
        request=request, keyword=" 关键词 ", page=2, page_size=20,
        user={"user_id": "u1"},
    )

    assert resp["code"] == 200
    # keyword 先 strip 再下发；page/page_size 透传
    fake_service.search_messages.assert_awaited_once_with("u1", "关键词", 2, 20)
    pagination = resp["data"]["pagination"]
    assert pagination == {
        "page": 2, "page_size": 20, "total": 45,
        "total_pages": 3, "has_more": True,
    }
    assert resp["data"]["items"][0]["message_pair_id"] == "P1"
