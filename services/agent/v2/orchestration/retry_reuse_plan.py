"""Reuse a valid plan on the FIRST retry instead of re-deriving it on the
expensive escalated model (2026-07-18).

Founder cost dig of the Acme 3-repo funnel-payment spec: planning cost was
98% grok-4.5 ($4.50). Root: when a todo auto-retries, `_kickoff_todo_v2_impl`
re-runs the FULL analyze→plan loop from scratch — and the retry escalates the
model (attempt 2 → chain rung 1 → grok), so a long planning loop runs on the
priciest model even when the PRIOR plan was fine and only EXECUTION failed.

Most attempt-1 failures are execution-side (a bug in the edit, a failed
verification), not plan-side — the plan the cheap model produced was sound. So on
the FIRST retry we REUSE that plan and let the stronger EXECUTION model take the
fix shot, skipping the grok re-plan entirely. We only RE-plan on attempt 3+ (the
"maybe the plan itself is wrong" shot) — preserving the cross-model retry
doctrine ("three independent shots") while cutting the expensive middle re-plan.

Flag-gated (`retry_reuse_plan`, default ON since the 2026-07-18 lock-in; the flag is the kill switch). Pure
predicate + result-builder; never raises.
"""
from __future__ import annotations

# Markers that mean the planner produced a real, executable plan last attempt.
# A prose "Changes:" block with no machine plan, or an error/blocked/ask marker,
# means the PLAN was the failure — do NOT reuse it, re-plan instead.
_BAD_PLAN_MARKERS = ("PLAN_PARSE_FAILED", "NO_CHANGES_NEEDED", "ASK_USER", "BLOCKED")


def enabled(tenant_id: str = "") -> bool:
    """Live flag; default ON (locked in 2026-07-18 — prod ran it globally on
    a DB row since 07-18; this pins the live truth in code). The flag remains
    the kill switch; a flag-store hiccup falls back to the locked-in default.
    Never raises."""
    try:
        from flags import is_on
        return is_on("retry_reuse_plan", tenant_id=tenant_id or None, default=True)
    except Exception:
        return True


def is_valid_stored_plan(plan_text: str) -> bool:
    """True when `plan_text` is a real prior plan we can hand straight to the
    executor — non-trivial and free of failure/escape markers. Never raises."""
    try:
        t = (plan_text or "").strip()
        if len(t) < 40:                      # empty / stub — nothing to reuse
            return False
        up = t.upper()
        return not any(m in up for m in _BAD_PLAN_MARKERS)
    except Exception:
        return False


def should_reuse(attempt_no: int, plan_text: str, tenant_id: str = "") -> bool:
    """Reuse the stored plan ONLY on the first retry (attempt 2) and only when it
    is a valid prior plan. Attempt 1 has no prior plan; attempt 3+ deliberately
    re-plans (the plan-may-be-wrong shot). Never raises."""
    try:
        if not enabled(tenant_id):
            return False
        if int(attempt_no or 1) != 2:
            return False
        return is_valid_stored_plan(plan_text)
    except Exception:
        return False


def plan_result_from(plan_text: str) -> dict:
    """Build the same shape `_plan_milestone` returns, from a reused plan — a
    clean, executable plan with no error/no_diff/ask/blocked flags."""
    return {
        "plan_text": plan_text or "",
        "error": "",
        "no_diff": False,
        "no_diff_reason": "",
        "ask_user": False,
        "ask_user_question": "",
        "blocked": False,
        "blocked_reason": "",
        "reused_prior_plan": True,
    }
