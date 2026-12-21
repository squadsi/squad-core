"""Regression for the 2026-06-03 cascade-kill bug.

`_classify_todo_result_cause` used to feed every milestone's
`no_diff_reason` through the failure-cause classifier. A successful
todo with a no_diff sibling whose reason text happened to substring-
match a cause pattern was tagged as that failure cause. Three such
"failures" in a row tripped cascade-abort, which cancelled every
remaining milestone — i.e. one no-changes-needed milestone could
silently kill the whole spec.

The fix:
  1. A todo whose top-level `ok` is True can NEVER be a failure cause.
  2. The per-milestone scan skips milestones that succeeded or were
     no_diff.
  3. `no_diff_reason` is removed from the scanned fields entirely.

These tests lock all three guarantees so the bug can't drift back.
"""
from v2.orchestration.spec_pipeline_v2 import (
    _classify_todo_result_cause,
)


def test_successful_todo_never_classified_as_failure():
    """A todo with ok=True must be `unknown`, no matter what its
    milestones' fields contain."""
    result = {
        "ok": True,
        "error": "",
        "milestones": [
            {
                "ok": True,
                "pr_url": "https://github.com/x/y/pull/1",
                "error": "",
            },
            {
                "ok": True,
                "no_diff": True,
                # Reason text that WOULD match `build` cause if the
                # classifier saw it: 'the current .net sdk does not support'.
                "no_diff_reason": (
                    "the current .net sdk does not support this "
                    "target framework — nothing to change in this "
                    "project"
                ),
            },
        ],
    }
    assert _classify_todo_result_cause(result) == "unknown"


def test_no_diff_reason_excluded_even_when_top_level_failed():
    """Even on a failed todo, the no_diff sibling's reason must NOT
    contribute to cause classification."""
    result = {
        "ok": False,
        "error": "",  # blank top-level → classifier falls through
        "milestones": [
            {
                "ok": False,
                # This SHOULD count — it's a real failure on a failed
                # milestone, not a no_diff success.
                "error": "transient network glitch with no known pattern",
            },
            {
                "ok": True,
                "no_diff": True,
                # 'the current .net sdk does not support' matches
                # `build` cause. If the classifier still scans
                # no_diff_reason, this test fails.
                "no_diff_reason": (
                    "the current .net sdk does not support — skipped"
                ),
            },
        ],
    }
    cause = _classify_todo_result_cause(result)
    assert cause != "build", (
        "no_diff_reason must NOT be substring-matched against cause "
        "patterns — a legitimate no-changes-needed milestone tripped "
        "cascade-abort by matching 'build' here. Got cause=" + cause
    )


def test_real_failure_still_classified():
    """The classifier must still work for actual failures — no
    over-correcting."""
    result = {
        "ok": False,
        "error": "CloneFailedPermanently: github auth bounced",
        "milestones": [],
    }
    # 'all repos for project' is not present; 'clonefailedpermanently'
    # is. Maps to `clone` per _CASCADE_CAUSE_PATTERNS.
    assert _classify_todo_result_cause(result) == "clone"


def test_real_failure_via_milestone_error_field_still_classified():
    """When the top-level error is blank but a FAILED milestone has a
    classifiable error, we should still surface that cause."""
    result = {
        "ok": False,
        "error": "",
        "milestones": [
            {
                "ok": False,
                "error": "preflight_red: build failed",
            },
        ],
    }
    assert _classify_todo_result_cause(result) == "build"


def test_succeeded_milestones_skipped_during_failure_scan():
    """On a failed todo, milestones that themselves succeeded must
    NOT contribute their error/blocked_reason to classification."""
    result = {
        "ok": False,
        "error": "",
        "milestones": [
            {
                # Succeeded — but suppose a stale error field is still
                # populated from an earlier retry. Skip it.
                "ok": True,
                "pr_url": "https://github.com/x/y/pull/2",
                "error": "preflight_red: ignore-me-stale",
            },
            {
                "ok": False,
                "error": "all repos for project missing",  # → clone
            },
        ],
    }
    # The actual failed milestone matches `clone` (per
    # _CASCADE_CAUSE_PATTERNS). The succeeded milestone's stale
    # 'preflight_red' would map to `build` if leaked — must NOT.
    cause = _classify_todo_result_cause(result)
    assert cause == "clone", (
        "Expected `clone` from the FAILED milestone; got " + cause +
        " — succeeded milestones' stale error text leaked into classification."
    )
