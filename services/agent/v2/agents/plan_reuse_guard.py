"""v2/agents/plan_reuse_guard.py — refuse to REUSE a prior plan on retry when
that prior attempt failed at the PLAN stage.

The retry cost-lever ``v2.orchestration.retry_reuse_plan`` reuses a milestone's
stored plan on the FIRST retry (attempt 2) instead of re-deriving it on the
escalated model — sound when attempt 1 failed at EXECUTION (the plan was fine,
only the edit/verify missed). But when attempt 1 failed at PLANNING
(``planner_emitted_empty_plan`` / ``plan_parse_failed``), the milestone's
``plan`` column holds an empty / placeholder plan (substantive JSON, >40 chars,
none of retry_reuse_plan's text markers) while the real error sits in
``data.plan_error``. ``retry_reuse_plan.is_valid_stored_plan`` is text-only and
cannot see that — so it green-lights reuse, ``plan_result_from`` clears the
error, and the first retry hands an empty (no-file) plan to the executor: the
escalated RE-plan the retry was meant to run is skipped and the plan failure is
masked (prod spec_e2824ed654ae4293 — Fireflies wire-up, 14 planning rounds,
hard-failed ``planner_emitted_empty_plan``).

The signal that distinguishes a plan-side failure lives only on the milestone
row (``data.plan_error`` — written atomically with the ``plan`` column by
``_write_milestone_plan`` and cleared on any clean/no_diff/ask_user plan), which
the pipeline call site holds; it is NOT in the plan text, so the guard belongs
here, at the consumer, wrapping the lever. This does NOT stop the planner
emitting empty plans; it restores the DESIGNED remedy (a re-plan on the stronger
model) that the reuse lever was silently bypassing.
"""
from __future__ import annotations


def reused_plan_for(milestone: dict, attempt_no: int, tenant_id: str) -> dict | None:
    """Return the reusable prior-plan result for this retry, or ``None`` to force
    a fresh (escalated) re-plan.

    ``None`` (re-plan) when the PRIOR attempt failed at the PLAN stage — detected
    via the milestone's own ``data.plan_error``. Otherwise defer to
    ``retry_reuse_plan.should_reuse``, preserving the cost lever for the
    execution-side retries it was built for. Pure."""
    data = milestone.get("data") or {}
    if isinstance(data, dict) and str(data.get("plan_error") or "").strip():
        return None
    from v2.orchestration import retry_reuse_plan as _rrp  # noqa: PLC0415
    plan_text = milestone.get("plan") or ""
    # 2026-11-04: never hand back a plan that names no
    # concrete file (files_expected=0 / placeholder paths) — re-plan instead.
    try:
        from v2.agents.planning import migration_authoring as _mig  # noqa: PLC0415
        from v2.orchestration.spec_pipeline import _extract_plan_file_paths  # noqa: PLC0415
        if _mig.stored_plan_unusable(plan_text, data if isinstance(data, dict) else {},
                                     _extract_plan_file_paths):
            return None
    except Exception as e:  # noqa: BLE001 — guard is best-effort; legacy path below
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.plan_reuse_guard").debug("plan_files_check_failed", error=str(e)[:120])
    if _rrp.should_reuse(attempt_no, plan_text, tenant_id):
        return _rrp.plan_result_from(plan_text)
    return None
