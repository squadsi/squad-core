"""indexer/heavy_gate.py — ONE heavy (full) re-index at a time, fleet-wide.

2026-10-28 21:30–23:08 prod outage: two FULL re-indexes (atlas_freshness on
proj_e33fb2b + a delta that fell back to full on the 2616-file acmev1)
ran concurrently in the worker next to step pipelines + spec-gen. The 8 GB
host (no swap) went from 2.5 GB used to page-cache thrash in ten minutes.

This gate serialises the HEAVY ones: a full re-index (or a delta so large it is
effectively one, > SQ_HEAVY_INDEX_DELTA_FILES changed files) must hold a
Postgres session advisory lock for its whole scan → embed → atlas run.

  * Queued, never dropped: a second heavy re-index WAITS (polls every
    SQ_HEAVY_INDEX_POLL_S) and runs as soon as the first finishes. It has
    already cloned (the clone is what tells us full-vs-delta) and holds no
    file contents while it waits.
  * The lock lives on a DEDICATED autocommit connection (never a pooled one —
    a pooled connection returned with the lock still held would leak it). If
    the holder dies (worker deadman os._exit, container OOM kill) Postgres
    drops the session and the lock with it: no zombie lock.
  * Fail-open, loudly: DB unreachable / lock query error / waited longer than
    SQ_HEAVY_INDEX_MAX_WAIT_S (default 2 h) → the index proceeds and an
    "index.heavy_gate_fail_open" event + log line says why. The worker's
    memory cap (docker-compose.yml mem_limit) bounds the damage of that path.
  *

Cross-process (agent in-process fallback + worker + background.jobs poller)
and cross-thread (each acquire opens its own session) by construction.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_slog = get_logger("indexer.heavy_gate")

# Stable bigint key for pg_advisory_lock — "heavy index" (do not reuse).
HEAVY_INDEX_LOCK_KEY = 0x5C1D3A11

_OFF = {"0", "false", "no", "off"}


def enabled() -> bool:
    return True


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        _slog.warning("heavy_index_env_invalid", name=name)
        return default


def max_wait_s() -> int:
    return max(0, _int_env("SQ_HEAVY_INDEX_MAX_WAIT_S", 7200))


def poll_s() -> float:
    return float(max(1, _int_env("SQ_HEAVY_INDEX_POLL_S", 15)))


def delta_heavy_threshold() -> int:
    """A delta touching more files than this is treated as heavy too."""
    return max(1, _int_env("SQ_HEAVY_INDEX_DELTA_FILES", 400))


def is_heavy(full_reason: Optional[str], delta_mode: bool,
             changed_count: int) -> bool:
    """Full re-index → heavy. Delta → heavy only when it is huge."""
    if full_reason:
        return True
    if delta_mode:
        return changed_count > delta_heavy_threshold()
    return True  # neither full nor delta decided → be conservative


def _default_connect():
    import psycopg2  # noqa: PLC0415

    import db  # noqa: PLC0415
    dsn = getattr(db, "DATABASE_URL", None) or os.getenv("DATABASE_URL", "")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set")
    conn = psycopg2.connect(dsn, connect_timeout=10,
                            application_name="sq-heavy-index-gate")
    conn.autocommit = True
    return conn


class HeavySlot:
    """Handle returned by acquire(); release() is idempotent and never raises."""

    def __init__(self, conn: Any, state: str, waited_s: float = 0.0):
        self._conn = conn
        # held | disabled | fail_open_db | fail_open_timeout | fail_open_error
        self.state = state
        self.waited_s = waited_s

    @property
    def held(self) -> bool:
        return self.state == "held" and self._conn is not None

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            cur = conn.cursor()
            cur.execute("SELECT pg_advisory_unlock(%s)", (HEAVY_INDEX_LOCK_KEY,))
        except Exception as e:  # noqa: BLE001 — closing the session releases it anyway
            _slog.warning("heavy_index_unlock_failed", error=type(e).__name__)
        _close(conn)

    def __enter__(self) -> "HeavySlot":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _close(conn) -> None:
    try:
        conn.close()
    except Exception as e:  # noqa: BLE001
        _slog.warning("heavy_index_conn_close_failed", error=type(e).__name__)


def _try_lock(conn) -> bool:
    cur = conn.cursor()
    cur.execute("SELECT pg_try_advisory_lock(%s)", (HEAVY_INDEX_LOCK_KEY,))
    row = cur.fetchone()
    if isinstance(row, dict):
        return bool(next(iter(row.values()), False))
    return bool(row[0]) if row else False


def acquire(project_id: str, repo_name: str, reason: str, *,
            ev: Optional[Callable[..., Any]] = None,
            log: Optional[Callable[[str], Any]] = None,
            connect: Callable[[], Any] = _default_connect,
            sleep: Callable[[float], Any] = time.sleep,
            clock: Callable[[], float] = time.monotonic) -> HeavySlot:
    """Block until this process holds the heavy-index slot (or fail open).

    Never raises. Call .release() (or use as a context manager) when the heavy
    work is done."""
    def emit(msg: str) -> None:
        _slog.info("heavy_index", project=project_id[:14], repo=repo_name, detail=msg)
        if log is not None:
            try:
                log(f"[heavy_index] {msg}")
            except Exception as e:  # noqa: BLE001
                _slog.warning("heavy_index_log_cb_failed", error=type(e).__name__)

    def _ev(kind: str, message: str, level: str = "info", **details) -> None:
        if ev is None:
            return
        try:
            ev(project_id, kind, repo_name=repo_name, level=level,
               message=message, details={"reason": reason, **details})
        except Exception as e:  # noqa: BLE001
            _slog.warning("heavy_index_event_failed", kind=kind, error=type(e).__name__)
    try:
        conn = connect()
    except Exception as e:  # noqa: BLE001
        emit(f"gate FAIL-OPEN (db connect: {type(e).__name__}) — running heavy re-index unserialised")
        _ev("index.heavy_gate_fail_open", "Heavy re-index gate unavailable (DB) — running anyway",
            level="warn", cause="db_connect")
        return HeavySlot(None, "fail_open_db")

    start = clock()
    announced = False
    limit = max_wait_s()
    while True:
        try:
            got = _try_lock(conn)
        except Exception as e:  # noqa: BLE001
            _close(conn)
            emit(f"gate FAIL-OPEN (lock query: {type(e).__name__})")
            _ev("index.heavy_gate_fail_open", "Heavy re-index gate errored — running anyway",
                level="warn", cause="lock_error")
            return HeavySlot(None, "fail_open_error", clock() - start)
        waited = clock() - start
        if got:
            if announced:
                emit(f"slot acquired after {int(waited)}s queued ({reason})")
                _ev("index.heavy_slot_acquired",
                    f"Heavy re-index slot acquired after {int(waited)}s in queue",
                    waited_s=int(waited))
            return HeavySlot(conn, "held", waited)
        if not announced:
            announced = True
            emit(f"another heavy re-index is running — QUEUED ({reason})")
            _ev("index.heavy_queued",
                "Another full re-index is running — queued (one heavy re-index at a time)")
        if waited >= limit:
            _close(conn)
            emit(f"gate FAIL-OPEN: waited {int(waited)}s > SQ_HEAVY_INDEX_MAX_WAIT_S={limit}")
            _ev("index.heavy_gate_fail_open",
                f"Waited {int(waited)}s for the heavy re-index slot — running anyway",
                level="warn", cause="max_wait", waited_s=int(waited))
            return HeavySlot(None, "fail_open_timeout", waited)
        sleep(poll_s())


def acquire_if_heavy(project_id: str, repo_name: str, full_reason: Optional[str],
                     delta_mode: bool, changed_count: int, **kw) -> Optional[HeavySlot]:
    """acquire() only for a heavy re-index (full, or a delta over the
    threshold); None for a light delta. Never raises."""
    if not is_heavy(full_reason, delta_mode, changed_count):
        return None
    return acquire(project_id, repo_name,
                   full_reason or f"large delta ({changed_count} files)", **kw)


__all__ = [
    "HEAVY_INDEX_LOCK_KEY", "HeavySlot", "acquire", "acquire_if_heavy", "enabled", "is_heavy",
    "max_wait_s", "poll_s", "delta_heavy_threshold",
]
