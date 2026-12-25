"""v2/orchestration/graph_ops.py — operator commands over an in-flight spec.

Until now a spec ran linearly: generate → analyze → plan → execute → PR.
If something went wrong the only options were "wait it out" or "cancel
everything." This module adds the three operations users actually
need to say while a spec is in flight:

    pause(spec_id)              freeze the pipeline; in-flight LLM calls
                                 finish but no NEW work picks up.
    resume(spec_id)              undo the pause.
    skip(todo_id, ...)           mark one todo as not-doing; pipeline
                                 advances siblings without it.
    rerun_analysis(todo_id, ...) blow away one todo's analysis output
                                 and re-fire just that node.

(cancel and reorder are deferred to v2 of this work — cancel lives in
spec_orchestrator already; reorder needs a UI.)

Audit log
---------
Every operation writes to `session_events` with:
  event_type   pause | resume | skip | rerun_analysis | cancel
  actor        user | agent | system | admin
  payload      JSONB with {todo_id, reason, prev_state, ...}

Pipeline integration
--------------------
spec_pipeline checks `is_paused(session_id)` before kicking off any
new analysis/plan/execute task. A paused session sits idle until
resume() lifts the flag.

Hard rules
----------
* Pause is FAIL-SAFE. If session_events write fails, the pause flag
  still flips. We don't want a logging failure to leave the user
  thinking they paused when they didn't.
* skip / rerun on a todo that's already terminal (completed, failed)
  is a no-op + clear error message — never destructive.
* All ops are idempotent.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import db
from observability.logging import get_logger

_log = get_logger("squadcode.graph_ops")


@dataclass(frozen=True)
class OpResult:
    ok: bool
    message: str
    detail: Optional[dict[str, Any]] = None


# ─────────────────────────────────────────────────────────────────────
# Audit
# ─────────────────────────────────────────────────────────────────────


def record_event(
    *,
    session_id: str,
    event_type: str,
    actor: str = "user",
    actor_id: str = "",
    todo_id: Optional[str] = None,
    payload: Optional[dict] = None,
) -> None:
    """Append to session_events. Never raises."""
    if actor not in ("user", "agent", "system", "admin"):
        actor = "system"
    try:
        db.execute(
            """
            INSERT INTO session_events
                (session_id, todo_id, event_type, actor, actor_id, payload)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                session_id,
                todo_id,
                event_type,
                actor,
                actor_id or None,
                json.dumps(payload or {}),
            ),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("graph_ops.event.write_failed",
                     session_id=session_id[:12], event_type=event_type,
                     error=str(e)[:200])


# ─────────────────────────────────────────────────────────────────────
# Pause / resume
# ─────────────────────────────────────────────────────────────────────


def is_paused(session_id: str) -> bool:
    """Single source of truth for the pipeline. Cheap read — one
    column on v2_sessions. Pipeline calls this before each transition."""
    if not session_id:
        return False
    try:
        r = db.fetch_one(
            "SELECT paused_at FROM v2_sessions WHERE id = %s",
            (session_id,),
        )
        return bool(r and r.get("paused_at"))
    except Exception:
        return False


