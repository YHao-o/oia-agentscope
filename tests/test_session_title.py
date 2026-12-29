"""会话标题生成测试。

覆盖：
- _clean_title 后处理（首行/包裹引号剥离/空白压平/30字上限）
- start_title_prefetch 入参守卫
- settle_session_title：内联写回 / 超时异步兜底 / 预取失败保留规则名 /
  无预取后台补生成 / 纯文件轮取消预取
- MySQL DAO：append_messages 的 name_backfilled 三分支 + apply_generated_title CAS
- Redis DAO：同构返回 + CAS
- chat_service：persist 触发 settle / 未触发时取消预取
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import session_title_service as sts
from app.services.session_title_service import (
    _clean_title,
    cancel_title_prefetch,
    settle_session_title,
    start_title_prefetch,
)


# ---------------------------------------------------------------------------
# 后处理
# ---------------------------------------------------------------------------


def test_clean_title_variants():
    assert _clean_title("《FICC业务咨询》") == "FICC业务咨询"
    assert _clean_title("「标题」") == "标题"
    assert _clean_title("标题\n这是解释，忽略") == "标题"
    assert _clean_title("  标题  ") == "标题"
    assert len(_clean_title("字" * 40)) == 30
    assert _clean_title("多  行\t标  题") == "多 行 标 题"
    assert _clean_title("") == ""
    assert _clean_title("《") == ""


@pytest.mark.asyncio
async def test_start_prefetch_requires_input_and_cfg():
    cfg = {"models": {"default": {"model_name": "m", "base_url": "u", "api_key": "k"}}}
    assert start_title_prefetch("", lambda: "", cfg) is None
    assert start_title_prefetch("问题", lambda: "", None) is None
    assert start_title_prefetch("问题", lambda: "", {}) is None
    task = start_title_prefetch("问题", lambda: "", cfg)
    assert task is not None
    task.cancel()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_prefetch_inherits_serial(monkeypatch):
    """预取任务在 set_serial 之后创建 → 任务内 chat_complete 出口能读到流水号。

    锁定 chat_service 的接线约定：start_title_prefetch 必须在 set_serial 之后
    调用（create_task 拷贝创建时的上下文，早于此处则 serial 为空）。
    """
    from app.services.trace_serial import get_serial, set_serial

    captured = []

    async def _fake_gen(user_input, assistant_output, cfg):
        captured.append(get_serial())
        return "标题"

    monkeypatch.setattr(sts, "_generate_title", _fake_gen)
    monkeypatch.setattr(sts, "_PREFETCH_DELAY_SECONDS", 0)

    set_serial("OIA-AGENTSCOPE-test-pair")
    cfg = {"models": {"default": {"model_name": "m", "base_url": "u", "api_key": "k"}}}
    try:
        task = start_title_prefetch("问题", lambda: "部分输出", cfg)
        assert await asyncio.wait_for(task, 3) == "标题"
    finally:
        set_serial("")
    assert captured == ["OIA-AGENTSCOPE-test-pair"]


# ---------------------------------------------------------------------------
# settle：写回路径
# ---------------------------------------------------------------------------


class _FakeTitleSvc:
    def __init__(self):
        self.calls = []

    async def apply_generated_title(self, session_id, user_id, old_name, new_name):
        self.calls.append((session_id, user_id, old_name, new_name))
        return True


async def _ret(v):
    return v


@pytest.mark.asyncio
async def test_settle_inline_write():
    """预取已就绪 → 内联等待立即返回并 CAS 写回。"""
    svc = _FakeTitleSvc()
    prefetch = asyncio.create_task(_ret("FICC业务咨询"))
    await asyncio.sleep(0)  # 让任务先完成，wait_for 立即命中

    await settle_session_title(
        svc, "s1", "u1", "规则名",
        "帮我咨询FICC", "好的，已受理", prefetch, None,
    )

    assert svc.calls == [("s1", "u1", "规则名", "FICC业务咨询")]


@pytest.mark.asyncio
async def test_settle_timeout_falls_back_async(monkeypatch):
    """内联等待超时 → 后台接着等同一个预取任务，算完异步写回。"""
    monkeypatch.setattr(sts, "_SETTLE_WAIT_SECONDS", 0.05)
    svc = _FakeTitleSvc()

    async def _slow():
        await asyncio.sleep(0.2)
        return "慢标题"

    prefetch = asyncio.create_task(_slow())

    await settle_session_title(
        svc, "s1", "u1", "规则名", "问题", "回答", prefetch, None,
    )
    assert svc.calls == []  # 未阻塞，先返回

    await asyncio.gather(*list(sts._BG_TASKS))  # 等后台补写完成
    assert svc.calls == [("s1", "u1", "规则名", "慢标题")]


@pytest.mark.asyncio
async def test_settle_prefetch_failed_keeps_rule_name():
    """预取抛异常 → 保留规则名，不写回（异常由 wait_for 取出，不产生 GC 告警）。"""
    svc = _FakeTitleSvc()

    async def _boom():
        raise ValueError("llm down")

    prefetch = asyncio.create_task(_boom())
    await asyncio.sleep(0)

    await settle_session_title(
        svc, "s1", "u1", "规则名", "问题", "回答", prefetch, None,
    )
    assert svc.calls == []


@pytest.mark.asyncio
async def test_settle_no_prefetch_generates_late(monkeypatch):
    """无预取（存量空名会话）→ 后台完整生成一次再写回。"""

    async def _fake_gen(user_input, assistant_output, cfg):
        assert user_input == "问题"
        return "补生成标题"

    monkeypatch.setattr(sts, "_generate_title", _fake_gen)
    cfg = {"models": {"default": {"model_name": "m", "base_url": "u", "api_key": "k"}}}
    svc = _FakeTitleSvc()

    await settle_session_title(
        svc, "s1", "u1", "规则名", "问题", "回答", None, cfg,
    )
    assert svc.calls == []  # 不阻塞 persist 收尾

    await asyncio.gather(*list(sts._BG_TASKS))
    assert svc.calls == [("s1", "u1", "规则名", "补生成标题")]


@pytest.mark.asyncio
async def test_settle_file_only_cancels_prefetch():
    """纯文件轮（无用户文本）：取消预取，保留文件名规则名。"""
    svc = _FakeTitleSvc()
    prefetch = asyncio.create_task(_ret("不该被使用"))

    await settle_session_title(
        svc, "s1", "u1", "文件名.pdf", "", "回答", prefetch, None,
    )
    await asyncio.sleep(0)  # 让取消传播到任务
    assert svc.calls == []
    assert prefetch.cancelled() is True


@pytest.mark.asyncio
async def test_cancel_prefetch_states():
    """待取消 → cancelled；已完成含异常 → 取出异常不告警；None → no-op。"""
    cancel_title_prefetch(None)  # no-op

    pending = asyncio.create_task(_ret("x"))
    cancel_title_prefetch(pending)
    await asyncio.sleep(0)  # 让取消传播到任务
    assert pending.cancelled() is True

    async def _boom():
        raise ValueError("err")

    failed = asyncio.create_task(_boom())
    await asyncio.sleep(0)
    cancel_title_prefetch(failed)  # 取出异常，不抛出


# ---------------------------------------------------------------------------
# MySQL DAO：假 pool / conn / cursor
# ---------------------------------------------------------------------------


class _SeqCursor:
    def __init__(self, fetchone_results=None, rowcount=1, lastrowid=1):
        self._results = list(fetchone_results or [])
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.executed = []

    async def execute(self, sql, args=None):
        self.executed.append((sql, args))

    async def fetchone(self):
        if self._results:
            return self._results.pop(0)
        return None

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


_MSGS = [
    {"role": "user", "content": "帮我办理FICC准入", "agent_ids": [], "user_id": "u1"},
    {"role": "assistant", "content": "好的，已受理", "agent_ids": [], "user_id": "u1"},
]


@pytest.mark.asyncio
async def test_mysql_dao_new_session_backfilled():
    """新建行：name 写入 user 文本前 50 字，name_backfilled=True。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(fetchone_results=[None, {"cnt": 2}])
    dao = SessionDAO(_FakePool(cur))

    result = await dao.append_messages("s1", "u1", _MSGS)

    assert result["user_message_id"] == 1
    assert result["assistant_message_id"] == 1
    assert result["name_backfilled"] is True
    assert result["session_name"] == "帮我办理FICC准入"


