"""test_planner_blocked_anchored.py — anchored BLOCKED in structured prose.

Defect (spec_3787efb7ec9c4931 / ms_dcbc9afd, 2026-08-20, observed LIVE at
22:02 UTC): the PLAN_REPAIR / PLAN_CONTRACT_STRICT directives explicitly offer
the model "use ASK_USER (with the question) or BLOCKED (with the reason)" as
escape hatches, and the planner prompt says markers go on the FIRST LINE of
`customer_summary` — a machine_plan JSON field. The model complied exactly
(customer_summary began "BLOCKED: The prior analysis did not include the exact
implementation details needed to plan this change safely…") but both repair
loops were blind to it:

  * `_detect_planner_marker` scans the raw response's first non-empty line,
    which for a submit_plan tool call is `{` — never customer_summary.
  * `_plan_declares_blocked`'s fuzzy phrase list names external blockers
    (credentials / out-of-repo / manual action), not the literal marker.

The fuzzy `_plan_declares_no_changes` match then won, mislabeling the honest
BLOCKED as NO_CHANGES_NEEDED (milestone data persisted `no_diff: true` next to
`last_error: "Analysis blocked: Refusal…"`) — the dishonest-no-op class the
suspect_no_change guard (#424) exists to stop.

`_plan_declares_ask_user` (PR #425) already closed this exact gap for
ASK_USER; this proves the BLOCKED counterpart.

RED→GREEN: at the parent commit `_plan_declares_blocked_anchored` does not
exist, so this module fails at import (RED). At HEAD it imports and the cases
pass (GREEN).
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline import (
    _plan_declares_blocked_anchored,
    _plan_declares_no_changes,
)

# ── the fix: an anchored BLOCKED in the structured prose is detected ──


def test_anchored_blocked_in_customer_summary_returns_reason():
    plan = {
        "customer_summary": (
            "BLOCKED: The prior analysis did not include the exact "
            "implementation details needed to plan this change safely; a "
            "targeted inspection of the training-assignment read flow is "
            "required first."
        ),
        "machine_plan": {"files_to_modify": []},
    }
    reason = _plan_declares_blocked_anchored(plan)
    assert reason.startswith("The prior analysis did not include")


def test_blocked_case_insensitive_marker():
    # matches _detect_planner_marker's upper() contract
    assert _plan_declares_blocked_anchored(
        {"customer_summary": "blocked: repo lacks the payment module"}
    ) == "repo lacks the payment module"


def test_blocked_falls_back_to_executor_brief():
    plan = {
        "customer_summary": "",
        "executor_brief": "BLOCKED: schema for MAS_B2B_ASI_Courses is unknown",
    }
    assert _plan_declares_blocked_anchored(plan) == (
        "schema for MAS_B2B_ASI_Courses is unknown"
    )


# ── strictness: no false positives that would wrongly FAIL a plan ──


def test_mid_sentence_blocked_mention_does_not_trigger():
    # a summary that merely DISCUSSES being blocked is NOT an anchored marker
    plan = {
        "customer_summary": (
            "We updated the endpoint. Earlier the work was blocked: the "
            "index was stale, but that has been resolved."
        )
    }
    assert _plan_declares_blocked_anchored(plan) == ""


def test_marker_not_on_first_nonempty_line_does_not_trigger():
    plan = {
        "customer_summary": (
            "Done — the read path now returns the CUZ courses.\n"
            "BLOCKED: this line is not the anchor"
        )
    }
    assert _plan_declares_blocked_anchored(plan) == ""


def test_non_dict_and_empty_inputs_are_safe():
    assert _plan_declares_blocked_anchored(None) == ""
    assert _plan_declares_blocked_anchored({}) == ""
    assert _plan_declares_blocked_anchored({"customer_summary": None}) == ""


# ── the live collision: anchored BLOCKED + fuzzy no-change in ONE output ──
# Both detectors fire on this shape; the repair loops must check the anchored
# BLOCKED first (most-specific-wins, same rationale as PR #425's ASK_USER
# ordering) so the honest blocker is never adopted as a silent no-op.


def test_live_collision_blocked_anchor_beats_fuzzy_no_change_detection():
    plan = {
        "customer_summary": (
            "BLOCKED: The prior analysis did not include the exact "
            "implementation details needed to plan this change safely.\n"
            "As a result, no code changes can be proposed for this todo "
            "until the read flow is re-inspected."
        ),
        "machine_plan": {
            "files_to_modify": [],
            "files_to_create": [],
            "files_to_delete": [],
        },
    }
    # the fuzzy detector ALSO matches ("no code changes") — this is the trap
    assert _plan_declares_no_changes(plan) is True
    # …but the anchored BLOCKED is detectable, so callers can rank it first
    assert _plan_declares_blocked_anchored(plan).startswith(
        "The prior analysis did not include"
    )
