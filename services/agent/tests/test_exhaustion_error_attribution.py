"""test_exhaustion_error_attribution — SISA 2026-09-23.

Root: on retry-exhaustion the finalize roll-up stamped the milestone error as
`todo_result.get("error") or "exhausted retries"`. When the FINAL attempt
returned ok=False with an EMPTY error, that collapsed to the literal
"exhausted retries" → `_classify_failure_cause` → "unknown", discarding the
real, classifiable error an EARLIER attempt produced. That milestone error is
what `v2/spec.py:update_milestone_status` re-classifies into the one
`failure_cause` ledger event the self-backlog reads, so the collapse fed the
'unknown' blind spot the founder keeps asking about.

Fix: v2/agents/exhaustion_error.py preserves the last ATTRIBUTABLE attempt
error across the retry loop and uses it as the exhaustion fallback. These tests
pin the red→green attribution AND the guards fable required (planner_blocked is
NOT preserved, so the cross-attempt stash can never trip the sibling-PR
reclassify flip; the helpers are pure, so cascade-abort / retry-feedback that
read `todo_result` directly are untouched; and `clear_todo` drops the stash on
SUCCESS so a later re-run of the same idx can't resurrect a now-fixed error — F1).
"""
from __future__ import annotations

from v2.agents.exhaustion_error import (
    clear_todo,
    exhaustion_error,
    stash_last_real_error,
)
from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause


# ── exhaustion_error: which string reaches the classifier ────────────────────
def test_red_bare_exhaustion_is_unknown():
    """RED: with no final error and nothing preserved, the fallback is the bare
    literal — which the live classifier cannot bucket (the blind spot)."""
    err = exhaustion_error("", None)
    assert err == "exhausted retries"
    assert _classify_failure_cause(err) == "unknown"


def test_green_preserved_error_is_attributed():
    """GREEN: an empty final error falls back to the preserved real error, which
    the SAME classifier now buckets to a concrete cause instead of 'unknown'."""
    err = exhaustion_error("", "preflight_red: dotnet build failed")
    assert err == "preflight_red: dotnet build failed"
    assert _classify_failure_cause(err) == "build"


def test_final_error_wins_over_preserved():
    """The final attempt's own non-empty error always takes precedence."""
    err = exhaustion_error("plan_verify_failed: files do not exist", "preflight_red")
    assert err.startswith("plan_verify_failed")
    assert _classify_failure_cause(err) == "plan_hallucinated_files"


def test_no_signal_anywhere_stays_generic():
    assert exhaustion_error("", "") == "exhausted retries"
    assert exhaustion_error(None, None) == "exhausted retries"


def test_truncation_to_500():
    assert len(exhaustion_error("", "x" * 600)) == 500
    assert len(exhaustion_error("y" * 900, None)) == 500


# ── stash_last_real_error: only preserve attributable, non-lifecycle causes ──
def test_stash_keeps_attributable_error():
    out = stash_last_real_error({}, 0, "preflight_red: build", _classify_failure_cause)
    assert out == {"0": "preflight_red: build"}


def test_stash_skips_unknown():
    """An unattributable error must never overwrite / seed the stash — it would
    just re-create the blind spot."""
    assert stash_last_real_error({}, 0, "exhausted retries", _classify_failure_cause) == {}
    assert stash_last_real_error({}, 0, "0 file changes", _classify_failure_cause) == {}
    assert stash_last_real_error({}, 0, "", _classify_failure_cause) == {}


def test_stash_skips_planner_blocked_no_reclassify_flip():
    """GUARD: a planner-block is deliberately NOT preserved cross-attempt. If it
    were, a preserved planner_blocked + a sibling PR would trip
    reclassify_empty_plan_with_sibling_pr and FLIP an exhausted milestone to
    no_changes — a lifecycle side effect this attribution-only fix must not add.
    (planner_emitted_empty_plan classifies to 'planner_blocked'.)"""
    assert _classify_failure_cause("planner_emitted_empty_plan") == "planner_blocked"
    assert stash_last_real_error({}, 0, "planner_emitted_empty_plan", _classify_failure_cause) == {}


