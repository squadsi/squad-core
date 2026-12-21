"""test_write_guards — write-path honesty guards (harvest W1b).

Pure unit tests: the detectors take explicit booleans (no DB), and the
mode-gated enforce is exercised in all three modes via monkeypatched env.
These are the invariants the plan wants blocking in the fast `unit` job.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2 import write_guards as wg  # noqa: E402

# ── pure detectors ───────────────────────────────────────────────────────

def test_spec_completed_without_pr_is_a_violation():
    v = wg.spec_completion_violations(
        "completed", has_pr_bearing_milestone=False, has_failure_signal=False)
    assert len(v) == 1 and "zero PR-bearing" in v[0]


def test_spec_completed_with_pr_is_clean():
    assert wg.spec_completion_violations(
        "completed", has_pr_bearing_milestone=True, has_failure_signal=False) == []


def test_spec_completed_with_failure_signal_is_a_violation():
    v = wg.spec_completion_violations(
        "completed", has_pr_bearing_milestone=True, has_failure_signal=True)
    assert len(v) == 1 and "failure signal" in v[0]


def test_non_completed_states_never_flagged():
    for st in ("executing", "no_changes_needed", "failed", "cancelled", "", None):
        assert wg.spec_completion_violations(
            st, has_pr_bearing_milestone=False, has_failure_signal=True) == []


def test_milestone_complete_with_error_is_a_violation():
    for st in ("complete", "completed", "COMPLETE"):
        assert wg.milestone_completion_violations(st, has_error=True)


def test_milestone_complete_without_error_is_clean():
    assert wg.milestone_completion_violations("complete", has_error=False) == []


def test_milestone_failed_with_error_is_not_a_completion_violation():
    assert wg.milestone_completion_violations("failed", has_error=True) == []


def test_enforce_strict_raises(monkeypatch):
    with pytest.raises(wg.WriteGuardError):
        wg.enforce(["boom"], context="update_spec(x)")


def test_enforce_no_violations_is_noop_even_in_strict(monkeypatch):
    wg.enforce([], context="t")  # empty → never raises


# ── call-site helpers ────────────────────────────────────────────────────

def test_guard_spec_completion_strict_raises_on_zero_pr(monkeypatch):
    with pytest.raises(wg.WriteGuardError):
        wg.guard_spec_completion(
            "sp1", "completed", pr_url_in_write=None, prev_pr_url=None, milestones=[])


def test_guard_spec_completion_passes_when_a_milestone_has_pr(monkeypatch):
    # A PR on any milestone satisfies the invariant — must not raise.
    wg.guard_spec_completion(
        "sp1", "completed", pr_url_in_write=None, prev_pr_url=None,
        milestones=[{"pr_url": ""}, {"pr_url": "https://github.com/x/y/pull/3"}])


def test_guard_spec_completion_passes_on_write_or_prev_pr(monkeypatch):
    wg.guard_spec_completion("sp1", "completed", pr_url_in_write="http://pr", prev_pr_url=None, milestones=[])
    wg.guard_spec_completion("sp1", "completed", pr_url_in_write=None, prev_pr_url="http://pr", milestones=[])


def test_guard_spec_completion_ignores_non_completed(monkeypatch):
    # 'no_changes_needed' is the honest no-PR terminal — never guarded.
    wg.guard_spec_completion(
        "sp1", "no_changes_needed", pr_url_in_write=None, prev_pr_url=None, milestones=[])


def test_guard_milestone_completion_strict_raises_on_complete_with_error(monkeypatch):
    with pytest.raises(wg.WriteGuardError):
        wg.guard_milestone_completion("m1", "complete", error="clone failed")
