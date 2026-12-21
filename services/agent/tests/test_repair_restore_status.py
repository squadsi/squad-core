"""test_repair_restore_status — the finalize-repair milestone terminalizer.

A diff-harvest re-run (`_xspec_reexecute_todo`) must never leave its milestone
`executing` (the zombie #403 nets) and must never DEMOTE a shipped `complete`
milestone to `failed`. This pins that decision (fable 2026-08-16).
"""
from v2.orchestration.spec_pipeline_v2 import _repair_restore_status as R


def test_executing_is_terminalized_to_prior():
    # the zombie shape: left executing → restore the prior terminal
    assert R("executing", "complete") == "complete"
    assert R("executing", "failed") == "failed"     # a prior-failed re-run stays failed
    assert R("executing", "executing") == "complete"  # defensive default


def test_shipped_complete_is_never_demoted_to_failed():
    # a repair crash/drain flipped the shipped milestone to failed → restore it
    assert R("failed", "complete") == "complete"


def test_genuine_terminals_are_left_alone():
    assert R("complete", "complete") is None          # already correct
    assert R("failed", "failed") is None              # genuinely failed, not shipped
    assert R("cancelled", "complete") is None         # customer intent — never touch
    assert R("skipped", "complete") is None
    assert R("complete", "failed") is None