@pytest.mark.asyncio
async def test_mysql_dao_backfill_existing_empty_name():
    """已存在空名行：补写 name_hint/user 文本，name_backfilled=True。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(fetchone_results=[
        {"name": "", "agent_ids": None, "deleted_at": None},
        {"cnt": 2},
    ])
    dao = SessionDAO(_FakePool(cur))

    result = await dao.append_messages("s1", "u1", _MSGS)

    assert result["name_backfilled"] is True
    assert result["session_name"] == "帮我办理FICC准入"


@pytest.mark.asyncio
async def test_mysql_dao_keeps_existing_name():
    """已有名会话：不改名，name_backfilled=False，session_name 透传现名。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(fetchone_results=[
        {"name": "用户已改名", "agent_ids": None, "deleted_at": None},
        {"cnt": 4},
    ])
    dao = SessionDAO(_FakePool(cur))

    result = await dao.append_messages("s1", "u1", _MSGS)

    assert result["name_backfilled"] is False
    assert result["session_name"] == "用户已改名"


@pytest.mark.asyncio
async def test_mysql_dao_deleted_session_skipped():
    """软删会话：跳过写入返回 None。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(fetchone_results=[
        {"name": "", "agent_ids": None, "deleted_at": "2026-01-01 00:00:00"},
    ])
    dao = SessionDAO(_FakePool(cur))

    assert await dao.append_messages("s1", "u1", _MSGS) is None


@pytest.mark.asyncio
async def test_mysql_dao_apply_generated_title_cas():
    """CAS：SQL 带 name=old_name 与 deleted_at 守卫，不动 updated_at。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(rowcount=1)
    dao = SessionDAO(_FakePool(cur))

    ok = await dao.apply_generated_title("s1", "u1", "规则名", "新标题")

    assert ok is True
    sql, args = cur.executed[0]
    assert sql == (
        "UPDATE sessions SET name = %s "
        "WHERE session_id = %s AND user_id = %s AND name = %s "
        "AND deleted_at IS NULL"
    )
    assert "updated_at" not in sql
    assert args == ("新标题", "s1", "u1", "规则名")


