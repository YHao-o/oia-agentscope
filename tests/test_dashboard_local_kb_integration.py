"""数据大盘真实链路集成测试：本地 oia-kb（localhost:6183）+ 假 Langfuse v1 HTTP 服务。

依赖本地 oia-kb 容器已启动（默认 internal token 见 OIA_KB-APP/dev.env）；
未启动时整组跳过，不影响常规单测。

覆盖范围：
- 真实 KB `dashboard/stats`、`documents/batch`（部门分布、引用文档标题/责任部门 join）
- 真实 `LangfuseQueryClient` 走 HTTP 分页拉取 traces / observations
- refused 过滤、P95 与 kb_search trace 对齐、幽灵 KB/部门过滤
- 修复回归：userDepartment 透传后部门检索量非零（历史 bug 恒为 0）
- 大盘 5 分钟缓存与失效
- GET /dashboard/kb-overview 路由端到端响应
"""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.regulations.services.dashboard_service as dsvc
import app.routes.dashboard as dashboard_route
from app.regulations.services.dashboard_aggregation import _percentile
from app.regulations.services.dashboard_service import (
    build_dashboard_data,
    invalidate_dashboard_cache,
)
from app.regulations.services.langfuse_query import LangfuseQueryClient
from app.services.auth_service import create_access_token

# 允许通过环境变量覆盖本地 KB 地址/令牌（默认对齐 OIA_KB-APP/dev.env）
KB_BASE = os.getenv("OIA_KB_API_BASE_URL", "http://localhost:6183")
KB_TOKEN = os.getenv("OIA_KB_INTERNAL_TOKEN", "dev-kb-internal-token-2026")
_KB_HEADERS = {"Authorization": f"Bearer {KB_TOKEN}"}
_GHOST_KB = "kb_this_kb_does_not_exist"
_GHOST_DEPT = "幽灵部门（KB 部门主表不存在）"


def _kb_alive() -> bool:
    parsed = urlparse(KB_BASE)
    try:
        with socket.create_connection(
            (parsed.hostname or "localhost", parsed.port or 80), timeout=1.0,
        ):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _kb_alive(), reason=f"需要本地 oia-kb（{KB_BASE}）")


# ── 假 Langfuse v1 服务 ──────────────────────────────────────

