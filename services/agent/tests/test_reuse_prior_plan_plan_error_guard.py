"""Regression (prod spec_e2824ed654ae4293, 2026-08-11 Acme/Fireflies):
a retry must NOT reuse a prior plan that FAILED at the PLAN stage.

The empty-plan milestone stores a substantive placeholder ``plan`` (>40 chars,
none of ``retry_reuse_plan``'s text markers) alongside ``data.plan_error`` — so
``retry_reuse_plan.should_reuse`` green-lights reuse, ``plan_result_from`` clears
the error, and the first retry hands an empty (no-file) plan to the executor:
the escalated RE-plan the retry was meant to run is skipped and the plan failure
is masked. ``plan_reuse_guard.reused_plan_for`` refuses reuse when
``data.plan_error`` is set (force the re-plan) and otherwise defers to the lever
byte-for-byte (no regression to the execution-side retry it was built for).
"""
from __future__ import annotations

from v2.agents.plan_reuse_guard import reused_plan_for
from v2.orchestration import retry_reuse_plan

# A substantive placeholder plan: >40 chars, contains NONE of should_reuse's
# _BAD_PLAN_MARKERS — exactly how an empty machine_plan serialises.
_PLACEHOLDER_PLAN = (
    '{"customer_summary": "I looked into wiring the automatic transcript '
    'trigger into the video upload flow.", "machine_plan": '
    '{"files_to_modify": [], "files_to_create": [], "files_to_delete": []}}'
)
_PLAN_ERROR = (
    "planner_emitted_empty_plan: machine_plan has no files_to_modify, "
    "files_to_create, or files_to_delete"
)


def test_placeholder_plan_passes_the_text_only_validity_check():
    # The gap the guard closes: the lever's validity check is text-only and
    # cannot tell an empty placeholder from a sound plan — so on its own it
    # would green-light reuse of the empty plan.
    assert retry_reuse_plan.is_valid_stored_plan(_PLACEHOLDER_PLAN) is True


def test_guard_refuses_reuse_when_prior_plan_failed():
    # THE FIX: a plan-side failure (data.plan_error set) forces a fresh
    # (escalated) re-plan, never a reuse of the empty placeholder.
    ms = {"id": "ms_x", "plan": _PLACEHOLDER_PLAN,
          "data": {"plan_error": _PLAN_ERROR}}
    assert reused_plan_for(ms, 2, "") is None


def test_guard_no_reuse_on_first_attempt():
    # Attempt 1 has no prior plan to reuse — the lever declines, guard returns
    # None (behaviour unchanged).
    ms = {"id": "ms_z", "plan": _PLACEHOLDER_PLAN, "data": {}}
    assert reused_plan_for(ms, 1, "") is None


def test_guard_handles_non_dict_data():
    # Defensive: a row whose ``data`` isn't a dict must not raise.
    ms = {"id": "ms_w", "plan": _PLACEHOLDER_PLAN, "data": None}
    assert reused_plan_for(ms, 1, "") is None
