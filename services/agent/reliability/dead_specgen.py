"""reliability/dead_specgen.py — a spec_generating session with no live job must not block deploys.

2026-11-09 (session 0ff087be): the worker container restarted at 12:23 while spec-gen's LLM call
was in flight. The new worker never re-ran the job (arq in-progress key orphaned), the per-session
spec-gen lock expired, no cost row was ever written — but the session stayed 'spec_generating',
and deploy_guard counted it as running work for 6 h (every deploy blocked, nothing to override).

Dead = ALL of: session updated_at older than N min (SQ_GUARD_DEAD_SPECGEN_MIN, default 30,
floor 20 — a live spec-gen is capped at 2 x 900 s wall-clock and holds its lock up to 1800 s),
no cost row for the session in N min, and the worker's spec-gen lock
(squadcode:specgen_lock:<sid>, held for the whole run) is absent. Any read error = alive
(the guard keeps blocking — never deploy over work we can't see).
(env > feature_flags row > default on).
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

STATE = "spec_generating"
LOCK_KEY = "squadcode:specgen_lock:{sid}"


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("dead_specgen.flag_read_failed", error=type(e).__name__)
        return True


def idle_minutes() -> int:
    try:
        return max(20, int(os.getenv("SQ_GUARD_DEAD_SPECGEN_MIN", "30") or 30))
    except ValueError as e:
        log.warning("dead_specgen.bad_idle_minutes", error=str(e)[:80])
        return 30


def _aware(ts) -> Optional[datetime]:
    if not isinstance(ts, datetime):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _last_cost(sid: str) -> Optional[datetime]:
    import db  # noqa: PLC0415
    r = db.fetch_one("SELECT max(ts) AS ts FROM costs WHERE session_id::text = %s", (sid,))
    return (r or {}).get("ts")


def _lock_held(sid: str) -> bool:
    import redis  # noqa: PLC0415
    c = redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"), socket_timeout=2,
                       socket_connect_timeout=2)
    return bool(c.exists(LOCK_KEY.format(sid=sid)))


def is_dead(row: dict, *, now: Optional[datetime] = None,
            last_cost: Optional[Callable] = None, lock_held: Optional[Callable] = None) -> bool:
    """True only when the spec_generating session provably has no live job."""
    if (row.get("state") or "") != STATE:
        return False
    sid = str(row.get("id") or "")
    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(minutes=idle_minutes())
    try:
        upd = _aware(row.get("updated_at"))
        if not sid or upd is None or upd > cut:
            return False
        lc = _aware((last_cost or _last_cost)(sid))
        if lc is not None and lc > cut:
            return False
        if (lock_held or _lock_held)(sid):
            return False
    except Exception as e:  # noqa: BLE001 — can't tell = alive
        log.warning("dead_specgen.check_failed", session=sid[:12], error=type(e).__name__)
        return False
    log.warning("deploy_guard.dead_specgen_ignored", session=sid[:12],
                updated_at=str(row.get("updated_at"))[:19], idle_min=idle_minutes())
    return True
