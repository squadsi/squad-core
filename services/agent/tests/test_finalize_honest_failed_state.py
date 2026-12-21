"""test_finalize_honest_failed_state.py — the finalize terminal-state honesty
reconcile (``spec_pipeline_v2.honest_failed_state_from_rollup``).

Regression: the finalize classifier derives the spec's terminal state from PR
COUNTERS — `_n_pr == 0 → failed` fires BEFORE `_n_fail > 0 → partial_success`.
So a spec that opened zero PRs but has a MIX of a genuinely-completed milestone
(a legit no-change / idempotent todo) and a failed one is stamped `failed`,
burying real completed work in the `failed` bucket and disagreeing with the
todo rows the reconciler rewrites moments later (the invariant violation the
reconciler docstring flags). The helper trusts the milestone-derived rollup to
promote ONLY failed→partial_success, and nothing else.

Red before the helper existed (ImportError); green after.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import honest_failed_state_from_rollup


def test_failed_with_partial_rollup_is_promoted():
    # counter said failed (0 PRs) but a todo completed + a todo failed → partial.
    assert honest_failed_state_from_rollup("failed", "partial_success") == "partial_success"


def test_failed_with_all_failed_rollup_stays_failed():
    assert honest_failed_state_from_rollup("failed", "failed") == "failed"


def test_failed_with_completed_rollup_is_NOT_promoted_to_clean_completed():
    # A 0-PR clean `completed` would be a lie (spec_946ce13). Never promote to it.
    assert honest_failed_state_from_rollup("failed", "completed") == "failed"


def test_failed_with_nonterminal_rollup_stays_failed():
    # rollup still says executing (some todo non-terminal) — do not promote.
    assert honest_failed_state_from_rollup("failed", "executing") == "failed"


def test_non_failed_counter_state_is_never_touched():
    for counter in ("completed", "partial_success", "completed_unverified",
                    "no_changes_needed", "cancelled"):
        # Even if the rollup disagrees, only `failed` is ever adjusted.
        assert honest_failed_state_from_rollup(counter, "partial_success") == counter
        assert honest_failed_state_from_rollup(counter, "failed") == counter
