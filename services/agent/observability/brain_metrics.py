"""observability/brain_metrics.py — reads/writes of Squad's code brain (2026-10-29).

Atlas (code index), the code graph (graphify) and the vibe files had NO usage
record: nobody could say whether a subsystem was read by spec-gen / planner /
executor at all (graphify: 0 log lines in 14 days — it was dead and nobody
knew). Every call site now books one hit here; hits are aggregated in-process
and flushed as ONE ``pipeline_events`` row per (subsystem, op, tenant, ok) at
most every SQ_BRAIN_FLUSH_S seconds (default 60), with the count in
detail.n — cheap on the hot path, durable across deploys (Redis is wiped per
deploy, the DB is not). Ops reads them back (api/ops_v2/brain_health.py).

Never raises into the caller.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.brain_metrics")

KIND = "brain"
SUBSYSTEMS = ("atlas", "graph", "vibe", "design")
_lock = threading.Lock()
_pending: dict = {}      # key -> [count, last_detail]
_last_flush: dict = {}   # key -> monotonic ts


def _flush_s() -> float:
    try:
        return float(os.getenv("SQ_BRAIN_FLUSH_S", "60") or 60)
    except ValueError:
        _log.warning("brain_flush_s_invalid")
        return 60.0


def enabled() -> bool:
    return True


def hit(subsystem: str, op: str, *, tenant_id: Optional[str] = None, ok: bool = True,
        n: int = 1, stage: str = "", detail: Optional[dict] = None) -> None:
    """Book `n` uses. subsystem ∈ SUBSYSTEMS; op e.g. read / inject / write / build /
    miss / fail; stage = the consumer (spec_gen, planner, executor, discovery…)."""
    if not subsystem or not op:
        return
    try:
        key = (subsystem, op, stage or "", tenant_id or "", bool(ok))
        now = time.monotonic()
        with _lock:
            cur = _pending.setdefault(key, [0, {}])
            cur[0] += int(n or 1)
            if detail:
                cur[1] = {k: v for k, v in list(detail.items())[:8]}
            last_flush = _last_flush.get(key)  # first hit of a key always flushes
            due = last_flush is None or (now - last_flush) >= _flush_s()
            if due:
                count, last = cur
                _pending.pop(key, None)
                _last_flush[key] = now
        if due:
            _write(key, count, last)
    except Exception as e:  # noqa: BLE001
        _log.debug("brain_metrics.hit_failed", error=f"{type(e).__name__}: {str(e)[:120]}")


def flush_all() -> int:
    """Write every pending aggregate (tests / shutdown). Returns rows written."""
    with _lock:
        items = list(_pending.items())
        _pending.clear()
    for key, (count, last) in items:
        _write(key, count, last)
    return len(items)


def _write(key, count: int, last: dict) -> None:
    subsystem, op, stage, tenant_id, ok = key
    try:
        from psycopg2.extras import Json  # noqa: PLC0415

        import db as _db  # noqa: PLC0415
        _db.execute(
            "INSERT INTO pipeline_events (tenant_id, stage, kind, ok, detail) VALUES (%s, %s, %s, %s, %s)",
            (tenant_id or None, f"{subsystem}.{op}", KIND, ok,
             Json({"n": int(count), "consumer": stage or None, **(last or {})})),
        )
    except Exception as e:  # noqa: BLE001
        _log.debug("brain_metrics.write_failed", error=f"{type(e).__name__}: {str(e)[:120]}")


def summary(hours: int = 24) -> list[dict]:
    """[{stage:'atlas.read', tenant_id, ok, n, last_ts}] for the window (DB)."""
    import db as _db  # noqa: PLC0415
    with _db.get_cursor() as cur:
        cur.execute(
            "SELECT stage, tenant_id, ok, COALESCE(SUM((detail->>'n')::int), 0) AS n, MAX(ts) AS last_ts, "
            "MIN(ts) AS first_ts "
            "FROM pipeline_events WHERE kind = %s AND ts > NOW() - make_interval(hours => %s) "
            "GROUP BY 1, 2, 3", (KIND, int(hours)))
        return [dict(r) for r in (cur.fetchall() or [])]


__all__ = ["KIND", "SUBSYSTEMS", "enabled", "flush_all", "hit", "summary"]
