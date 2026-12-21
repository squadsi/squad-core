"""4-status report contract — every stage outcome becomes routable.

A2 (superpowers harvest, 2026-07-13). Pipeline stages previously collapsed
their outcome into milestone status strings plus scattered data keys
(`no_diff`, `awaiting_user_input`, `exec_status`, `last_error`, …) — a zombie
was just "a status that never moved". This module gives every milestone
terminal write ONE canonical report status on the event spine:

    DONE                — completed clean.
    DONE_WITH_CONCERNS  — completed, but carrying an honest caveat the operator
                          should see (no_diff, partial executor outcome,
                          verification gated, error text on a complete).
    BLOCKED             — failed/cancelled with a reason; needs intervention or
                          re-planning, NOT a silent retry of the same thing.
    NEEDS_CONTEXT       — parked awaiting the customer's answer (ask_user).

Queryable as pipeline_events kind=stage_outcome, detail.report_status. Pure
classifier + one never-raises emit helper; no new tables, no new flags
.
"""
from __future__ import annotations

DONE = "DONE"
DONE_WITH_CONCERNS = "DONE_WITH_CONCERNS"
BLOCKED = "BLOCKED"
NEEDS_CONTEXT = "NEEDS_CONTEXT"

_TERMINAL_MILESTONE_STATUSES = {"complete", "failed", "cancelled", "skipped"}


def classify_report(
    status: str,
    *,
    error: str = "",
    no_diff: bool = False,
    awaiting_user_input: bool = False,
    exec_status: str = "",
    gated_unverified: bool = False,
) -> str | None:
    """Map a milestone terminal write to the 4-status report contract.
    Returns None for non-terminal statuses (planning/executing/generating) —
    those are progress, not a report."""
    s = (status or "").strip().lower()
    if awaiting_user_input:
        return NEEDS_CONTEXT
    if s not in _TERMINAL_MILESTONE_STATUSES:
        return None
    if s in ("failed", "cancelled"):
        return BLOCKED
    # complete / skipped
    concerns = bool(
        no_diff
        or gated_unverified
        or (error or "").strip()
        or (exec_status or "").strip().lower() in ("partial", "blocked")
        or s == "skipped"
    )
    return DONE_WITH_CONCERNS if concerns else DONE


def record_report(
    *,
    report_status: str | None,
    stage: str,
    spec_id: str | None = None,
    session_id: str | None = None,
    milestone_id: str = "",
    detail: dict | None = None,
) -> None:
    """Emit one stage_outcome spine event carrying the report status.
    Never raises; no-op when report_status is None or the spine flag is off."""
    if not report_status:
        return
    try:
        from observability import pipeline_events as _pe  # noqa: PLC0415
        _pe.record(
            _pe.KIND_STAGE_OUTCOME,
            ok=report_status in (DONE, DONE_WITH_CONCERNS, NEEDS_CONTEXT),
            spec_id=spec_id, session_id=session_id, stage=stage,
            detail={"report_status": report_status,
                    "milestone_id": milestone_id, **(detail or {})},
        )
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.report_contract").debug(
            "report emit failed for %s: %s", milestone_id, _e)