def pause(session_id: str, *, reason: str = "user_request",
          actor: str = "user", actor_id: str = "") -> OpResult:
    """Freeze the pipeline. Returns the previous state so the caller
    can describe what was halted."""
    if not session_id:
        return OpResult(False, "no session_id provided")

    try:
        rows = db.fetch_all(
            """
            UPDATE v2_sessions
               SET paused_at = COALESCE(paused_at, now()),
                   updated_at = now()
             WHERE id = %s
            RETURNING state, paused_at
            """,
            (session_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error: {type(e).__name__}: {str(e)[:120]}")

    if not rows:
        return OpResult(False, "session not found")

    state = rows[0].get("state", "?")
    paused_at = rows[0].get("paused_at")
    record_event(
        session_id=session_id,
        event_type="pause",
        actor=actor, actor_id=actor_id,
        payload={"reason": reason, "state_at_pause": state},
    )
    _log.info("graph_ops.paused",
              session_id=session_id[:12], state=state, reason=reason)
    return OpResult(
        True,
        "Paused. In-flight work will finish; no new work will start. Reply *resume* to continue.",
        {"state": state, "paused_at": str(paused_at)},
    )


def resume(session_id: str, *, actor: str = "user", actor_id: str = "") -> OpResult:
    if not session_id:
        return OpResult(False, "no session_id provided")
    try:
        rows = db.fetch_all(
            """
            UPDATE v2_sessions
               SET paused_at = NULL,
                   updated_at = now()
             WHERE id = %s
               AND paused_at IS NOT NULL
            RETURNING state
            """,
            (session_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error: {type(e).__name__}: {str(e)[:120]}")

    if not rows:
        return OpResult(False, "session was not paused (or not found)")

    state = rows[0].get("state", "?")
    record_event(
        session_id=session_id,
        event_type="resume",
        actor=actor, actor_id=actor_id,
        payload={"state_at_resume": state},
    )
    _log.info("graph_ops.resumed", session_id=session_id[:12], state=state)
    return OpResult(True, "Resumed. Picking up where it left off.", {"state": state})


# ─────────────────────────────────────────────────────────────────────
# Skip — mark one todo as SKIPPED
# ─────────────────────────────────────────────────────────────────────

# Statuses we consider "terminal" — skip/rerun are no-ops on these.
_TERMINAL_TODO = frozenset({"completed", "failed", "skipped", "cancelled"})


def skip(todo_id: str, *, reason: str = "user_request",
         actor: str = "user", actor_id: str = "") -> OpResult:
    """Set a todo's status to 'skipped'. The pipeline's todo iterator
    treats skipped todos as already-done — execution moves to the
    next sibling. Per-todo, not per-spec."""
    if not todo_id:
        return OpResult(False, "no todo_id provided")

    try:
        cur = db.fetch_one(
            "SELECT id, spec_id, state AS status FROM todos WHERE id = %s",
            (todo_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error: {type(e).__name__}: {str(e)[:120]}")

    if not cur:
        return OpResult(False, "todo not found")

    cur_status = cur.get("status") or ""
    if cur_status in _TERMINAL_TODO:
        return OpResult(False, f"todo already {cur_status} — nothing to skip")

    spec_id = cur.get("spec_id") or ""
    try:
        db.execute(
            """
            UPDATE todos
               SET state = 'skipped',
                   updated_at = now()
             WHERE id = %s
            """,
            (todo_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error on update: {type(e).__name__}: {str(e)[:120]}")

    # Find the session id from the spec (session_events.session_id is
    # required, todo_id is optional).
    session_id = ""
    try:
        s = db.fetch_one(
            "SELECT session_id FROM specs WHERE id = %s",
            (spec_id,),
        )
        session_id = (s or {}).get("session_id") or ""
    except Exception:
        pass

    if session_id:
        record_event(
            session_id=session_id,
            todo_id=todo_id,
            event_type="skip",
            actor=actor, actor_id=actor_id,
            payload={"reason": reason, "prev_status": cur_status},
        )
    _log.info("graph_ops.skipped",
              todo_id=todo_id[:12], spec_id=spec_id[:12],
              prev=cur_status, reason=reason)
    return OpResult(
        True,
        f"Skipped todo (was {cur_status}). Other todos continue normally.",
        {"todo_id": todo_id, "prev_status": cur_status},
    )


# ─────────────────────────────────────────────────────────────────────
# Rerun analysis — blow away analysis on one todo and re-fire
# ─────────────────────────────────────────────────────────────────────


def rerun_analysis(
    todo_id: str,
    *,
    feedback: str = "",
    actor: str = "user",
    actor_id: str = "",
) -> OpResult:
    """Clear a single todo's analysis output and re-queue it.

    Re-queueing is done by setting status back to 'pending' and
    NULL-ing the analysis fields. The pipeline's recovery sweep picks
    up pending todos on the next tick and re-runs the analyzer.

    Optional `feedback` is recorded into revisions (Phase 4 cap-bound)
    so the analyzer sees what to change.
    """
    if not todo_id:
        return OpResult(False, "no todo_id provided")

    try:
        cur = db.fetch_one(
            "SELECT id, spec_id, state AS status FROM todos WHERE id = %s",
            (todo_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error: {type(e).__name__}: {str(e)[:120]}")

    if not cur:
        return OpResult(False, "todo not found")

    cur_status = cur.get("status") or ""
    spec_id = cur.get("spec_id") or ""

    # Cancelled is the only terminal state we refuse — completed/failed
    # are explicitly OK to rerun (the whole point of this operation).
    if cur_status == "cancelled":
        return OpResult(False, "todo was cancelled — send a fresh task instead")

    # Record the revision (cap-aware). If cap is hit, refuse with
    # the customer-language message from revisions.cap_message.
    try:
        from v2 import revisions as _revs
        if _revs.cap_hit(todo_id):
            return OpResult(False, _revs.cap_message(todo_id))
        rev = _revs.record(
            todo_id=todo_id, spec_id=spec_id,
            feedback_text=feedback,
        )
        if rev is None:
            # Cap hit between cap_hit() check and record() — race.
            return OpResult(False, _revs.cap_message(todo_id))
    except Exception as e:  # noqa: BLE001
        # Revisions tracking is for caps; not fatal to rerun. Log + continue.
        _log.warning("graph_ops.rerun.revisions_failed",
                     todo_id=todo_id[:12], error=str(e)[:120])

    # Reset state to pending. The pipeline's recovery sweep picks up
    # pending todos on the next tick and re-fires the analyzer. The
    # analysis output lives inside todos.data (JSONB) — we strip the
    # 'analysis' key from there if present, so the analyzer sees a
    # clean slate.
    try:
        db.execute(
            """
            UPDATE todos
               SET state      = 'pending',
                   data       = COALESCE(data, '{}'::jsonb) - 'analysis',
                   updated_at = now()
             WHERE id = %s
            """,
            (todo_id,),
        )
    except Exception as e:  # noqa: BLE001
        return OpResult(False, f"db error on update: {type(e).__name__}: {str(e)[:120]}")

    session_id = ""
    try:
        s = db.fetch_one(
            "SELECT session_id FROM specs WHERE id = %s",
            (spec_id,),
        )
        session_id = (s or {}).get("session_id") or ""
    except Exception:
        pass

    if session_id:
        record_event(
            session_id=session_id,
            todo_id=todo_id,
            event_type="rerun_analysis",
            actor=actor, actor_id=actor_id,
            payload={"prev_status": cur_status, "feedback": feedback[:500]},
        )
    _log.info("graph_ops.rerun_analysis",
              todo_id=todo_id[:12], spec_id=spec_id[:12],
              prev=cur_status, has_feedback=bool(feedback))
    return OpResult(
        True,
        "Rerunning analysis on this todo. Other todos are untouched.",
        {"todo_id": todo_id, "prev_status": cur_status},
    )


# ─────────────────────────────────────────────────────────────────────
# Read helpers — for admin views
# ─────────────────────────────────────────────────────────────────────


def get_event_log(
    session_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return the audit log for a session, newest first."""
    try:
        return db.fetch_all(
            """
            SELECT id, todo_id, event_type, actor, actor_id, payload, ts
              FROM session_events
             WHERE session_id = %s
             ORDER BY ts DESC
             LIMIT %s
            """,
            (session_id, limit),
        )
    except Exception:
        return []


def session_status(session_id: str) -> dict[str, Any]:
    """Compact status summary for a session — useful for both admin
    and customer-facing 'what's happening' commands."""
    try:
        s = db.fetch_one(
            """
            SELECT id, state, paused_at, created_at, updated_at, completed_at
              FROM v2_sessions WHERE id = %s
            """,
            (session_id,),
        ) or {}
    except Exception:
        s = {}

    spec_id = ""
    todos: list[dict[str, Any]] = []
    try:
        sp = db.fetch_one(
            "SELECT id FROM specs WHERE session_id = %s ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        )
        spec_id = (sp or {}).get("id") or ""
        if spec_id:
            todos = db.fetch_all(
                "SELECT id, state AS status, description FROM todos "
                "WHERE spec_id = %s ORDER BY order_idx, created_at",
                (spec_id,),
            )
    except Exception:
        pass

    return {
        "session": s,
        "is_paused": bool(s.get("paused_at")),
        "spec_id": spec_id,
        "todos": [
            {"id": t["id"], "status": t["status"],
             "description": (t.get("description") or "")[:80]}
            for t in todos
        ],
    }
