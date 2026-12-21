"""Plan-completion gate — green-build-doesn't-excuse-partial fix (2026-06-17).

Root cause of the "1 file, marked done" no-op: the executor's plan-completion
gate excused a MAJORITY file miss whenever the build/preflight was green. A
contact-form-message spec planned 3 files, the executor edited 1 (a
constants/.ts file that still COMPILES), preflight went green, the gate
shipped it → customer got a no-op PR (textarea never rendered).

Fix: _plan_gate_should_block decides on file COVERAGE only — build color is
not an input. A majority miss / zero-from-expected / nothing-produced blocks
regardless of whether it compiles. _diff_plan_vs_actual still tolerates
reasonable path drift so the gate isn't trigger-happy.
"""
from __future__ import annotations

from claude_runner import _diff_plan_vs_actual, _plan_gate_should_block

# ── _plan_gate_should_block: the decision the bug lived in ────────────

def test_one_of_three_blocks_even_if_it_builds():
    """THE bug: plan=3, edited=1 (constants file, compiles) → must BLOCK.
    Build color is irrelevant — this helper doesn't even take it."""
    assert _plan_gate_should_block(
        expected_count=3, missing_count=2, changed_count=1,
    ) is True


def test_zero_produced_blocks():
    assert _plan_gate_should_block(
        expected_count=3, missing_count=3, changed_count=0,
    ) is True


def test_zero_from_expected_blocks_even_if_other_files_changed():
    """Executor edited files, but NONE of the planned ones."""
    assert _plan_gate_should_block(
        expected_count=2, missing_count=2, changed_count=4,
    ) is True


def test_full_coverage_ships():
    assert _plan_gate_should_block(
        expected_count=3, missing_count=0, changed_count=3,
    ) is False


def test_minor_overscope_does_not_block():
    """planner over-listed (4), executor edited 3 of them → 1 missing = 25%
    miss, below 50% threshold → warn, not block."""
    assert _plan_gate_should_block(
        expected_count=4, missing_count=1, changed_count=3,
    ) is False


def test_exactly_half_missing_does_not_block():
    """50% is the boundary; gate blocks on > block_ratio, not >=."""
    assert _plan_gate_should_block(
        expected_count=4, missing_count=2, changed_count=2,
    ) is False


def test_majority_miss_blocks():
    assert _plan_gate_should_block(
        expected_count=4, missing_count=3, changed_count=1,
    ) is True


def test_custom_block_ratio():
    # stricter ratio: 1 of 3 missing (33%) blocks when ratio=0.2
    assert _plan_gate_should_block(
        expected_count=3, missing_count=1, changed_count=2, block_ratio=0.2,
    ) is True


# ── _diff_plan_vs_actual: matching isn't trigger-happy ───────────────

def test_diff_exact_and_suffix_match():
    missing = _diff_plan_vs_actual(
        ["a/b/Card.tsx", "x/y/svc.ts"],
        ["repo/a/b/Card.tsx"],  # suffix match for Card; svc missing
    )
    assert missing == ["x/y/svc.ts"]


def test_diff_fuzzy_extension_drift_is_not_missing():
    """planner said .ts, executor wrote .scss in the same dir → matched."""
    missing = _diff_plan_vs_actual(
        ["src/tokens/design-tokens.ts"],
        ["src/tokens/design-tokens.scss"],
    )
    assert missing == []


def test_diff_all_present():
    assert _diff_plan_vs_actual(
        ["a/Foo.ts", "a/Bar.ts"], ["a/Foo.ts", "a/Bar.ts"],
    ) == []
