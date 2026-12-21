"""Retry-ladder escalation for recovery-resumed todos (A2, 2026-07-13).

The escalation ladder rule: a failed attempt is NEVER re-dispatched to the
same model with the same input — each retry climbs one rung of the stage's
model chain. The per-todo auto-retry driver honors this by bumping
`session.data.auto_retry_count[idx]` before re-kickoff (the kickoff derives
the rung from it: attempt N → rung N-1).

The hole this module closes: when the container dies BETWEEN a recorded
failed attempt and the driver's bump ("orphan-mid-retry" — the recovery
sweep's re-kickoff class), `auto_retry_count` still holds the OLD attempt
number, so the recovery re-kickoff re-ran the todo on the SAME rung-0 model
that just failed. Recovery must complete the interrupted scheduling step:
bump the counter to `last_attempt_no + 1` first, so the resumed attempt runs
on the NEXT rung — exactly what the dead driver would have done.
"""
from __future__ import annotations


def bump_rung_for_resume(session: dict, idx: int, last_attempt_no: int) -> int:
    """Set `auto_retry_count[idx]` to `last_attempt_no + 1` (never downward)
    and persist, so a recovery-resumed retry runs on the NEXT model rung
    instead of repeating the failed one. Returns the attempt number the
    resumed run will use. Never raises — on any failure the resume proceeds
    on the old rung (the pre-fix behavior), which is safe just suboptimal."""
    try:
        from v2.orchestration.spec_pipeline_v2 import (  # noqa: PLC0415
            _v2_data_from_session,
            _v2_persist,
        )
        v2 = _v2_data_from_session(session) or {}
        retries = dict(v2.get("auto_retry_count") or {})
        cur = int(retries.get(str(idx), 1) or 1)
        target = max(cur, int(last_attempt_no or 1) + 1)
        if target != cur:
            retries[str(idx)] = target
            v2["auto_retry_count"] = retries
            _v2_persist(session.get("id") or "", v2, session=session)
        return target
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.retry_ladder").warning(
            "rung bump failed for idx=%s (resume proceeds on old rung): %s",
            idx, _e)
        return int(last_attempt_no or 1)
