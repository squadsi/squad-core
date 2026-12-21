"""initiatives/timestamps.py — spec lifecycle timestamps (R5.5).

specs.started_at / finished_at / pr_opened_at / merged_at (alembic 089) are
stamped at the REAL lifecycle chokepoints:

  started_at    first time the spec enters `executing`       (v2/spec.update_spec)
  finished_at   every time the spec lands in a terminal state     (v2/spec.update_spec)
                (a reopened spec that finishes again gets the newer time)
  pr_opened_at  first time one of its milestones is written with a PR url
                (v2/spec.update_milestone_status)
  merged_at     a PR of the spec merges — GitHub pull_request webhook (latest
                merge wins, so a multi-PR spec ends at its LAST merge) and the
                epics merge_watch poll (first stamp only; webhook is primary)

Contract: these are telemetry for the Projects timeline — they must never
break the write they ride on. Each stamp is ONE separate, idempotent UPDATE in
its own cursor; any error (column missing on an old schema, DB hiccup) is
logged and swallowed.
projects (specs is an existing table; R9.2 covers the NEW tables).
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

# Mirrors v2.states.SPEC_TERMINAL (imported lazily to keep this module light).
_STARTED_STATE = "executing"

_SQL_STARTED = (
    "UPDATE specs SET started_at = NOW() "
    "WHERE id = %s AND started_at IS NULL"
)
_SQL_FINISHED = "UPDATE specs SET finished_at = NOW() WHERE id = %s"
# milestone → spec: spec-flow milestones parent under a todo (milestones.todo_id
# → todos.spec_id; migration 026). The legacy milestones table is READ here,
# never written (R2.5).
_SQL_PR_OPENED = (
    "UPDATE specs SET pr_opened_at = NOW() "
    "WHERE pr_opened_at IS NULL AND id = ("
    " SELECT t.spec_id FROM milestones m JOIN todos t ON t.id = m.todo_id"
    " WHERE m.id = %s LIMIT 1)"
)
_SQL_MERGED_BY_PR = (
    "UPDATE specs SET merged_at = COALESCE(merged_at, NOW()), "
    " pr_opened_at = COALESCE(pr_opened_at, NOW()) "
    "WHERE id IN ("
    " SELECT DISTINCT t.spec_id FROM milestones m JOIN todos t ON t.id = m.todo_id"
    " WHERE m.pr_url = %s)"
)
_SQL_MERGED_BY_SPEC = (
    "UPDATE specs SET merged_at = NOW() WHERE id = %s AND merged_at IS NULL"
)


def enabled() -> bool:
    return True


def _run(sql: str, arg: str, what: str) -> int:
    """Execute one stamp; returns rowcount, 0 on any failure. Never raises."""
    if not arg:
        return 0
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(sql, (arg,))
            return int(cur.rowcount or 0)
    except Exception as e:  # telemetry must never break the write it rides on
        log.warning("spec_timestamp_stamp_failed", what=what, error=repr(e)[:300])
        return 0


def _terminal_states() -> frozenset:
    from v2.states import SPEC_TERMINAL  # noqa: PLC0415
    return SPEC_TERMINAL


def stamp_spec_state(spec_id: str, new_state: Optional[str]) -> int:
    """Called by update_spec after a state write landed."""
    st = (new_state or "").strip().lower()
    if st == _STARTED_STATE:
        return _run(_SQL_STARTED, spec_id, "started")
    try:
        terminal = st in _terminal_states()
    except Exception as e:  # import problem → skip, never raise
        log.warning("spec_timestamp_states_unavailable", error=repr(e)[:200])
        return 0
    if terminal:
        return _run(_SQL_FINISHED, spec_id, "finished")
    return 0


def stamp_pr_opened_for_milestone(milestone_id: str) -> int:
    """Called by update_milestone_status when a PR url is written."""
    return _run(_SQL_PR_OPENED, milestone_id, "pr_opened")


def stamp_merged_for_pr_url(pr_url: str) -> int:
    """GitHub pull_request closed+merged webhook → every spec owning that PR."""
    return _run(_SQL_MERGED_BY_PR, (pr_url or "").strip(), "merged_webhook")


def stamp_merged_for_spec(spec_id: str) -> int:
    """Epics merge_watch: all PRs of an epic-spec merged (first stamp only)."""
    return _run(_SQL_MERGED_BY_SPEC, spec_id, "merged_watch")
