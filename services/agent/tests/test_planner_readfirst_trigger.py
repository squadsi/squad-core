"""test_planner_readfirst_trigger.py — the planner read-first recovery trigger.

Defect (spec_14216a0e16a54638, Example, 2026-09-07): the planner ran 14 rounds
and TERMINALLY blocked with "I could not read the order update implementation
during this pass … The next pass must inspect the code directly before
patching." The spec FAILED. Two gaps made it terminal instead of recovered:

  1. `_plan_milestone`'s read-source recovery ("recovers ~80% of these cases")
     only fired when the blocked reason contained the substring "missing" — this
     phrasing has no "missing", so recovery never ran.
  2. Production logs show the block arrived via `submit_plan` (JSON output), so
     `_detect_planner_marker` returned blocked=False and the reason lived in the
     machine_plan's ANCHORED `BLOCKED:` line, invisible to the raw marker:
     "empty plan + anchored BLOCKED in customer_summary → reclassified as
      BLOCKED (skip PLAN_REPAIR)".

The fix widens the recovery trigger to the whole retryable read-first class AND
resolves the block reason across BOTH seams (raw marker + submit_plan anchored
BLOCKED). This proves both.

RED→GREEN: at the parent commit `v2.agents.planner_readfirst_trigger` does not
exist, so this module fails at import (RED). At HEAD it imports and the cases
pass (GREEN).
"""
from __future__ import annotations

import json

from v2.agents.planner_readfirst_trigger import (
    needs_read_first_recovery,
    readfirst_block_reason,
)
from v2.orchestration.spec_pipeline import (
    _parse_plan_json,
    _plan_declares_blocked_anchored,
)

# The verbatim blocked reason from the failing spec's milestone data.
_FAILING_REASON = (
    "I could not read the order update implementation during this pass, so I "
    "cannot produce a verified change without risking incorrect edits. The "
    "next pass must inspect the code directly before patching."
)


# ── the predicate: the whole retryable read-first class triggers ──────────
def test_failing_spec_reason_triggers_recovery():
    # The exact reason that failed spec_14216a0e — no "missing" anywhere.
    assert "missing" not in _FAILING_REASON.lower()
    assert needs_read_first_recovery(_FAILING_REASON) is True


def test_read_first_phrasings_trigger():
    for reason in (
        "I could not read the source files before planning.",
        "Unable to read the implementation; must inspect the code first.",
        "I did not read the actual controller, so I can't plan safely.",
        "Need to inspect the source before producing a diff.",
        "Haven't seen the implementation of updateOrder yet.",
    ):
        assert needs_read_first_recovery(reason) is True, reason


def test_legacy_missing_still_triggers_no_regression():
    # Strict SUPERSET of the old `"missing" in reason` gate.
    assert needs_read_first_recovery("missing source context") is True
    assert needs_read_first_recovery("The credentials are missing.") is True


def test_external_and_terminal_blocks_do_not_trigger():
    for reason in (
        "This requires access to an external dashboard.",
        "Needs manual intervention outside the codebase.",
        "The change cannot be done in code; it is out of scope.",
        "Requires infrastructure that is not part of this repository.",
        "",
    ):
        assert needs_read_first_recovery(reason) is False, reason


# ── seam resolution: raw marker AND submit_plan anchored BLOCKED ──────────
def test_readfirst_reason_from_raw_marker():
    marker = {"blocked": True, "blocked_reason": _FAILING_REASON}
    got = readfirst_block_reason(
        marker, "",
        parse_plan_json=_parse_plan_json,
        anchored_reason=_plan_declares_blocked_anchored,
    )
    assert got == _FAILING_REASON


def test_readfirst_reason_from_submit_plan_anchored_blocked():
    # The real seam-2 case: marker is blocked=False (JSON output), the reason
    # is the anchored BLOCKED line inside customer_summary.
    plan_text = json.dumps({
        "customer_summary": f"BLOCKED: {_FAILING_REASON}",
        "executor_brief": "",
        "machine_plan": {
            "files_to_modify": [], "files_to_create": [], "files_to_delete": [],
        },
    })
    marker = {"blocked": False, "blocked_reason": ""}
    got = readfirst_block_reason(
        marker, plan_text,
        parse_plan_json=_parse_plan_json,
        anchored_reason=_plan_declares_blocked_anchored,
    )
    assert "could not read" in got.lower()
    assert needs_read_first_recovery(got) is True


def test_readfirst_reason_empty_when_no_block():
    # A submit_plan ASK_USER (not BLOCKED) must NOT surface a read-first reason.
    plan_text = json.dumps({
        "customer_summary": "ASK_USER: which order endpoint do you mean?",
        "machine_plan": {"files_to_modify": []},
    })
    marker = {"blocked": False, "blocked_reason": ""}
    assert readfirst_block_reason(
        marker, plan_text,
        parse_plan_json=_parse_plan_json,
        anchored_reason=_plan_declares_blocked_anchored,
    ) == ""


# ── the RED→GREEN of the actual gate: old logic misses, new logic fires ───
def test_old_gate_misses_new_gate_recovers_the_failing_spec():
    plan_text = json.dumps({
        "customer_summary": f"BLOCKED: {_FAILING_REASON}",
        "machine_plan": {
            "files_to_modify": [], "files_to_create": [], "files_to_delete": [],
        },
    })
    marker = {"blocked": False, "blocked_reason": ""}

    # OLD gate (line 3020 pre-fix): `marker["blocked"] and "missing" in reason`.
    old_would_recover = bool(
        marker["blocked"]
        and "missing" in (marker["blocked_reason"] or "").lower()
    )
    assert old_would_recover is False  # RED: recovery never fired → spec failed

    # NEW gate: resolve across seams, then test the read-first class.
    reason = readfirst_block_reason(
        marker, plan_text,
        parse_plan_json=_parse_plan_json,
        anchored_reason=_plan_declares_blocked_anchored,
    )
    new_would_recover = bool(reason and needs_read_first_recovery(reason))
    assert new_would_recover is True  # GREEN: recovery now fires
