"""日志初始化：JSON 结构化输出 + trace 上下文自动注入 + 级别可配。

解决三件事：
1. 无 basicConfig 导致默认 WARNING+ 生效，线上所有 logger.info 静默丢弃；
2. 日志无 trace_id，无法与 Langfuse trace 互跳，并发下多条日志无法归组；
3. 无 JSON schema、无落盘，无法被日志系统采集聚合。
"""
import json
import logging
import os
import socket
import sys
from datetime import datetime, timedelta, timezone

from app.utils.trace_context import (
    get_session_id, get_span_id, get_trace_id, get_user_id,
)

# 日志统一使用北京时间（+08:00），与业务库时间（SET time_zone='+08:00'）
# 对齐：容器默认 UTC 时，JSON @timestamp / 按天切文件日期 / 控制台
# asctime 仍然都是北京时间。
_BEIJING_TZ = timezone(timedelta(hours=8))


def _beijing_converter(seconds: float):
    """logging.Formatter.converter：把 asctime 渲染为北京时间。"""
    return datetime.fromtimestamp(seconds, _BEIJING_TZ).timetuple()


class TraceJsonFormatter(logging.Formatter):
    """一行一个 JSON，自动注入 trace 上下文字段。"""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "@timestamp": datetime.fromtimestamp(
                record.created, tz=_BEIJING_TZ
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in (
            ("traceId", get_trace_id()),
            ("spanId", get_span_id()),
            ("sessionId", get_session_id()),
            ("userId", get_user_id()),
        ):
            if value:
                payload[key] = value
        biz = getattr(record, "biz", None)
        if isinstance(biz, dict):
            payload["biz"] = biz
        if record.exc_info:
            payload["stackTrace"] = self.formatException(record.exc_info)
        try:
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            payload["biz"] = str(biz)
            return json.dumps(payload, ensure_ascii=False, default=str)


class DailyJsonFileHandler(logging.FileHandler):
    """按天切分、文件名带日期的 JSON 行日志 handler。

    文件名固定为 ``<pod名>-<YYYY-MM-DD>.log``，跨天自动切换文件并按
    ``LOG_BACKUP_DAYS`` 清理旧文件。每个 Pod 只写自己的文件，避免多副本
    共享卷时 ``TimedRotatingFileHandler`` 的轮转竞争（重命名互踩、误删、
    句柄错位）。
    """

    def __init__(self, log_dir: str, prefix: str, backup_days: int) -> None:
        self._log_dir = log_dir
        self._prefix = prefix
        self._backup_days = backup_days
        self._day = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d")
        super().__init__(self._current_path(), encoding="utf-8")

    def _current_path(self) -> str:
        return os.path.join(self._log_dir, f"{self._prefix}-{self._day}.log")

    def emit(self, record: logging.LogRecord) -> None:
        day = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self.close()
            self.baseFilename = os.path.abspath(self._current_path())
            self.stream = self._open()
            self._purge_old()
        super().emit(record)

    def _purge_old(self) -> None:
        if self._backup_days <= 0:
            return
        cutoff = datetime.now(_BEIJING_TZ) - timedelta(days=self._backup_days)
        prefix = f"{self._prefix}-"
        try:
            names = os.listdir(self._log_dir)
        except OSError:
            return
        for name in names:
            if not (name.startswith(prefix) and name.endswith(".log")):
                continue
            path = os.path.join(self._log_dir, name)
            if os.path.abspath(path) == os.path.abspath(self.baseFilename):
                continue
            try:
                if datetime.fromtimestamp(
                    os.path.getmtime(path), _BEIJING_TZ
                ) < cutoff:
                    os.remove(path)
            except OSError:
                pass


class CrossContextDetachFilter(logging.Filter):
    """仅过滤 OTel 已捕获的跨 Context detach 错误，保留其他 ERROR。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "opentelemetry.context" or record.getMessage() != "Failed to detach context":
            return True
        exc = record.exc_info[1] if record.exc_info else None
        return not (
            isinstance(exc, ValueError)
            and "was created in a different Context" in str(exc)
        )


def _attach_json_file_handler_to_uvicorn(file_handler: logging.Handler) -> None:
    """把 JSON 文件 handler 挂到 uvicorn 日志器上。

    uvicorn 默认给 ``uvicorn`` / ``uvicorn.access`` 配了独立 handler，且
    ``propagate=False``，访问日志（包含 401/403 等状态码）不会经过 root，
    导致文件日志里看不到任何 HTTP 请求记录。这里复用同一个 handler 补齐：
    - ``uvicorn``：承接 ``uvicorn.error`` 向上传播的记录；
    - ``uvicorn.access``：承接访问日志。
    ``uvicorn.error`` 会传播到 ``uvicorn``，不能重复挂载，否则文件里会写两遍。
    """
    setattr(file_handler, "_observability_json", True)
    for name in ("uvicorn", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        for old in list(uv_logger.handlers):
            if getattr(old, "_observability_json", False):
                uv_logger.removeHandler(old)
                old.close()
        uv_logger.addHandler(file_handler)
        # 显式关闭向上传播：uvicorn 未按默认配置初始化时 propagate=True，
        # 会同时命中 uvicorn -> root 两级 handler，导致同一条日志写 2~3 遍。
        uv_logger.propagate = False


def setup_logging() -> None:
    """在 lifespan 最开始调用。控制台保留可读文本，文件输出 JSON。"""
    level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    console = logging.StreamHandler(sys.stdout)
    console_fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    # 容器默认 UTC：控制台 asctime 也统一为北京时间
    console_fmt.converter = _beijing_converter
    console.setFormatter(console_fmt)
    root.addHandler(console)

    log_dir = os.getenv("LOG_DIR", "logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
        # 多副本共享 RWX 日志卷：按主机名（k8s 下即 Pod 名）分文件，避免多进程
        # 同时轮转同一文件互踩导致丢日志。文件名 <pod名>-<YYYY-MM-DD>.log，
        # 跨天自动切换并按 LOG_BACKUP_DAYS 清理旧文件。
        host = socket.gethostname() or "unknown"
        file_handler = DailyJsonFileHandler(
            log_dir,
            host,
            int(os.getenv("LOG_BACKUP_DAYS", "60")),
        )
        file_handler.setFormatter(TraceJsonFormatter())
        root.addHandler(file_handler)
        _attach_json_file_handler_to_uvicorn(file_handler)
    except Exception:
        root.warning("JSON 日志文件初始化失败，仅保留控制台输出", exc_info=True)

    # WARNING 不会屏蔽 ERROR。OTel 在 detach 内捕获后自行记日志，外层
    # except 无法拦截该日志；仅精确过滤已知跨 Context 错误作为兜底。
    otel_logger = logging.getLogger("opentelemetry.context")
    if not any(isinstance(f, CrossContextDetachFilter) for f in otel_logger.filters):
        otel_logger.addFilter(CrossContextDetachFilter())
    for noisy in ("httpx", "httpcore", "urllib3", "docker", "opentelemetry.context"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