class _FakeLangfuseServer:
    """最小 v1 API：/api/public/traces + /api/public/observations，按 page/limit 分页。"""

    def __init__(self, traces: list[dict], observations: list[dict]):
        self.traces = traces
        self.observations = observations
        self.requests: list[tuple[str, dict]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                outer.requests.append((parsed.path, qs))
                if parsed.path == "/api/public/traces":
                    rows = outer.traces
                elif parsed.path == "/api/public/observations":
                    rows = outer.observations
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                page = int(qs.get("page", ["1"])[0])
                limit = max(1, int(qs.get("limit", ["100"])[0]))
                total_pages = max(1, (len(rows) + limit - 1) // limit)
                chunk = rows[(page - 1) * limit: page * limit]
                body = json.dumps(
                    {"data": chunk, "meta": {"totalPages": total_pages}},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):  # 静默
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()

    def count(self, path: str) -> int:
        return sum(1 for p, _ in self.requests if p == path)


# ── 真实 KB 数据探测 ────────────────────────────────────────

def _kb_get(path: str) -> dict:
    resp = httpx.get(KB_BASE + path, headers=_KB_HEADERS, timeout=10.0)
    resp.raise_for_status()
    return resp.json()["data"]


def _kb_post(path: str, payload: dict) -> dict:
    resp = httpx.post(KB_BASE + path, headers=_KB_HEADERS, json=payload, timeout=20.0)
    resp.raise_for_status()
    return resp.json()["data"]


def _discover_local_kb() -> SimpleNamespace:
    """从真实 KB 发现可用于断言的部门与文档；数据不足时跳过。"""
    stats = _kb_get("/api/v1/internal/dashboard/stats")
    kb_ids = [k["kb_id"] for k in stats.get("kb_map", [])]
    grouped = _kb_post(
        "/api/v1/internal/documents/query",
        {"kb_ids": kb_ids, "page": 1, "page_size": 100},
    )
    doc_kb: dict[str, str] = {}
    for kb in grouped.get("items", []):
        for cat in kb.get("categories", []):
            for item in cat.get("items", []):
                doc_kb[item["doc_id"]] = item["kb_id"]

    active_kbs = {k["kb_id"] for k in stats.get("kb_map", [])}
    doc_ids = [d for d, kb in doc_kb.items() if kb in active_kbs]
    if not doc_ids:
        pytest.skip("本地 KB 没有 active 知识库下的已发布文档")

    meta = _kb_post(
        "/api/v1/internal/dashboard/documents/batch", {"doc_ids": doc_ids},
    )
    by_dept: dict[str, list[dict]] = {}
    for row in meta:
        if row.get("department"):
            by_dept.setdefault(row["department"], []).append(row)

    current_depts = set(stats.get("departments", []))
    usable = [d for d in by_dept if d in current_depts]
    if len(usable) < 2:
        pytest.skip(f"本地 KB 不足以构造两个部门维度的引用数据: {usable}")

    dept_a, dept_b = usable[0], usable[1]
    doc_a = by_dept[dept_a][0]
    doc_b = by_dept[dept_b][0]
    kb_a, kb_b = doc_kb[doc_a["doc_id"]], doc_kb[doc_b["doc_id"]]
    if kb_a not in active_kbs or kb_b not in active_kbs:
        pytest.skip("引用文档所属知识库不在 active 列表")

    return SimpleNamespace(
        stats=stats,
        kb_map={k["kb_id"]: k["kb_name"] for k in stats["kb_map"]},
        dept_a=dept_a,
        dept_b=dept_b,
        doc_a=doc_a,
        doc_b=doc_b,
        kb_a=kb_a,
        kb_b=kb_b,
    )


def _build_traces(ctx: SimpleNamespace):
    """构造一批真实语义的 trace / observation。"""
    now = dt.datetime.now(dt.timezone.utc)
    ts = now.isoformat().replace("+00:00", "Z")

    def trace(tid, uid, kb, dept, result, docs):
        return {
            "id": tid,
            "userId": uid,
            "timestamp": ts,
            "metadata": {
                "kbId": kb,
                "userDepartment": dept,
                "resultType": result,
                "citedDocs": docs,
            },
            "output": {"answer": "x", "citations": len(docs)},
        }

    traces = [
        trace("t1", "u1", ctx.kb_a, ctx.dept_a, "normal", [ctx.doc_a["doc_id"]]),
        trace("t2", "u2", ctx.kb_a, ctx.dept_a, "empty",
              [ctx.doc_a["doc_id"], ctx.doc_b["doc_id"]]),
        # 正常回答但无引用：让部门引用计数拉开差距，排行顺序可确定断言
        trace("t3", "u1", ctx.kb_b, ctx.dept_b, "normal", []),
        # 部门不在 KB 部门主表 → 检索量被过滤，但仍在有效检索总量里
        trace("t4", "u3", ctx.kb_b, _GHOST_DEPT, "normal", []),
        # 领域拒答 → 聚合前整体剔除
        trace("t5", "u4", ctx.kb_a, ctx.dept_a, "refused", [ctx.doc_a["doc_id"]]),
        # 幽灵 KB（已删除）+ 无 userId → 不计活跃库/活跃用户
        trace("t6", "", _GHOST_KB, ctx.dept_b, "empty", []),
        # 部门为空（历史埋点缺失场景）→ 不影响按部门统计
        trace("t7", "u5", ctx.kb_a, "", "normal", []),
    ]
    observations = [
        {"traceId": "t1", "latency": 1.0},
        {"traceId": "t2", "latency": 2.0},
        {"traceId": "t3", "latency": 3.0},
        {"traceId": "t4", "latency": 4.0},
        {"traceId": "t5", "latency": 5.0},     # refused，应剔除
        {"traceId": "t6", "latency": 6.0},
        {"traceId": "t7", "latency": 7.0},
        {"traceId": "t_unknown", "latency": 99.0},  # 非 kb_search，应剔除
    ]
    return traces, observations


class _GapDao:
    def __init__(self, rows):
        self._rows = rows

    async def list_open_gaps_grouped(self):
        return self._rows


def _configure(monkeypatch, lf: _FakeLangfuseServer):
    monkeypatch.setattr(dsvc, "REGULATIONS_DASHBOARD_USE_REAL_DATA", True)
    monkeypatch.setattr(dsvc, "LANGFUSE_HOST", lf.url)
    monkeypatch.setattr(dsvc, "REGULATIONS_LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setattr(dsvc, "REGULATIONS_LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setattr(dsvc, "REGULATIONS_KB_API_BASE_URL", KB_BASE)
    monkeypatch.setattr(dsvc, "REGULATIONS_KB_INTERNAL_TOKEN", KB_TOKEN)
    monkeypatch.setattr(dsvc, "REGULATIONS_DASHBOARD_LOOKBACK_DAYS", 30)
    # page_size=2 强制走多页分页，验证 v1 分页逻辑
    monkeypatch.setattr(
        dsvc, "LangfuseQueryClient",
        lambda **kw: LangfuseQueryClient(page_size=2, **kw),
    )
    monkeypatch.setattr(dsvc, "_real_cache", {"ts": 0.0, "data": None})


# ── 用例 ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_dashboard_aggregates_real_kb_and_langfuse(monkeypatch):
    ctx = _discover_local_kb()
    traces, observations = _build_traces(ctx)
    with _FakeLangfuseServer(traces, observations) as lf:
        _configure(monkeypatch, lf)
        gaps = _GapDao([{
            "kb_id": ctx.kb_a, "question_type": "制度查询类", "empty_answer_count": 2,
        }])
        data = await build_dashboard_data(gaps)

        # ---- overview ----
        assert data.overview.valid_search_count == 6  # t5 refused 剔除
        assert data.overview.empty_answer_rate == pytest.approx(round(2 / 6 * 100, 1))
        assert data.overview.active_search_users == 4  # u1/u2/u3/u5
        assert data.overview.active_kb_count == len({ctx.kb_a, ctx.kb_b})
        assert data.overview.published_knowledge == ctx.stats["published_knowledge"]
        assert data.overview.total_kb_count == ctx.stats["total_kb_count"]

        # P95 仅统计 kb_search 父 trace（去掉 refused t5 与未知 trace）
        expected_p95 = round(_percentile([1.0, 2.0, 3.0, 4.0, 6.0, 7.0], 0.95), 2)
        assert data.overview.search_p95_latency == pytest.approx(expected_p95)

        # ---- 趋势 ----
        assert sum(t.search_count for t in data.search_trend) == 6
        assert sum(t.empty_answer_count for t in data.search_trend) == 2

        # ---- 部门分布（真实 KB stats）----
        expected_dist = sorted(
            ctx.stats["department_distribution"], key=lambda x: x["knowledge_count"],
            reverse=True,
        )
        assert [d.department for d in data.department_distribution] == [
            d["department"] for d in expected_dist
        ]
        assert sum(d.knowledge_count for d in data.department_distribution) == \
            ctx.stats["published_knowledge"]
        for got, want in zip(data.department_distribution, expected_dist):
            pct = round(want["knowledge_count"] / ctx.stats["published_knowledge"] * 100, 1)
            assert got.percentage == pytest.approx(pct)

        # ---- 部门使用排行（核心回归：检索量不再恒 0）----
        usage = data.department_usage_ranking
        assert usage.total_departments == ctx.stats["total_departments"]
        assert usage.active_departments == 2  # dept_a / dept_b；幽灵部门被过滤
        assert usage.zero_search_departments_30d == max(
            0, ctx.stats["total_departments"] - 2
        )
        ranking = {r.department: r for r in usage.ranking}
        assert ctx.dept_a in ranking and ctx.dept_b in ranking
        assert _GHOST_DEPT not in ranking
        assert ranking[ctx.dept_a].search_count == 2
        assert ranking[ctx.dept_b].search_count == 2
        assert ranking[ctx.dept_a].citation_count == 2  # t1 + t2 均引用 doc_a
        assert ranking[ctx.dept_b].citation_count == 1  # 仅 t2 引用 doc_b
        assert usage.ranking[0].department == ctx.dept_a

        # ---- 高频引用（真实 KB 文档元数据 join）----
        assert [i.knowledge_name for i in data.top_cited_knowledge] == [
            ctx.doc_a["title"], ctx.doc_b["title"],
        ]
        assert [i.citation_count for i in data.top_cited_knowledge] == [2, 1]
        assert [i.unique_user_count for i in data.top_cited_knowledge] == [2, 1]
        assert data.top_cited_knowledge[0].department == ctx.dept_a
        assert data.top_cited_knowledge[1].department == ctx.dept_b
        assert data.top_cited_knowledge[0].last_updated == \
            (ctx.doc_a.get("updated_at") or "")

        # ---- 知识缺口（真实 KB 名称映射）----
        assert len(data.knowledge_gaps) == 1
        assert data.knowledge_gaps[0].target_kb == ctx.kb_map[ctx.kb_a]

        # ---- 分页：7 trace / 2 页 → 至少请求过 page=2 ----
        trace_pages = [
            qs.get("page", ["1"])[0]
            for path, qs in lf.requests if path == "/api/public/traces"
        ]
        assert "2" in trace_pages

        # ---- 缓存：重复调用不重新拉取；invalidate 后重查 ----
        before = len(lf.requests)
        await build_dashboard_data(gaps)
        assert len(lf.requests) == before
        invalidate_dashboard_cache()
        await build_dashboard_data(gaps)
        assert len(lf.requests) > before


def test_kb_overview_route_end_to_end(monkeypatch):
    """GET /dashboard/kb-overview 走完整路由 + 真实 KB + 假 Langfuse。"""
    ctx = _discover_local_kb()
    traces, observations = _build_traces(ctx)
    with _FakeLangfuseServer(traces, observations) as lf:
        _configure(monkeypatch, lf)
        monkeypatch.setattr(
            dashboard_route, "get_user_permissions",
            AsyncMock(return_value={
                "permissions": {"agent_whitelist": [{"name": "金科制度问答"}]},
            }),
        )
        app = FastAPI()
        app.include_router(dashboard_route.router)
        app.state.redis_client = MagicMock()
        app.state.regulations_gap_dao = _GapDao([])
        client = TestClient(app)

        token = create_access_token({"user_id": "u1", "department": ctx.dept_a})
        resp = client.get(
            "/dashboard/kb-overview",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        data = body["data"]
        assert data["overview"]["valid_search_count"] == 6
        assert data["overview"]["published_knowledge"] == ctx.stats["published_knowledge"]
        ranking = {r["department"]: r for r in data["department_usage_ranking"]["ranking"]}
        assert ranking[ctx.dept_a]["search_count"] == 2
        assert data["department_usage_ranking"]["active_departments"] == 2
