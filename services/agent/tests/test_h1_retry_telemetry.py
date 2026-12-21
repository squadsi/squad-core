"""Regression test for H1 — customer-facing retry telemetry.

Pre-fix, when a milestone took 2 or 3 attempts before succeeding (or
failed after 3 attempts), the customer-visible summary said nothing
about the retry. Combined with the founder rule "no hedging in
errors" the retries were completely invisible — customers had no
signal that anything took multiple tries.

Fix in v2/orchestration/spec_pipeline.py:_format_final_summary +
_render_failure_singleton: when ANY milestone in a PR group needed
more than 1 attempt, the per-PR block shows "_Built on attempt N._".
Same for failures: the trailing "_Failed after N attempts._" appears.

Single-attempt PRs and single-attempt failures render unchanged — no
noise on the happy path.
"""
from __future__ import annotations


def _success_result(*, project_name, pr_url, attempt_no=1, files=None,
                    milestone_id=""):
    """Build a minimal `results` dict that _format_final_summary
    accepts (mimics the shape produced by spec_pipeline_v2)."""
    return {
        "ok": True,
        "project_name": project_name,
        "pr_url": pr_url,
        "attempt_no": attempt_no,
        "files_changed": files or [],
        "milestone_id": milestone_id,
    }


def _failure_result(*, project_name, error, attempt_no=1):
    return {
        "ok": False,
        "project_name": project_name,
        "pr_url": "",
        "error": error,
        "attempt_no": attempt_no,
    }


def test_single_attempt_pr_omits_retry_line():
    """Happy path: 1 attempt, 1 PR. The retry sub-line MUST NOT appear
    — that's noise on the happy path."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _success_result(
            project_name="Backend V2",
            pr_url="https://github.com/X/repo/pull/42",
            attempt_no=1,
        ),
    ])
    assert "Built on attempt" not in out, (
        f"Single-attempt PR shouldn't show retry sub-line. "
        f"Output:\n{out}"
    )
    # The base success header still renders.
    assert "✅ Done" in out
    assert "Backend V2" in out


def test_multi_attempt_pr_shows_retry_line():
    """When the PR took 2 attempts, the sub-line appears with the
    exact attempt number."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _success_result(
            project_name="Backend V2",
            pr_url="https://github.com/X/repo/pull/42",
            attempt_no=2,
        ),
    ])
    assert "Built on attempt 2" in out, (
        f"Multi-attempt PR didn't surface the attempt count. "
        f"Pre-fix this would be silent. Output:\n{out}"
    )


def test_three_attempt_pr_surfaces_three():
    """Verify the attempt count is the actual value, not always '2+'."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _success_result(
            project_name="Backend V2",
            pr_url="https://github.com/X/repo/pull/42",
            attempt_no=3,
        ),
    ])
    assert "Built on attempt 3" in out


def test_coalesced_pr_uses_max_attempt_across_milestones():
    """When multiple milestones coalesce into one PR (same project),
    the surfaced attempt count is the MAX. A 1-attempt milestone in
    the same PR as a 2-attempt one should report 2."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    pr_url = "https://github.com/X/repo/pull/42"
    out = _format_final_summary([
        _success_result(project_name="Backend V2", pr_url=pr_url, attempt_no=1),
        _success_result(project_name="Backend V2", pr_url=pr_url, attempt_no=2),
    ])
    assert "Built on attempt 2" in out
    # And NOT "attempt 1" anywhere (would be wrong + confusing).
    assert "attempt 1" not in out


def test_single_attempt_failure_omits_retry_trailer():
    """Failure on first attempt — no retry sub-line."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _failure_result(
            project_name="Backend V2",
            error="git push rejected",
            attempt_no=1,
        ),
    ])
    assert "Failed after" not in out
    assert "❌" in out


def test_multi_attempt_failure_shows_retry_trailer():
    """When the milestone failed AFTER multiple attempts, the customer
    sees that it was tried more than once. Pre-fix exhausted-retries
    failures looked identical to a one-shot fail."""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _failure_result(
            project_name="Backend V2",
            error="git push rejected",
            attempt_no=3,
        ),
    ])
    assert "Failed after 3 attempts" in out, (
        f"Multi-attempt failure didn't surface attempt count. "
        f"Output:\n{out}"
    )


def test_mixed_pr_and_failure_each_uses_its_own_attempt_no():
    """A spec with one successful PR (1 attempt) and one failed
    project (2 attempts) — the PR block has no retry sub-line, the
    failure block has 'Failed after 2 attempts.'"""
    from v2.orchestration.spec_pipeline import _format_final_summary
    out = _format_final_summary([
        _success_result(
            project_name="Frontend",
            pr_url="https://github.com/X/r1/pull/1",
            attempt_no=1,
        ),
        _failure_result(
            project_name="Backend",
            error="auth_degraded",
            attempt_no=2,
        ),
    ])
    # Frontend PR: clean.
    assert out.count("Built on attempt") == 0
    # Backend failure: retry trailer present.
    assert "Failed after 2 attempts" in out
    # Header acknowledges partial completion.
    assert "Partly done" in out


def test_render_failure_singleton_accepts_attempt_no_kwarg():
    """The signature change has to be backward-compatible: existing
    callers passing only (project_name, err) MUST still work, while
    new callers using attempt_no=N get the trailer."""
    from v2.orchestration.spec_pipeline import _render_failure_singleton
    # Legacy 2-arg call:
    s1 = _render_failure_singleton("Backend", "boom")
    assert "Failed after" not in s1
    # New 3-arg call:
    s2 = _render_failure_singleton("Backend", "boom", attempt_no=2)
    assert "Failed after 2 attempts" in s2
