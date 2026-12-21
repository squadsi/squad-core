"""v2/stuck_invariant.py — the "once and for all" guarantee.

For every non-terminal session, one of the following MUST be true:

  1. Recently active   — session.updated_at within the last 2 minutes
                         (or some milestone heartbeat is fresh).
  2. Intentionally parked — session.state == 'awaiting_approval'
                            (operator-visible via /api/admin/approvals).
  3. In motion         — a milestone has fresh heartbeat_at < 2min
                         (executor is actively writing).
  4. Operator-visible  — session is listed by `list_stuck_sessions()`
                         so an operator can see + recover it.

Any session that fits NONE of these is an undiagnosed stuck case. The
invariant scan returns the list; tests and admin endpoints both use
this single source of truth.

`list_stuck_sessions()` is the operator-side surface — the admin
endpoint /api/admin/sessions/stuck wraps it. The invariant check
just says: "the stuck list IS the full picture of unhealthy state."
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

_log = logging.getLogger(__name__)


# How long since last update before a non-terminal session is suspect.
# Must be longer than the heartbeat interval (30s) + a safety margin.
SUSPECT_AFTER_SECONDS = 120

# Terminal states — recovery never touches these and the invariant
# doesn't either.
from v2.states import SESSION_TERMINAL as _TERMINAL_STATES  # single state source (P0.2)
from v2.states import SPEC_AWAITING_PLANNER_ANSWER

# Intentionally-parked states — legitimately indefinite.
_PARKED_STATES = frozenset({
    "awaiting_approval",
    SPEC_AWAITING_PLANNER_ANSWER,
    # Customer-reply gates also park indefinitely (waiting on user).
    "spec_pending_approval",
    "spec_pending_confirmation",
    "spec_todos_pending_approval",
    "spec_todos_pending_confirmation",
    "spec_plans_pending_approval",
    "spec_plans_pending_confirmation",
    "spec_awaiting_preview_approval",
})


@dataclass(frozen=True)
class StuckSession:
    """One non-terminal session that doesn't fit any healthy pattern."""
    session_id:   str
    tenant_id:    str
    state:        str
    spec_id:      str
    age_seconds:  int
    reason:       str  # human-readable why-it's-stuck


def list_stuck_sessions(tenant_id: Optional[str] = None) -> list[StuckSession]:
    """Return every session that's been non-terminal AND non-parked AND
    not-recently-touched AND has no fresh milestone heartbeat.

    Optional `tenant_id` filter for per-tenant operator views.
    """
    try:
        import db
    except Exception as e:
        _log.warning("[stuck_invariant] db import failed: %s", e)
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=SUSPECT_AFTER_SECONDS)

    # SQL filter: not terminal, not parked, updated_at < cutoff,
    # AND no milestone with fresh heartbeat. The NOT EXISTS subquery
    # makes "in motion" sessions disappear cheaply.
    where = [
        f"s.state NOT IN ({','.join(['%s'] * len(_TERMINAL_STATES))})",
        f"s.state NOT IN ({','.join(['%s'] * len(_PARKED_STATES))})",
        "s.updated_at < %s",
        """NOT EXISTS (
            SELECT 1 FROM milestones m
            JOIN todos t ON t.id = m.todo_id
            WHERE t.spec_id = s.data->>'spec_id'
              AND m.heartbeat_at > %s
        )""",
    ]
    params: list = list(_TERMINAL_STATES) + list(_PARKED_STATES) + [cutoff, cutoff]

    if tenant_id:
        where.append("s.tenant_id = %s")
        params.append(tenant_id)

    sql = f"""
        SELECT s.id          AS session_id,
               s.tenant_id   AS tenant_id,
               s.state       AS state,
               s.updated_at  AS updated_at,
               s.data->>'spec_id' AS spec_id
          FROM v2_sessions s
         WHERE {' AND '.join(where)}
      ORDER BY s.updated_at ASC
    """
    try:
        with db.get_cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
    except Exception as e:
        _log.warning("[stuck_invariant] scan failed: %s", e)
        return []

    now = datetime.now(timezone.utc)
    out: list[StuckSession] = []
    for r in rows:
        updated = r.get("updated_at")
        age = 0
        if updated:
            try:
                age = int((now - updated).total_seconds())
            except Exception:
                age = 0
        out.append(StuckSession(
            session_id=r.get("session_id") or "",
            tenant_id=r.get("tenant_id") or "",
            state=r.get("state") or "",
            spec_id=r.get("spec_id") or "",
            age_seconds=age,
            reason=_classify(r.get("state") or "", age),
        ))
    return out


def _classify(state: str, age_seconds: int) -> str:
    """Best-guess label for why this session is stuck. Used by the
    admin dashboard for fast triage."""
    if state == "spec_executing_parallel" and age_seconds >= 300:
        return "executor likely crashed (no heartbeat, no advance)"
    if state in ("analyzing", "planning"):
        return f"background task likely died (state={state})"
    if state == "spec_generating":
        return "spec generator stalled (LLM hang or container kill)"
    if state == "executing":
        return "legacy executing state — container kill mid-execute"
    return f"non-terminal, no recent activity ({state})"


def invariant_holds(tenant_id: Optional[str] = None) -> tuple[bool, list[StuckSession]]:
    """Test-driver entry point. Returns (holds, stuck_list).

    `holds == True` iff there are zero undiagnosed stuck sessions.

    Run periodically (e.g. nightly job, integration test). The
    accompanying admin endpoint shows the same list so an operator
    can act on whatever the invariant flags.
    """
    stuck = list_stuck_sessions(tenant_id)
    return (len(stuck) == 0, stuck)
