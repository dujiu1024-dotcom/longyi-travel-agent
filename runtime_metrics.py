"""Small, dependency-free process and SQLite runtime counters.

The counters are intentionally process-local and monotonic.  They describe
this web/worker process, not a cluster-wide total.  SQLite's C busy handler
does not expose every successful wait to Python, so we count observable lock
timeouts/errors and slow statements rather than inventing a wait count.
"""
from __future__ import annotations

import json
import os
import resource
import sqlite3
import threading
import time

_LOCK = threading.Lock()
_STARTED = time.time()
_COUNTERS = {
    "sqlite_slow_statements_total": 0,
    "sqlite_lock_errors_total": 0,
    "sqlite_busy_timeouts_total": 0,
}
_SLOW_SECONDS = float(os.environ.get("SQLITE_SLOW_STATEMENT_SECONDS", "0") or 0)


def slow_statements_enabled() -> bool:
    return _SLOW_SECONDS > 0


def inc(name: str, amount: int = 1) -> None:
    with _LOCK:
        _COUNTERS[name] = int(_COUNTERS.get(name, 0)) + int(amount)


def observe_sqlite_error(exc: BaseException, database: str = "agent") -> None:
    """Classify an sqlite3.OperationalError without recording its SQL/params."""
    if not isinstance(exc, sqlite3.OperationalError):
        return
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        inc("sqlite_lock_errors_total")
        if "timeout" in text:
            inc("sqlite_busy_timeouts_total")


def observe_statement(seconds: float) -> None:
    if slow_statements_enabled() and seconds >= _SLOW_SECONDS:
        inc("sqlite_slow_statements_total")


class _Cursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        started = time.monotonic() if slow_statements_enabled() else 0.0
        try:
            return super().execute(sql, parameters)
        except Exception as exc:
            observe_sqlite_error(exc)
            raise
        finally:
            if started:
                observe_statement(time.monotonic() - started)

    def executemany(self, sql, seq_of_parameters):
        started = time.monotonic() if slow_statements_enabled() else 0.0
        try:
            return super().executemany(sql, seq_of_parameters)
        except Exception as exc:
            observe_sqlite_error(exc)
            raise
        finally:
            if started:
                observe_statement(time.monotonic() - started)


class Connection(sqlite3.Connection):
    """Connection used only for managed agent/payment databases."""

    def cursor(self, factory=None):
        return super().cursor(factory or _Cursor)

    def execute(self, sql, parameters=()):
        started = time.monotonic() if slow_statements_enabled() else 0.0
        try:
            return super().execute(sql, parameters)
        except Exception as exc:
            observe_sqlite_error(exc)
            raise
        finally:
            if started:
                observe_statement(time.monotonic() - started)

    def executemany(self, sql, seq_of_parameters):
        started = time.monotonic() if slow_statements_enabled() else 0.0
        try:
            return super().executemany(sql, seq_of_parameters)
        except Exception as exc:
            observe_sqlite_error(exc)
            raise
        finally:
            if started:
                observe_statement(time.monotonic() - started)


def connect(path: str, *, timeout: float = 30.0) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=timeout, factory=Connection)


def process_snapshot() -> dict:
    rss = None
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        # macOS reports ru_maxrss in bytes; Linux reports KiB.
        rss = int(usage.ru_maxrss if __import__("sys").platform == "darwin"
                  else usage.ru_maxrss * 1024)
    except Exception:
        pass
    with _LOCK:
        counters = dict(_COUNTERS)
    return {
        "pid": os.getpid(),
        "uptime_s": int(time.time() - _STARTED),
        "rss_bytes": rss,
        "sqlite": dict(counters, slow_threshold_s=_SLOW_SECONDS,
                       definition="process-local; lock errors/timeouts are observable "
                                  "failures, not successful C-level busy waits"),
    }


def backup_status(path: str | None = None) -> dict:
    path = path or os.environ.get("BACKUP_STATUS_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "backup-status.json")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        return {
            "ok": bool(doc.get("ok")),
            "last_attempt_at": doc.get("last_attempt_at"),
            "last_success_at": doc.get("last_success_at"),
            "last_push_success_at": doc.get("last_push_success_at"),
            "last_local_archive_at": doc.get("last_local_archive_at"),
            "last_exit_code": doc.get("last_exit_code"),
            "retention_days": doc.get("retention_days"),
            "status_file": path,
        }
    except FileNotFoundError:
        return {"ok": None, "last_success_at": None, "last_push_success_at": None,
                "status_file": path, "note": "no backup status file yet"}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:120]),
                "status_file": path}


def snapshot(include_backup: bool = True) -> dict:
    out = process_snapshot()
    if include_backup:
        out["backup"] = backup_status()
    return out
