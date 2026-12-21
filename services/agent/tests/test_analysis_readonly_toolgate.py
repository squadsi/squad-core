"""Permanent fix (2026-06-16): analysis/planning passes are READ-ONLY.

Root cause of spec_a9153b2 failure: run_unified_analysis served analysis,
planning, AND execution through one engine but filtered tools with
`READ_ONLY_TOOLS | MUTATION_TOOLS | {"run_command"}` UNCONDITIONALLY. The
analysis pass used write_file to edit the shared per-(project,tenant) clone;
the planning pass (same cached workspace) then saw the work done, emitted an
empty plan, and the LAYER2 guard failed the spec — discarding a correct edit.

These tests pin the invariant: only EXECUTION may mutate. They assert the
ALLOWED-set decision the engine makes per task_type, so a future refactor
that re-grants write_file to analysis/planning fails CI.
"""
from __future__ import annotations

from v2.agents.unified import MUTATION_TOOLS, READ_ONLY_TOOLS


def _allowed_for(task_type: str) -> frozenset[str]:
    """Mirror of the gate in run_unified_analysis (unified.py). Kept in
    lockstep with the engine: read-only for analysis/planning, full for
    execution. If the engine's gate changes, this helper + its asserts are
    the canary."""
    if task_type in ("analysis", "planning"):
        return frozenset(READ_ONLY_TOOLS)
    return frozenset(READ_ONLY_TOOLS | MUTATION_TOOLS | {"run_command"})


def test_analysis_pass_cannot_mutate():
    allowed = _allowed_for("analysis")
    assert "write_file" not in allowed
    assert "bash" not in allowed
    assert "run_command" not in allowed
    # still has the read tools it needs to investigate
    assert "read_file" in allowed and "search_codebase" in allowed


def test_planning_pass_cannot_mutate():
    allowed = _allowed_for("planning")
    assert "write_file" not in allowed
    assert "bash" not in allowed
    assert "run_command" not in allowed
    assert "get_diff" in allowed  # planner may still inspect existing diffs


def test_execution_pass_keeps_full_toolset():
    allowed = _allowed_for("execution")
    assert "write_file" in allowed
    assert "bash" in allowed
    assert "run_command" in allowed


def test_engine_gate_matches_this_invariant():
    """Guard against drift: the real engine source must gate on task_type
    and must NOT hand MUTATION_TOOLS to the read-only passes. Asserted on
    the source so we catch a regression even though the gate is inline in a
    large async function that's impractical to call directly in a unit test.
    """
    import inspect

    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # The gate exists and is task_type-aware.
    assert 'task_type in ("analysis", "planning")' in src
    # Read-only passes get ONLY the read-only set.
    assert "ALLOWED = READ_ONLY_TOOLS\n" in src
    # The full grant must appear ONLY inside the (execution) else branch —
    # i.e. as `ALLOWED = READ_ONLY_TOOLS | MUTATION_TOOLS | {...}`, never as
    # an unconditional top-level assignment. There must be exactly one such
    # ASSIGNMENT (comments mentioning the phrase don't have the `ALLOWED =`
    # prefix, so they don't count).
    assert src.count(
        'ALLOWED = READ_ONLY_TOOLS | MUTATION_TOOLS | {"run_command"}'
    ) == 1


# ── LAYER2 hardening: empty plan that EXPLAINS "no changes" → no-op ───────
# Secondary defense so a planner that correctly finds nothing to edit but
# phrases it in prose (not the literal NO_CHANGES_NEEDED marker) is treated
# as a clean no-op, not a hard spec failure. Root cause of spec_a9153b2.

def test_no_change_prose_detected_en():
    from v2.orchestration.spec_pipeline import _plan_declares_no_changes
    # the exact phrasing from the failed prod run
    assert _plan_declares_no_changes({
        "executor_brief": "No edits required. The working tree already "
                          "contains the requested sitemap path changes.",
        "customer_summary": "",
    })


def test_no_change_prose_detected_ar():
    from v2.orchestration.spec_pipeline import _plan_declares_no_changes
    assert _plan_declares_no_changes({
        "customer_summary": "التغيير مطبق بالفعل، لا حاجة لأي تعديل.",
    })


def test_real_plan_prose_not_misclassified():
    """A normal plan that describes actual edits must NOT be read as a
    no-op — the guard is conservative and only the caller's empty-plan
    precondition + an explicit phrase reclassifies."""
    from v2.orchestration.spec_pipeline import _plan_declares_no_changes
    assert not _plan_declares_no_changes({
        "executor_brief": "Modify sitemap_view.py to prepend the domain "
                          "based on page type using dynamicPrefixes.",
        "customer_summary": "Sitemap URLs will now include the full domain.",
    })
    assert not _plan_declares_no_changes({})
    assert not _plan_declares_no_changes(None)  # type: ignore[arg-type]
