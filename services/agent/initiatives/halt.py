"""initiatives/halt.py — is a project step halted (its project paused/cancelled)?

One cached read (SQ_HALT_CACHE_S, default 2 s) shared by the epic message sink
(v2/epics/driver.record_epic_msg), the PR gate (gate_guard.pr_hold) and the task
watcher (v2/orchestration/halt_watch.py). A DB error reads as NOT halted for the
message sink (a message is never lost on a hiccup) — the PR gate fails closed on
its own. 2026-10-29 Acme Funnels: messages kept coming 3 min after a pause.
"""
from __future__ import annotations

import os
import time

from observability.logging import get_logger

log = get_logger(__name__)

HALTED = ("paused", "cancelled", "archived")
_cache: dict = {}


def _ttl() -> float:
    try:
        return max(0.0, float(os.getenv("SQ_HALT_CACHE_S", "2") or 2))
    except ValueError:
        log.debug("halt_bad_cache_s")
        return 2.0


def project_status_of_epic(epic_id) -> str:
    import db  # noqa: PLC0415
    row = db.fetch_one(
        "SELECT i.status FROM epics e JOIN initiatives i ON i.id = e.initiative_id "
        "AND i.tenant_id = e.tenant_id WHERE e.id = %s", (int(epic_id),)) or {}
    return str(row.get("status") or "")


def epic_halted(epic_id, *, status_of=None) -> str:
    """'' = the step may run; else the project status that halts it."""
    if not epic_id:
        return ""
    now = time.time()
    hit = _cache.get(int(epic_id))
    if hit and now - hit[1] < _ttl():
        return hit[0]
    try:
        st = (status_of or project_status_of_epic)(epic_id)
    except Exception as e:  # noqa: BLE001
        log.debug("halt_status_read_failed", epic_id=epic_id, error=type(e).__name__)
        return ""
    why = st if st in HALTED else ""
    _cache[int(epic_id)] = (why, now)
    if len(_cache) > 500:
        for k in [k for k, (_w, t) in _cache.items() if now - t > 60]:
            _cache.pop(k, None)
    return why


def epic_halted_by_phone(phone: str) -> str:
    try:
        from v2.epics import driver  # noqa: PLC0415
        got = driver.parse_epic_phone(phone or "")
    except Exception as e:  # noqa: BLE001
        log.debug("halt_phone_parse_failed", error=type(e).__name__)
        return ""
    return epic_halted(got[0]) if got else ""


def clear() -> None:
    _cache.clear()
