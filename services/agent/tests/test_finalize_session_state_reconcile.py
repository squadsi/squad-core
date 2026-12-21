"""test_finalize_session_state_reconcile.py — the finalize SESSION-state reconcile
after the honest promotion (``spec_pipeline_v2.reconciled_session_state_after_promotion``).

Regression: when the finalize PR counter `_n_pr` under-reads to 0 (stale /
cross-host `all_ms_results`), finalize stamps BOTH the session AND the spec
`failed` (the `elif _n_pr == 0` arm) and persists the SESSION row first. The
honest-promotion block (#583/#586) then re-reads durable PRs from the DB and
lifts the SPEC `failed`|`no_changes_needed` → `partial_success` — but it only
ever rewrote the SPEC row, never the session. So the session stayed `failed`
for a spec that durably shipped a PR (prod spec_701b28 PR#203 /
spec_4d0444 PR#209: session=failed, spec=partial_success, real PR + commit_sha),
violating finalize's own partial convention (the `_n_fail>0` arm sets the
session `completed` for a partial spec — "session state has no partial; spec
does"). The admin/ops task record + SISA's own evidence mining then disagreed
with the truth.

The helper returns the session state the row should carry: `completed` ONLY when
the session is still `failed` AND the spec was promoted to `partial_success`;
otherwise unchanged.

Red before the helper existed (ImportError); green after.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import (
    reconciled_session_state_after_promotion as reconcile,
)

COMPLETED = "completed"


def test_failed_session_with_promoted_partial_spec_is_reconciled_to_completed():
    # The core bug: session persisted `failed` on the 0-PR under-read, spec then
    # promoted failed→partial_success by the durable-PR re-read → session must
    # follow the partial convention and become `completed` (prod spec_701b28).
    assert reconcile("failed", "partial_success", COMPLETED) == COMPLETED


def test_honest_gate_failed_then_spec_promoted_also_reconciles():
    # The honest_completion gate can set the SESSION `failed` (unaddressed
    # criterion) while #583's pre-existing code still promotes the SPEC to
    # partial_success on a durable PR. That path enters the promotion block too,
    # and converging the session to `completed` is correct (fable Q3).
    assert reconcile("failed", "partial_success", COMPLETED) == COMPLETED


def test_no_changes_arm_session_already_completed_is_untouched():
    # The `no_changes_needed` arm already wrote the session `completed`
    # (line ~9219), so even when its spec is promoted to partial_success the
    # session reconcile is a no-op — never rewrite a non-failed session.
    assert reconcile(COMPLETED, "partial_success", COMPLETED) == COMPLETED


def test_genuine_honest_fail_never_promoted_keeps_failed_session():
    # No durable PR → the spec is NOT promoted (stays `failed`), so the helper is
    # never asked to turn a real failure into `completed`.
    assert reconcile("failed", "failed", COMPLETED) == "failed"


def test_failed_session_with_no_changes_spec_stays_failed():
    # Defensive: a `failed` session whose spec somehow reads `no_changes_needed`
    # (not a `partial_success` promotion) is left untouched — only a genuine
    # failed→partial promotion reconciles.
    assert reconcile("failed", "no_changes_needed", COMPLETED) == "failed"


def test_non_failed_sessions_are_never_touched():
    for sess in ("completed", "cancelled", "expired", "executing_parallel"):
        assert reconcile(sess, "partial_success", COMPLETED) == sess
