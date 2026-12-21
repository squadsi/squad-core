"""test_finalize_no_changes_durable_pr_undercount.py — the THIRD blind spot of the
finalize terminal-state honesty reconcile
(``spec_pipeline_v2.honest_no_changes_state_from_rollup``).

Regression class (the residual hole flagged in #584): the finalize PR counter
``_n_pr`` under-reads to 0 when a stale / cross-host ``all_ms_results`` snapshot
drops every milestone ``pr_url`` — proven in prod on the ``failed`` arm
(spec_084f932, spec_760e1bd0: durable PRs on every milestone row, yet stamped
``failed``). #583/#584 reconciled that ``failed`` arm against the DB. But when
the under-read coincides with every milestone ALSO reading ok
(``_n_fail==0 and _all_clean``), the SAME 0-PR read lands the spec in the
``no_changes_needed`` arm instead — so the customer is told "what you asked for
is already in place, no code changes were needed" and the spec is recorded as a
no-op, when the DB actually proves a PR shipped. The durable-PR reconciliation
was gated to ``_spec_final_state == "failed"`` ONLY, so the no_changes arm never
reached it.

The pre-existing ``failed`` reconciler cannot cover this arm — it returns its
input unchanged for any non-``failed`` counter state (asserted below: that is the
GAP). Fix: a sibling ``honest_no_changes_state_from_rollup`` that, when the DB
proves ≥1 durable PR AND the reconciled rollup shows real completed work,
promotes ``no_changes_needed`` → ``partial_success``. Never a clean ``completed``
(the 0-surfaced-PR invariant, spec_946ce13 — the under-read that hid the PR can
hide a failure too); a genuine no-op (no durable PR) stays ``no_changes_needed``.

Red before ``honest_no_changes_state_from_rollup`` existed (ImportError); green
after.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import (
    honest_failed_state_from_rollup,
    honest_no_changes_state_from_rollup,
)


def test_no_changes_with_durable_pr_and_completed_rollup_is_promoted():
    # Stale read stamped no_changes_needed; the DB proves a PR shipped and the
    # reconciled rollup says every todo completed → honest floor is
    # partial_success (shipped work, not a no-op).
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "completed", durable_pr_count=1)
        == "partial_success"
    )


def test_no_changes_with_durable_pr_and_partial_rollup_is_promoted():
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "partial_success", durable_pr_count=2)
        == "partial_success"
    )


def test_genuine_no_op_without_durable_pr_stays_no_changes():
    # A real no-op has no PR on any spec/milestone row → collect_durable_prs
    # returns {} → durable_pr_count==0 → the honest "already in place" stands.
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "completed", durable_pr_count=0)
        == "no_changes_needed"
    )
    # back-compat default arg
    assert (
        honest_no_changes_state_from_rollup("no_changes_needed", "completed")
        == "no_changes_needed"
    )


def test_promotion_is_never_a_clean_completed():
    # Even with many durable PRs the sibling never claims a clean success —
    # the under-read that hid the PR could hide a failure too (spec_946ce13).
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "completed", durable_pr_count=9)
        != "completed"
    )


def test_nonterminal_rollup_stays_no_changes_even_with_durable_prs():
    # A lingering PR row must not launder a spec whose todos did not actually
    # complete into a success.
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "executing", durable_pr_count=3)
        == "no_changes_needed"
    )
    assert (
        honest_no_changes_state_from_rollup(
            "no_changes_needed", "failed", durable_pr_count=3)
        == "no_changes_needed"
    )


def test_sibling_only_touches_the_no_changes_arm():
    # Never rewrites any other terminal state (so it composes with the failed
    # reconciler without stealing its cases).
    assert (
        honest_no_changes_state_from_rollup("completed", "completed", durable_pr_count=5)
        == "completed"
    )
    assert (
        honest_no_changes_state_from_rollup("failed", "completed", durable_pr_count=5)
        == "failed"
    )
    assert (
        honest_no_changes_state_from_rollup("partial_success", "completed", durable_pr_count=5)
        == "partial_success"
    )


def test_failed_reconciler_cannot_cover_the_no_changes_arm_this_is_the_gap():
    # The GAP that motivates the sibling: the existing failed reconciler returns
    # its input unchanged for a no_changes_needed counter state, so a
    # durably-shipped spec that landed in the no_changes arm would stay a false
    # no-op if we only had the failed reconciler. This is why a sibling exists.
    assert (
        honest_failed_state_from_rollup(
            "no_changes_needed", "completed", durable_pr_count=2)
        == "no_changes_needed"
    )
