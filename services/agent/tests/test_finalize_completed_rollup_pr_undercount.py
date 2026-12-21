"""test_finalize_completed_rollup_pr_undercount.py — the SECOND blind spot of the
finalize terminal-state honesty reconcile
(``spec_pipeline_v2.honest_failed_state_from_rollup``).

Regression (prod spec_084f932, 2026-10-05, founder's own workspace — CoachAI):
ALL three todos completed with REAL PRs on their milestone rows
(Studyportal#200, v1API#349), yet the spec was stamped ``failed``. The finalize
PR counter ``_n_pr`` under-read to 0 (stale / cross-host ``all_ms_results`` lost
the PR URLs), so the state classifier picked ``failed`` (`_n_pr==0`). The
reconciler that runs next re-reads the DB, but ``roll_up_spec_state`` returns
``"completed"`` for an all-completed spec (NOT ``"partial_success"``) — and the
original promotion fired ONLY on a ``partial_success`` rollup. So the
all-completed-but-shipped shape fell straight through and the customer's two
PRs stayed buried under ``failed`` — the worst honesty inversion (told "failed,
no PRs created" when two PRs shipped).

Fix: when the rollup says every todo completed AND ≥1 PR is DURABLY recorded in
the DB (``durable_pr_count`` — counted by the caller from the spec + milestone
rows, proven not invented), promote ``failed`` → ``partial_success``. Never a
clean ``completed`` (the 0-PR invariant, spec_946ce13); never promotes when no
durable PR exists (a genuinely-empty failure stays failed).

Red before the ``durable_pr_count`` parameter existed (TypeError on the 3-arg
call); green after.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import honest_failed_state_from_rollup


def test_completed_rollup_with_durable_prs_is_promoted_to_partial():
    # spec_084f932: every todo completed, 2 real PRs in the DB, counter said
    # failed → honest floor is partial_success (shipped work surfaced).
    assert (
        honest_failed_state_from_rollup("failed", "completed", durable_pr_count=2)
        == "partial_success"
    )


def test_completed_rollup_with_one_durable_pr_is_promoted():
    assert (
        honest_failed_state_from_rollup("failed", "completed", durable_pr_count=1)
        == "partial_success"
    )


def test_completed_rollup_without_durable_prs_stays_failed():
    # No provable PR shipped → a 0-PR clean completion would be the spec_946ce13
    # lie; the promotion must NOT fire. (Also the default-arg / back-compat path.)
    assert honest_failed_state_from_rollup("failed", "completed", durable_pr_count=0) == "failed"
    assert honest_failed_state_from_rollup("failed", "completed") == "failed"


def test_promotion_is_never_a_clean_completed():
    # Even with durable PRs, the reconciler never claims a clean success.
    assert honest_failed_state_from_rollup("failed", "completed", durable_pr_count=9) != "completed"


def test_all_failed_rollup_stays_failed_even_with_a_stale_pr_row():
    # rollup=='failed' means 0 todos completed — a lingering PR row must not
    # launder a genuinely-failed spec into a success.
    assert honest_failed_state_from_rollup("failed", "failed", durable_pr_count=3) == "failed"


def test_nonterminal_rollup_stays_failed_even_with_durable_prs():
    assert honest_failed_state_from_rollup("failed", "executing", durable_pr_count=3) == "failed"


def test_partial_rollup_still_promotes_regardless_of_pr_count():
    # The original promotion path is unchanged by the new argument.
    assert honest_failed_state_from_rollup("failed", "partial_success", durable_pr_count=0) == "partial_success"
    assert honest_failed_state_from_rollup("failed", "partial_success", durable_pr_count=5) == "partial_success"


def test_non_failed_counter_is_never_touched_by_pr_count():
    for counter in ("completed", "partial_success", "completed_unverified",
                    "no_changes_needed", "cancelled"):
        assert honest_failed_state_from_rollup(counter, "completed", durable_pr_count=7) == counter
