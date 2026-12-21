"""test_finalize_reproduce_unverified_partial.py — the finalize REPRODUCE+VERIFY
unverified override must NOT launder a `partial_success` up into
`completed_unverified` (``spec_pipeline_v2.reproduce_unverified_target_state``).

Regression: the reproduce+verify gate downgrades a bug fix it APPLIED but could
NOT prove resolves the diagnosed failure to `completed_unverified`. Its old
guard (`spec_pipeline_v2.py` ~9285) fired on
`_spec_final_state in ("completed", "partial_success")`, so a genuinely half-done
spec — a milestone FAILED (`_n_fail>0`, >=1 PR shipped → `partial_success`) whose
shipped bug-fix the gate also couldn't verify — was rewritten from
`partial_success` UP into the completion-shaped `completed_unverified`. That
erased the half-done truth and, in `spec_auto_review` (spec_auto_review.py:148-164),
converted a rate-2 `false_complete_failed_milestone` into a rate-3 `unverified` —
burying the defect in the owner=unknown `completed_unverified` bucket (the top
fresh quality bucket in the self-backlog, 2026-10-08).

`completed_unverified` is defined in `states.py` as an *unproven would-be-clean*
bug fix, NOT a half-done spec. Every sibling honest-state downgrade in finalize
(unjustified-empty / contract / acceptance / honest-completion) gates on a
still-clean `completed` and never touches `partial_success`; this override was the
lone upward-launderer. The fix narrows the STATE flip to a clean `completed` only
(the unverified FACT still rides the reproduce_verify receipt, and the ⚠️
customer message still fires for partials — their "Partly done" header never
consults the unverified flag).

Red before the helper existed (ImportError); green after.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import (
    reproduce_unverified_target_state as target_state,
)

GATED = {"apply": True, "gated_unverified": True}


def test_partial_success_is_never_laundered_to_completed_unverified():
    # THE BUG: a half-done spec (a milestone failed → partial_success) whose
    # shipped bug-fix the gate couldn't verify must STAY partial_success — the
    # more-honest lower state — not get laundered up into completed_unverified.
    assert target_state("partial_success", GATED) is None


def test_clean_completed_still_downgrades_to_completed_unverified():
    # The legitimate case is preserved: a would-be-CLEAN completed the gate
    # applied but could not prove → completed_unverified.
    assert target_state("completed", GATED) == "completed_unverified"


def test_completed_but_verified_is_untouched():
    # Gate ran but DID verify (not gated_unverified) → no downgrade.
    assert target_state("completed", {"apply": True, "gated_unverified": False}) is None


def test_shadow_mode_gate_never_downgrades():
    # apply=False (off/shadow/skip) → never rewrite the state.
    assert target_state("completed", {"apply": False, "gated_unverified": True}) is None


def test_no_gate_is_noop():
    assert target_state("completed", None) is None
    assert target_state("completed", {}) is None


def test_other_states_are_never_touched():
    # failed / no_changes_needed / already-unverified are never upgraded or
    # rewritten by the unverified override.
    for st in ("failed", "no_changes_needed", "completed_unverified"):
        assert target_state(st, GATED) is None
