"""Regression for the 2026-06-08 FAQ-spec milestone last_error gap.

What happened
=============
spec_e9903b9b03f34526 ended with 3 milestones at status='failed'.
Every milestone's `data.last_error` was NULL. The Slack/admin/PR-prep
renderers all read `last_error` to show the customer WHY the milestone
failed. Without it, they showed a generic "failed" string. The
forensics had to walk session.data.todo_pipeline_v2 to find the real
reason ("Analysis produced no output").

Root cause: `_write_milestone_plan` (the only writer for planner-stage
failures) wrote the planner error to `data.plan_error` only — never
`data.last_error`. So every other consumer that reads `last_error`
saw NULL.

Fix in spec_pipeline._write_milestone_plan:
  When `error` (planner LLM failed) or `blocked` (planner refused),
  also write the error to `data.last_error`. Keeps `plan_error` for
  back-compat readers; adds `last_error` for the generic reader path.
"""
from __future__ import annotations

import inspect


def test_write_milestone_plan_writes_last_error_on_error():
    """Source-level read so we don't have to stand up a DB. Pin that
    `_write_milestone_plan`'s data_patch contains a `last_error` entry
    in BOTH the `if error:` and `if blocked:` branches."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._write_milestone_plan)

    # Must write last_error when error is set
    assert 'data_patch["last_error"]' in src, (
        "_write_milestone_plan no longer writes `last_error` to data. "
        "That key is the single source of truth for the customer-facing "
        "failure reason — see test_planner_failure_writes_last_error.py."
    )
    # Belt-and-braces: pin both branches by line proximity
    lines = src.splitlines()
    error_branch_lines = [
        i for i, ln in enumerate(lines) if 'if error:' in ln
    ]
    blocked_branch_lines = [
        i for i, ln in enumerate(lines) if 'if blocked:' in ln
    ]
    assert error_branch_lines, "expected `if error:` branch in _write_milestone_plan"
    assert blocked_branch_lines, "expected `if blocked:` branch"

    # Within each branch's next ~6 lines, `last_error` must appear
    def _has_last_error_near(start: int) -> bool:
        return any(
            'last_error' in ln for ln in lines[start: start + 7]
        )

    assert _has_last_error_near(error_branch_lines[0]), (
        "The `if error:` branch must include `data_patch['last_error']`"
    )
    assert _has_last_error_near(blocked_branch_lines[0]), (
        "The `if blocked:` branch must include `data_patch['last_error']`"
    )


def test_write_milestone_plan_keeps_plan_error_for_backcompat():
    """plan_error is the legacy key; renderers like
    `_render_milestone_block` still read it. The fix adds `last_error`
    ALONGSIDE plan_error, not replacing it."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._write_milestone_plan)
    assert 'data_patch["plan_error"]' in src, (
        "plan_error must remain in the patch for back-compat with "
        "_render_milestone_block and related readers"
    )