@pytest.mark.asyncio
async def test_mysql_dao_apply_generated_title_rowcount_zero():
    """rowcount=0（用户已改名/会话不存在）→ False。"""
    from app.dao.mysql_session_dao import SessionDAO

    cur = _SeqCursor(rowcount=0)
    dao = SessionDAO(_FakePool(cur))

    assert await dao.apply_generated_title("s1", "u1", "规则名", "新标题") is False


# ---------------------------------------------------------------------------
# Redis DAO：同构返回 + CAS
# ---------------------------------------------------------------------------


class _FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def zadd(self, key, mapping):
        pass

    async def expire(self, key, ttl):
        pass


@pytest.mark.asyncio
async def test_redis_dao_append_and_apply():
    from app.dao.session_dao import SessionDAO

    dao = SessionDAO(_FakeRedis())

    result = await dao.append_messages("s1", "u1", [
        {"role": "user", "content": "Redis测试", "agent_ids": [], "user_id": "u1"},
    ])
    assert result["name_backfilled"] is True
    assert result["session_name"] == "Redis测试"
    assert result["user_message_id"] is None

    # CAS：名字仍为规则名 → 改写成功
    assert await dao.apply_generated_title("s1", "u1", "Redis测试", "新标题") is True
    # 名字已被他人改动（不等于 old_name）→ False
    assert await dao.apply_generated_title("s1", "u1", "Redis测试", "再改") is False


# ---------------------------------------------------------------------------
# chat_service：persist 触发
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_triggers_title(monkeypatch):
    """name_backfilled=True → settle 被调用（带规则名/输入/输出），cancel 不触发。"""
    from app.services import chat_service as cs

    settle = AsyncMock()
    cancel = MagicMock()
    monkeypatch.setattr(cs, "settle_session_title", settle)
    monkeypatch.setattr(cs, "cancel_title_prefetch", cancel)

    svc = MagicMock()
    svc.append_messages = AsyncMock(return_value={
        "user_message_id": 101, "assistant_message_id": 102,
        "name_backfilled": True, "session_name": "规则名",
    })

    await cs._persist_conversation_history(
        svc, "s1", "u1", [{"role": "user", "content": "问题"}], "回答",
    )

    settle.assert_awaited_once()
    kwargs = settle.await_args.kwargs
    assert kwargs["rule_name"] == "规则名"
    assert kwargs["user_input"] == "问题"
    assert kwargs["assistant_output"] == "回答"
    assert kwargs["title_prefetch"] is None
    cancel.assert_not_called()


@pytest.mark.asyncio
async def test_persist_cancels_prefetch_when_not_backfilled(monkeypatch):
    """name_backfilled 缺失（老会话）→ 取消预取，settle 不触发。"""
    from app.services import chat_service as cs

    settle = AsyncMock()
    cancel = MagicMock()
    monkeypatch.setattr(cs, "settle_session_title", settle)
    monkeypatch.setattr(cs, "cancel_title_prefetch", cancel)

    svc = MagicMock()
    svc.append_messages = AsyncMock(return_value={
        "user_message_id": 101, "assistant_message_id": 102,
    })
    prefetch = asyncio.create_task(_ret("x"))

    await cs._persist_conversation_history(
        svc, "s1", "u1", [{"role": "user", "content": "问题"}], "回答",
        title_prefetch=prefetch,
    )

    settle.assert_not_awaited()
    cancel.assert_called_once_with(prefetch)
