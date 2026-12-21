"""test_spec_lifecycle_honesty.py — the two 2026-07-02 Stripe-saga fixes.

One message produced THREE live specs (pending_approval + revising +
failed) and the 'failed' one had actually concluded cleanly with zero
changes. Fix 1: a new spec supersedes its session's stale pre-execution
specs. Fix 2: all-clean zero-PR finalize = 'no_changes_needed', with an
honest customer line — never 'failed'.
"""
from __future__ import annotations

import inspect
import pathlib


def test_persist_bundle_supersedes_stale_specs():
    from v2 import spec as vspec
    src = inspect.getsource(vspec.persist_spec_bundle)
    assert "superseded" in src
    # strictly pre-execution — approved/executing work is never touched
    assert "'generating', 'pending_approval', 'revising'" in src
    assert src.index("UPDATE specs") < src.index("spec = create_spec(")
    assert "non-fatal" in src


def test_new_state_registered_everywhere():
    from v2.spec import _SPEC_STATES
    assert "no_changes_needed" in _SPEC_STATES
    from commands.bootstrap import _SPEC_TERMINAL
    assert "no_changes_needed" in _SPEC_TERMINAL  # /status treats it terminal
    root = pathlib.Path(__file__).resolve().parents[1]
    dbsrc = (root / "db.py").read_text()
    # supervision active-count now consumes the canonical terminal set
    assert "_spec_terminal_list()" in dbsrc
    from v2.states import SPEC_TERMINAL
    assert "no_changes_needed" in SPEC_TERMINAL
    mig = (root / "alembic" / "versions" / "067_no_changes_needed_state.py").read_text()
    assert "no_changes_needed" in mig and "specs_state_valid" in mig


def test_finalize_all_clean_zero_pr_is_not_failed():
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()
    # 2026-09-11: widened 1800→2800 — the honest completed_unverified summary
    # (_will_be_unverified + the state-aware _format_final_summary call) now sits
    # between `_all_clean` and the terminal-state derivation, pushing the
    # `failed`-state line further down. 2026-10-18: widened 2800→4000 — the
    # empty-repo "no base branch" branch (_no_base_blocked → partial_success, #630)
    # adds more honest lines in the same region. 2026-10-19: widened 4000→5000 —
    # the all-out-of-scope CI/CD/deploy-artifact branch (_deploy_scope_blocked →
    # partial_success, deploy-scope-notice) folds into the same _no_base_blocked
    # terminal and adds more honest lines here. The invariant (no_changes_needed +
    # honest-failure both derived here) is unchanged, just spread over more lines.
    # 2026-10-29: widened 5000→5600 — the success-gate summary arg + ⚠️ card send.
    # 2026-11-09: widened 5600→6000 — cardfix: the gate blockers are named and the card's
    # leftover slots localized on the one-card send line.
    # 2026-11-21: widened 6000→7000 — sq-card-1121: the card goes into the one-card box (open_box) before the
    # terminal-state derivation; the send itself moved to result_settle.dispatch at the end of finalize.
    block = src.split("_all_clean = all(", 1)[1][:7000]
    assert '"no_changes_needed"' in block
    # honest customer line rides with the state, in both languages
    assert "already" in block and "أصلاً" in block
    # the old honest-failure rule survives for genuinely-empty runs
    assert '_spec_final_state = "failed"' in block


def test_finalize_ok_false_never_masquerades_as_no_changes():
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()
    guard = src.split("_all_clean = all(", 1)[1][:200]
    assert 'r.get("ok") is not False' in guard