def test_stash_last_attributable_wins_and_is_pure():
    """Later attributable errors overwrite earlier ones; the input dict is never
    mutated (so cascade-abort / retry-feedback reading todo_result are safe)."""
    seed = {"0": "preflight_red: build"}
    out = stash_last_real_error(seed, 0, "verbatim_spec_violation: renamed", _classify_failure_cause)
    assert out == {"0": "verbatim_spec_violation: renamed"}
    assert seed == {"0": "preflight_red: build"}  # input untouched (pure)


def test_stash_is_keyed_per_todo_index():
    out = stash_last_real_error({"0": "preflight_red: build"}, 1,
                                "all repos for project failed to clone", _classify_failure_cause)
    assert out == {"0": "preflight_red: build", "1": "all repos for project failed to clone"}


def test_stash_empty_error_leaves_prior_intact():
    """The exhausting final attempt (empty error) must not wipe a good cause a
    prior attempt preserved."""
    assert stash_last_real_error({"2": "preflight_red: build"}, 2, "", _classify_failure_cause) == {
        "2": "preflight_red: build"}


# ── clear_todo (fable F1): success drops the stash → no stale resurrection ────
def test_clear_todo_drops_idx_and_is_pure():
    seed = {"0": "preflight_red: build", "1": "verbatim_spec_violation: x"}
    out = clear_todo(seed, 0)
    assert out == {"1": "verbatim_spec_violation: x"}
    assert seed == {"0": "preflight_red: build", "1": "verbatim_spec_violation: x"}  # input untouched
    assert clear_todo(None, 3) == {}          # no stash → no-op
    assert clear_todo({"1": "e"}, 9) == {"1": "e"}  # absent idx → unchanged


def test_fail_then_success_then_rerun_exhaust_does_not_resurrect():
    """The end-to-end F1 contract, at the helper altitude the pipeline uses:
    attempt-1 fails with a real build error (stashed) → the todo SUCCEEDS, which
    clears its stash → a later customer re-run of the SAME idx exhausts with an
    EMPTY final error. Without the clear it would resurrect the already-fixed
    build error; with it the milestone honestly falls back to the generic
    literal (never a false, stale attribution)."""
    stash = stash_last_real_error({}, 0, "preflight_red: dotnet build failed", _classify_failure_cause)
    assert stash == {"0": "preflight_red: dotnet build failed"}
    stash = clear_todo(stash, 0)  # todo 0 succeeded
    assert stash == {}
    # re-run of idx 0 exhausts with an empty final error and nothing preserved
    err = exhaustion_error("", stash.get("0"))
    assert err == "exhausted retries"
    assert err != "preflight_red: dotnet build failed"


# ── DAG-parallel finalize now honors the recovered error (the follow-up the
#    2026-09-23 fix deferred: finalize_contracts.dag_mark_todo_failed collapsed
#    an empty final error to "exhausted retries" → "unknown", the same blind
#    spot on the multi-project/DAG path a real customer spec hit). ──────────────
def test_dag_mark_todo_failed_prefers_error_override(monkeypatch):
    from v2.orchestration import finalize_contracts as fc
    captured = {}
    monkeypatch.setattr("v2.spec.list_milestones_for_todo",
                        lambda tid: [{"id": "ms1", "status": "running"}], raising=False)
    monkeypatch.setattr("v2.spec.update_milestone_status",
                        lambda mid, status, error="": captured.update(status=status, error=error),
                        raising=False)
    # empty final error + a recovered override → the override is stamped, not the literal
    fc.dag_mark_todo_failed("todo_x", {"ok": False, "milestones": [{"id": "ms1"}], "error": ""},
                            error_override="preflight_red: dotnet build failed")
    assert captured["status"] == "failed"
    assert captured["error"] == "preflight_red: dotnet build failed"


def test_dag_mark_todo_failed_without_override_still_generic(monkeypatch):
    from v2.orchestration import finalize_contracts as fc
    captured = {}
    monkeypatch.setattr("v2.spec.list_milestones_for_todo",
                        lambda tid: [{"id": "ms1", "status": "running"}], raising=False)
    monkeypatch.setattr("v2.spec.update_milestone_status",
                        lambda mid, status, error="": captured.update(error=error), raising=False)
    # no override + empty error → unchanged generic fallback (behavior preserved)
    fc.dag_mark_todo_failed("todo_x", {"ok": False, "milestones": [{"id": "ms1"}], "error": ""})
    assert captured["error"] == "exhausted retries"
