"""v2/revisions.py — bounded revision loop.

Every "revise" action against an analysis or plan creates a row in
the `revisions` table (schema: migration 031). After N rounds against
the same todo, the spec orchestrator should refuse further revisions
and tell the user to either approve or cancel — preventing infinite
"please change X / no I meant Y / actually Z" loops that burn tokens
without converging.

Default cap: 3 rounds per todo. Tenants can raise/lower via env or,
later, a per-tenant column. Counter is per-todo (not per-spec) so
revising todo A and todo B independently each get their own budget.

Hard rules
----------
* The cap is a UX guardrail, NOT a billing meter. Hitting cap doesn't
  fail the spec — it just freezes that one todo at its last analysis
  and prompts the user to commit-or-cancel.
* Cap is checked BEFORE recording the revision (so a refused revise
  doesn't inflate the count).
* On hit, message is plain language for non-technical customers.

Public surface
--------------
  count(todo_id)           -> int                — current round number
  remaining(todo_id)       -> int                — slots left
  cap_hit(todo_id)         -> bool               — convenience
  record(todo_id, spec_id, project_id, feedback, model_used) -> RevisionRow
  abandon(todo_id, reason) -> None               — mark all pending as 'abandoned'
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

import db as _db
from observability.logging import get_logger

_log = get_logger("squadcode.revisions")


# Per-todo cap. 3 rounds is the empirical sweet spot from the early
# 2026-04 MVP traffic — most successful revisions converge in 1-2;
# >3 is almost always the user changing direction (which should be
# a fresh spec, not a revision).
DEFAULT_CAP = int(os.getenv("SQ_REVISION_CAP", "3"))


@dataclass(frozen=True)
class RevisionRow:
    id: int
    todo_id: str
    round_number: int
    feedback_text: str
    status: str


# ─────────────────────────────────────────────────────────────────────
# Read helpers
# ─────────────────────────────────────────────────────────────────────


def count(todo_id: str) -> int:
    """Return the highest `round_number` recorded for this todo, or 0
    if no revisions exist. Counts every status (including abandoned)
    so a user can't dodge the cap by cancelling rounds."""
    if not todo_id:
        return 0
    try:
        row = _db.fetch_one(
            "SELECT COALESCE(MAX(round_number), 0) AS n FROM revisions WHERE todo_id = %s",
            (todo_id,),
        )
        return int(row["n"]) if row else 0
    except Exception as e:
        _log.warning("revisions.count.failed",
                     todo_id=todo_id[:12], error=str(e)[:200])
        return 0


def remaining(todo_id: str, cap: int = DEFAULT_CAP) -> int:
    """How many revisions are still allowed for this todo."""
    used = count(todo_id)
    return max(0, cap - used)


def cap_hit(todo_id: str, cap: int = DEFAULT_CAP) -> bool:
    """True if no more revisions are allowed."""
    return remaining(todo_id, cap) <= 0


# ─────────────────────────────────────────────────────────────────────
# Write — record a revision attempt
# ─────────────────────────────────────────────────────────────────────


def record(
    *,
    todo_id: str,
    spec_id: str,
    feedback_text: str,
    project_id: Optional[str] = None,
    model_used: Optional[str] = None,
    cap: int = DEFAULT_CAP,
) -> Optional[RevisionRow]:
    """Insert a revision row at round N+1. Returns None if cap hit
    (caller should surface the cap message and skip the LLM call).

    Status starts at 'pending'; the orchestrator transitions to
    'executing' / 'completed' / 'failed' / 'abandoned' as the revision
    flows.
    """
    if cap_hit(todo_id, cap):
        _log.info("revisions.cap_hit", todo_id=todo_id[:12], cap=cap)
        return None

    next_round = count(todo_id) + 1
    feedback_text = (feedback_text or "")[:4000]   # column has no hard cap; trim for sanity
    try:
        row = _db.fetch_one(
            """
            INSERT INTO revisions
                (todo_id, spec_id, project_id, round_number, feedback_text, model_used, status)
            VALUES (%s, %s, %s, %s, %s, %s, 'pending')
            RETURNING id, todo_id, round_number, feedback_text, status
            """,
            (todo_id, spec_id, project_id, next_round, feedback_text, model_used),
        )
        if not row:
            return None
        return RevisionRow(
            id=int(row["id"]),
            todo_id=row["todo_id"],
            round_number=int(row["round_number"]),
            feedback_text=row.get("feedback_text") or "",
            status=row["status"],
        )
    except Exception as e:
        _log.error("revisions.record.failed",
                   todo_id=todo_id[:12], error=str(e)[:200])
        return None


def mark_status(rev_id: int, status: str) -> None:
    """Update a revision row's status. Called by the orchestrator when
    it transitions through executing → completed/failed."""
    try:
        _db.execute(
            """
            UPDATE revisions
               SET status        = %s,
                   completed_at  = CASE WHEN %s IN ('completed','failed','abandoned')
                                        THEN now() ELSE completed_at END
             WHERE id = %s
            """,
            (status, status, rev_id),
        )
    except Exception as e:
        _log.warning("revisions.mark_status.failed",
                     rev_id=rev_id, status=status, error=str(e)[:200])


def abandon(todo_id: str, reason: str = "spec_cancelled") -> int:
    """Mark all pending/executing revisions for a todo as 'abandoned'.
    Used when the spec is cancelled or moves past its window. Returns
    the row count touched."""
    try:
        rows = _db.fetch_all(
            """
            UPDATE revisions
               SET status       = 'abandoned',
                   completed_at = now()
             WHERE todo_id = %s
               AND status IN ('pending', 'executing')
            RETURNING id
            """,
            (todo_id,),
        )
        n = len(rows or [])
        if n:
            _log.info("revisions.abandoned",
                      todo_id=todo_id[:12], count=n, reason=reason)
        return n
    except Exception as e:
        _log.warning("revisions.abandon.failed",
                     todo_id=todo_id[:12], error=str(e)[:200])
        return 0


# ─────────────────────────────────────────────────────────────────────
# Customer-facing message helpers
# ─────────────────────────────────────────────────────────────────────


def cap_message(todo_id: str, cap: int = DEFAULT_CAP) -> str:
    """Plain-language explanation of why we won't revise further.
    Per `feedback_acceptance_check_customer_facing.md` — no DevTools /
    CLI / test names. The customer sees this verbatim.
    """
    return (
        f"You've revised this {cap} times. To keep things moving, I'll lock "
        f"this version. Reply *approve* to accept it, *cancel* to drop it, "
        f"or send a fresh task if you want to take a different angle."
    )
