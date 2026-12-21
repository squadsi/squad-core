"""test_plan_declares_ask_user.py — the planner ASK_USER-in-customer_summary fix.

Defect (spec_cc88c9be6cbf4a93, 2026-08-18): the planner prompt tells the model to
put escape-hatch markers as the FIRST LINE of `customer_summary` (a machine_plan
JSON field), but `_detect_planner_marker` only scans the first line of the RAW
response (`{` for a submit_plan tool call). So an ASK_USER placed exactly where
the prompt says was invisible to the ask_user path: the empty plan got bucketed
no_diff and the genuine question ("ASK_USER: Which exact API route is the
certificate-update endpoint?") was buried in `no_diff_reason` while the milestone
silently completed — the customer never saw the question, the backend half of the
fix was skipped.

`_plan_declares_no_changes` and `_plan_declares_blocked` already scan the
structured customer_summary/executor_brief; this proves the new `ask_user`
counterpart that closes the gap.

RED→GREEN: at the parent commit `_plan_declares_ask_user` does not exist, so this
module fails at import (RED). At HEAD it imports and the cases pass (GREEN).
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline import (
    _plan_declares_ask_user,
    _plan_declares_blocked,
    _plan_declares_no_changes,
)


# ── the fix: an anchored ASK_USER in the structured prose is detected ──
def test_anchored_ask_user_in_customer_summary_returns_question():
    plan = {
        "customer_summary": (
            "ASK_USER: Which exact API route is the certificate-update "
            "endpoint in the Users controller?"
        ),
        "machine_plan": {"files_to_modify": []},
    }
    q = _plan_declares_ask_user(plan)
    assert q == (
        "Which exact API route is the certificate-update endpoint in the "
        "Users controller?"
    )


def test_ask_user_case_insensitive_marker():
    # matches _detect_planner_marker's upper() contract
    assert _plan_declares_ask_user(
        {"customer_summary": "ask_user: which gateway do you mean?"}
    ) == "which gateway do you mean?"


def test_ask_user_falls_back_to_executor_brief():
    plan = {
        "customer_summary": "",
        "executor_brief": "ASK_USER: confirm the target environment please",
    }
    assert _plan_declares_ask_user(plan) == "confirm the target environment please"


# ── strictness: no false positives that would wrongly PARK a plan ──
def test_mid_sentence_ask_user_mention_does_not_trigger():
    # a summary that merely DISCUSSES asking the user is NOT an anchored marker
    plan = {
        "customer_summary": (
            "We updated the endpoint. If it is still wrong we may need to "
            "ask the user which route they meant."
        )
    }
    assert _plan_declares_ask_user(plan) == ""


def test_marker_not_on_first_nonempty_line_does_not_trigger():
    plan = {
        "customer_summary": (
            "Done — the New Panel now calls the right endpoint.\n"
            "ASK_USER: this line is not the anchor"
        )
    }
    assert _plan_declares_ask_user(plan) == ""


def test_no_marker_returns_empty():
    assert _plan_declares_ask_user(
        {"customer_summary": "Renamed the field and updated the caller."}
    ) == ""
    assert _plan_declares_ask_user({}) == ""
    assert _plan_declares_ask_user(None) == ""  # type: ignore[arg-type]


# ── precedence sanity: a no-change plan is not misread as ask_user ──
def test_no_change_plan_is_not_ask_user():
    plan = {
        "customer_summary": (
            "No changes were required — the working tree already contains "
            "the requested endpoint."
        )
    }
    assert _plan_declares_ask_user(plan) == ""
    # and the existing detector still recognizes it (mutual exclusivity holds)
    assert _plan_declares_no_changes(plan) is True


def test_ask_user_plan_is_not_no_change_or_blocked():
    plan = {"customer_summary": "ASK_USER: which tenant should this apply to?"}
    assert _plan_declares_ask_user(plan) == "which tenant should this apply to?"
    assert _plan_declares_no_changes(plan) is False
    assert _plan_declares_blocked(plan) is False
