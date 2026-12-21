"""Z-Cost-Now — planning de-escalation (grok stickiness fix, 2026-07-21).

Founder cost dig (spec_cf2ea110, $19.19): planning was 98% grok-4.5 ($4.50)
because the cross-model retry ladder escalates EVERY stage of a retried
todo — planning climbed to the priciest model even when the prior plan was
sound and only EXECUTION failed. `retry_reuse_plan` (#196) removed the
attempt-2 re-plan; this closes the rest: attempt-3+ re-plans (and the
merged analysis+planning loop) stay on the CHEAP rung unless the stored
plan itself was the failure.

Mechanism: `_kickoff`'s per-todo attempt offset still drives execution
escalation untouched ("three independent shots" doctrine). Around the
planning call, `set_for_attempt` records a PLAN-side rung — attempt-1 when
the stored plan carries failure markers (PLAN_PARSE_FAILED / ASK_USER /
BLOCKED / trivial), else 0 — and `_get_litellm_model` clamps the
planning/analysis rung to it via `adjust`.

Flag-gated `planning_deescalation`, default OFF (global read — the resolver
has no tenant in scope). Pure + never raises; worst case = today's
behaviour.
"""
from __future__ import annotations

from contextvars import ContextVar

from observability.logging import get_logger

_log = get_logger("squadcode.planning_deescalation")

# None = no plan-side rung recorded for the in-flight todo (var unset →
# `adjust` is a no-op and the normal retry ladder applies).
_plan_priority_var: ContextVar["int | None"] = ContextVar(
    "sq_plan_retry_priority", default=None,
)

_PLAN_STAGES = ("planning", "analysis")


def enabled() -> bool:
    """Live flag; default OFF (kill switch + rollout gate). Never raises."""
    try:
        from flags import is_on
        return is_on("planning_deescalation", default=False)
    except Exception as e:
        _log.warning("planning_deescalation_flag_read_failed", error=str(e))
        return False


def set_for_attempt(attempt_no: int, stored_plan_text: str):
    """Record the plan-side rung for this todo invocation, right before the
    planning call. Escalate planning only when the stored plan ITSELF was
    the failure; execution-side retries pin planning to rung 0. Returns a
    contextvar token (or None when off/broken) for `reset`. Never raises."""
    try:
        if not enabled():
            return None
        from v2.orchestration.retry_reuse_plan import is_valid_stored_plan
        attempt = max(1, int(attempt_no or 1))
        if attempt <= 1:
            return None  # first attempt never escalates anyway
        plan_bad = not is_valid_stored_plan(stored_plan_text or "")
        return _plan_priority_var.set(attempt - 1 if plan_bad else 0)
    except Exception as e:
        _log.warning("planning_deescalation_set_failed", error=str(e))
        return None


def reset(token) -> None:
    """Restore the var after the planning call. Never raises."""
    if token is None:
        return
    try:
        _plan_priority_var.reset(token)
    except (ValueError, LookupError) as e:
        _log.warning("planning_deescalation_reset_failed", error=str(e))


def adjust(task_type: str, rp: int) -> int:
    """Called by `_get_litellm_model` after reading `_retry_priority_var`.
    Clamps the planning/analysis rung to the recorded plan-side rung; every
    other stage (execution, validation, ...) keeps the full ladder. No-op
    when the flag is off or no rung was recorded. Never raises."""
    try:
        if rp <= 0 or task_type not in _PLAN_STAGES or not enabled():
            return rp
        plan_rp = _plan_priority_var.get()
        return rp if plan_rp is None else min(rp, max(0, plan_rp))
    except Exception as e:
        _log.warning("planning_deescalation_adjust_failed", error=str(e))
        return rp
