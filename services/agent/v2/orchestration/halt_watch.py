"""v2/orchestration/halt_watch.py — a paused / cancelled project step (or a
cancelled session) STOPS within seconds (2026-10-29, Acme Funnels forensics).

The incident: Alex paused the project at 15:55:05. The pause marked step 78's
session + spec cancelled at once, but the pipeline task kept running in the worker
(cooperative `check_cancelled` only fires at an LLM-round boundary) and kept
emitting messages until 15:58:28.

Three guards, one rule ("halted = the session is cancelled/failed/expired, or its
project is paused/cancelled"):
  1. register(session_id, task): every pipeline task started for a session
     (_safe_kickoff_task, _safe_background) is tracked; a per-loop watcher polls
     the DB every SQ_HALT_POLL_S (default 2 s) and task.cancel()s the tasks of a
     halted session (CancelledError unwinds through every `except Exception`).
  2. initiatives/halt.epic_halted: the epic message sink drops every message of a
     halted step (v2/epics/driver.record_epic_msg) — nothing is relayed after a pause.
  3. initiatives/gate_guard.pr_hold: a halted project's step opens no PR (held as
     PR-pending; the PR sweep opens it after resume).
Never raises. Flag SQ_HALT_WATCH = on (default) | off.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.halt_watch")

CANCEL_STATES = frozenset({"cancelled", "failed", "expired", "closed"})
_tasks: dict = {}          # session_id -> set[asyncio.Task]
_watchers: dict = {}       # id(loop) -> watcher task


def enabled() -> bool:
    return (os.getenv("SQ_HALT_WATCH", "on") or "on").strip().lower() not in ("off", "0", "false", "no")


def poll_s() -> float:
    try:
        return max(0.5, float(os.getenv("SQ_HALT_POLL_S", "2") or 2))
    except ValueError:
        _log.debug("halt_watch.bad_poll_s")
        return 2.0


def register(session_id: str, task: Optional[asyncio.Task]) -> None:
    """Track a pipeline task of `session_id`. Never raises."""
    if not (enabled() and session_id and task is not None):
        return
    try:
        bucket = _tasks.setdefault(str(session_id), set())
        bucket.add(task)

        def _done(t, sid=str(session_id)):
            b = _tasks.get(sid)
            if b is not None:
                b.discard(t)
                if not b:
                    _tasks.pop(sid, None)
        task.add_done_callback(_done)
        loop = task.get_loop()
        w = _watchers.get(id(loop))
        if w is None or w.done():
            _watchers[id(loop)] = loop.create_task(_watch())
    except Exception as e:  # noqa: BLE001
        _log.debug("halt_watch.register_failed", error=type(e).__name__)


def _rows(sids: list) -> list:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SELECT id, state, phone FROM v2_sessions WHERE id::text = ANY(%s)", (sids,))
        return [dict(r) for r in cur.fetchall() or []]


def halted_sessions(rows: list, epic_halted=None) -> dict:
    """PURE (given epic_halted). {session_id: why} of the halted ones."""
    if epic_halted is None:
        from initiatives.halt import epic_halted_by_phone as epic_halted  # noqa: PLC0415
    out = {}
    for r in rows or []:
        st = str(r.get("state") or "").lower()
        if st in CANCEL_STATES:
            out[str(r.get("id"))] = f"session {st}"
            continue
        why = epic_halted(str(r.get("phone") or ""))
        if why:
            out[str(r.get("id"))] = f"project {why}"
    return out


def cancel_halted(halted: dict) -> int:
    n = 0
    for sid, why in halted.items():
        for t in list(_tasks.get(sid) or ()):
            if not t.done():
                t.cancel()
                n += 1
        if n:
            _log.warning("halt_watch.cancelled", session_id=sid[:12], why=why)
            try:
                from v2.orchestration import kill_registry  # noqa: PLC0415
                kill_registry.kill_session(sid)
            except Exception as e:  # noqa: BLE001
                _log.debug("halt_watch.kill_signal_failed", error=type(e).__name__)
    return n


async def check_once() -> int:
    sids = [s for s, ts in list(_tasks.items()) if any(not t.done() for t in ts)]
    if not sids:
        return 0
    rows = await asyncio.to_thread(_rows, sids)
    halted = await asyncio.to_thread(halted_sessions, rows)
    return cancel_halted(halted)


async def _watch() -> None:
    idle_since = time.time()
    while True:
        await asyncio.sleep(poll_s())
        if not _tasks:
            if time.time() - idle_since > 300:
                return          # re-created by the next register()
            continue
        idle_since = time.time()
        try:
            await check_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _log.warning("halt_watch.check_failed", error=f"{type(e).__name__}: {str(e)[:120]}")


__all__ = ["register", "check_once", "halted_sessions", "cancel_halted", "enabled"]
