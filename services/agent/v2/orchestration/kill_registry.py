"""v2/orchestration/kill_registry.py — the ONE session kill/active registry.

Extracted in excellence P0.3 (2026-07-03) from the frozen orchestrators —
and the extraction fixes a REAL latent bug: session_manager.close() wrote
the kill signal into session_orchestrator (V1)'s module-level dict while
the live serial pipeline read session_orchestrator_v2's — two disjoint
registries, so the in-memory instant-kill fast path never fired and
cancellation only worked through the slower DB fallback. One registry now.

API (old underscore names kept as aliases for drop-in imports):
  kill_session(sid)            — instant kill signal, bounded FIFO
  is_session_active(sid)       — kill signal → tiny TTL cache → DB
  invalidate_session_cache(sid)
  notify_requester_on_close(sid, status, wa_send_func=None)
"""
from __future__ import annotations

import asyncio
import os
import re
import time

from v2.states import SESSION_TERMINAL

# ── The single registry ──────────────────────────────────────────────────

_KILLED_SESSIONS_MAX = int(os.getenv("KILLED_SESSIONS_MAX", "500"))
_killed_sessions: dict[str, None] = {}  # insertion-ordered bounded FIFO

_SESSION_ACTIVE_CACHE_TTL = 3  # seconds — DB at most every 3s per session
_session_active_cache: dict[str, tuple[bool, float]] = {}


def kill_session(session_id: str) -> None:
    """Instant kill — background tasks see this immediately, no DB delay.

    Bounded FIFO so no kill signal ever disappears unexpectedly;
    re-killing moves the id to the end so it survives eviction longer."""
    _killed_sessions.pop(session_id, None)
    _killed_sessions[session_id] = None
    _session_active_cache.pop(session_id, None)
    _evicted = 0
    while len(_killed_sessions) > _KILLED_SESSIONS_MAX:
        del _killed_sessions[next(iter(_killed_sessions))]
        _evicted += 1
    if _evicted:
        print(f"[kill] evicted {_evicted} old kill signal(s); "
              f"queue={len(_killed_sessions)}/{_KILLED_SESSIONS_MAX}",
              flush=True)


def invalidate_session_cache(session_id: str) -> None:
    """Call when session state changes to force immediate re-check."""
    _session_active_cache.pop(session_id, None)


def is_session_active(session_id: str) -> bool:
    """Kill signal first (no cache, no DB), then TTL cache, then DB state."""
    if session_id in _killed_sessions:
        return False
    cached = _session_active_cache.get(session_id)
    if cached:
        _active, _checked = cached
        if time.time() - _checked < _SESSION_ACTIVE_CACHE_TTL:
            return _active
    import db as _db
    sess = _db.get_v2_session_by_id(session_id)
    if not sess:
        _session_active_cache[session_id] = (False, time.time())
        return False
    active = sess.get("state", "") not in SESSION_TERMINAL
    _session_active_cache[session_id] = (active, time.time())
    if len(_session_active_cache) > 50:
        _cutoff = time.time() - 60
        for k in [k for k, (_, t) in _session_active_cache.items()
                  if t < _cutoff]:
            _session_active_cache.pop(k, None)
    return active


def notify_requester_on_close(session_id: str, status: str,
                              wa_send_func=None) -> None:
    """If this session was routed from a non-technical user, notify them
    and close their shadow session. Ported verbatim from the frozen V1
    orchestrator (P0.3); never raises."""
    try:
        import db as _db
        sess = _db.get_v2_session_by_id(session_id)
        if not sess:
            return
        ctx = sess.get("context_summary") or ""
        match = re.search(r"\[requester:(\d+)\]", ctx)
        if not match:
            return
        requester_phone = match.group(1)

        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions SET state = %s, updated_at = NOW()
                WHERE parent_session_id = %s
                  AND state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                RETURNING id
                """,
                (status, session_id),
            )
            for r in cur.fetchall():
                invalidate_session_cache(r["id"])

        if status == "completed":
            msg = "Your task has been completed successfully!"
        elif status == "failed":
            msg = "Your task could not be completed. The team has been notified."
        elif status == "cancelled":
            msg = "Your task has been cancelled."
        else:
            return
        try:
            if wa_send_func:
                asyncio.create_task(
                    wa_send_func(requester_phone, msg, "web",
                                 requester_phone))
            else:
                from shared import wa_send as _ws
                asyncio.create_task(_ws(requester_phone, msg))
        except RuntimeError:
            # No running loop (sync/worker context). The DB close above
            # already happened; the ping is best-effort — same behavior
            # as the V1 original, just without the noisy traceback.
            pass
    except Exception as _e:  # noqa: BLE001
        print(f"[notify_requester] Failed: {_e}", flush=True)


# Diff-minimal aliases for the historical underscore names.
_kill_session = kill_session
_is_session_active = is_session_active
_invalidate_session_cache = invalidate_session_cache
_notify_requester_on_close = notify_requester_on_close

__all__ = [
    "kill_session", "is_session_active", "invalidate_session_cache",
    "notify_requester_on_close",
    "_kill_session", "_is_session_active", "_invalidate_session_cache",
    "_notify_requester_on_close",
]
