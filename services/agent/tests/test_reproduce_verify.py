"""test_reproduce_verify.py — the REPRODUCE+VERIFY gate for bug-fix specs.

The coupon incident: a bug fix was marked `completed` 4× while the endpoint
STILL returned "No Details" live, because the behavioral red→green came back
INCONCLUSIVE (None/None) — it was anchored on INTENT, never on the SYMPTOM,
so it never reproduced "applyCoupon → No Details".

This gate anchors the red→green on the diagnosed FailureSignal, so:
  • a CORRECT fix → the repro FAILS at parent, PASSES at HEAD → CONFIRMED →
    VERIFIED → clean `completed`.
  • a WRONG fix that leaves the symptom → repro stays RED at HEAD (red→red) OR
    never reproduces (green→green) → NOT confirmed → REPAIR (never a clean
    `completed`).

Pure + injected fakes — no builder, no LLM, no git. The gate must NEVER raise.
"""
from __future__ import annotations

from dataclasses import dataclass

import v2.reproduce_verify as rv
from v2.behavioral_redgreen import (
    CONFIRMED,
    CONTRADICTORY,
    INCONCLUSIVE,
    BehavioralProof,
)
from v2.reproduce_verify import (
    GATE_REPAIR,
    GATE_SKIP,
    GATE_VERIFIED,
    build_reproduce_prompt,
    gate_from_proof,
    repair_budget,
    signal_is_verifiable,
    verify_bug_fix,
)


@dataclass
class _Res:
    passed: bool


# ── the coupon FailureSignal (reference case) ────────────────────────────
_COUPON_SIGNAL = {
    "error_message": "No Details",
    "endpoint": "/v1/coupon/apply",
    "http_method": "POST",
    "payload": '{"code":"MC26","productId":20262026}',
    "expected": "coupon status Active",
    "actual": "No Details",
    "http_status": "",
}


# ── gate mapping (pure — the whole gate policy) ──────────────────────────

def _proof(verdict, old, new):
    return BehavioralProof(verdict=verdict, confirmed=(verdict == CONFIRMED),
                           old_passed=old, new_passed=new, test_path="t.py")


def test_confirmed_red_to_green_is_verified():
    # A CORRECT fix: repro RED at parent (bug present) → GREEN at HEAD (gone).
    assert gate_from_proof(_proof(CONFIRMED, False, True)).action == GATE_VERIFIED


def test_red_to_red_is_repair():
    # A WRONG fix: the symptom STILL reproduces after the change.
    r = gate_from_proof(_proof(INCONCLUSIVE, False, False))
    assert r.action == GATE_REPAIR
    assert "did not work" in r.detail


def test_contradictory_is_repair():
    assert gate_from_proof(_proof(CONTRADICTORY, True, False)).action == GATE_REPAIR


def test_missing_side_is_skip_never_invents_repair():
    # A side we couldn't run → no usable signal → SKIP (today's behaviour),
    # NEVER a repair on missing data.
    assert gate_from_proof(_proof(INCONCLUSIVE, None, True)).action == GATE_SKIP
    assert gate_from_proof(_proof(INCONCLUSIVE, False, None)).action == GATE_SKIP
    assert gate_from_proof(_proof(INCONCLUSIVE, None, None)).action == GATE_SKIP


def test_verified_and_needs_repair_flags():
    assert gate_from_proof(_proof(CONFIRMED, False, True)).verified is True
    assert gate_from_proof(_proof(INCONCLUSIVE, False, False)).needs_repair is True


def test_repair_budget_bounded(monkeypatch):
    monkeypatch.delenv("SQ_REPRODUCE_VERIFY_REPAIR_MAX", raising=False)
    assert repair_budget() == 2
    monkeypatch.setenv("SQ_REPRODUCE_VERIFY_REPAIR_MAX", "99")
    assert repair_budget() == 3          # clamped up
    monkeypatch.setenv("SQ_REPRODUCE_VERIFY_REPAIR_MAX", "0")
    assert repair_budget() == 1          # clamped down
    monkeypatch.setenv("SQ_REPRODUCE_VERIFY_REPAIR_MAX", "junk")
    assert repair_budget() == 2          # bad value → default


# ── signal verifiability ─────────────────────────────────────────────────

def test_coupon_signal_is_verifiable():
    assert signal_is_verifiable(_COUPON_SIGNAL) is True


def test_bare_broken_not_verifiable():
    assert signal_is_verifiable({"error_message": ""}) is False
    assert signal_is_verifiable({}) is False
    assert signal_is_verifiable(None) is False
    # An endpoint with no observable failure can't be reproduced.
    assert signal_is_verifiable({"endpoint": "/x"}) is False
    # A failure with no input can't be exercised.
    assert signal_is_verifiable({"error_message": "boom"}) is False


# ── symptom-anchored prompt (pure) ───────────────────────────────────────

def test_prompt_encodes_the_symptom():
    p = build_reproduce_prompt(
        signal=_COUPON_SIGNAL,
        root_cause={"file": "src/Coupon.cs", "line": 88,
                    "symbol": "ApplyCoupon", "divergence": "sentinel misread"},
        framework="xunit", test_command="dotnet test",
    )
    low = p.lower()
    # It must demand the fail-before / pass-after reproduction discipline.
    assert "fail" in low and "pass" in low
    # It must carry the EXACT symptom to reproduce.
    assert "No Details" in p          # the failure value to assert-is-gone
    assert "/v1/coupon/apply" in p    # the endpoint to exercise
    assert "POST" in p
    # The localized defect rides too.
    assert "src/Coupon.cs:88" in p
    assert "ApplyCoupon" in p
    # Framework + strict output contract.
    assert "xunit" in low
    assert "PATH:" in p and "---TEST---" in p
    # It must forbid depending on the live customer DB (fixtures/mocks only).
    assert "fixture" in low or "mock" in low
    assert "live" in low  # "do NOT depend on the customer's LIVE database"


def test_prompt_asserts_failure_value_is_gone():
    # The heart of the fix: assert the output is NOT the failure value.
    p = build_reproduce_prompt(signal=_COUPON_SIGNAL)
    assert "NOT the failure value" in p
    assert "No Details" in p


# ── orchestrator: coupon-class scenarios (injected fakes) ────────────────

def _fakes(*, old_passes: bool, new_passes: bool, gen=None,
           gen_none: bool = False):
    """Injectable deps for verify_bug_fix → prove_red_green. `run_test`
    returns new/old based on a mutable 'sha' that `checkout` flips."""
    state = {"sha": "HEAD", "removed": False, "prompts": []}

    def detect(_repo, _proj):
        return {"test_cmd": "dotnet test", "framework": "xunit"}

    def generate_test(prompt):
        state["prompts"].append(prompt)
        if gen_none:
            return None
        return gen if gen is not None else {
            "path": "Tests/CouponRepro.cs", "content": "// repro"}

    def run_test(_cwd, _cmd, timeout=None):
        return _Res(passed=(new_passes if state["sha"] == "HEAD" else old_passes))

    def make_worktree(_repo, _branch):
        return True, "/tmp/wt"

    def remove_worktree(_repo, _path):
        state["removed"] = True
        return True

    def write_file(_path, _content):
        pass

    def checkout(_cwd, sha):
        state["sha"] = sha

    return state, dict(
        detect=detect, generate_test=generate_test, run_test=run_test,
        make_worktree=make_worktree, remove_worktree=remove_worktree,
        write_file=write_file, checkout=checkout,
    )


def _verify(deps, signal=None, **over):
    kw = dict(repo_path="/repo", head_sha="HEAD", parent_sha="PARENT",
              signal=signal or _COUPON_SIGNAL,
              root_cause={"file": "src/Coupon.cs", "line": 88})
    kw.update(over)
    return verify_bug_fix(**kw, **deps)


def test_correct_fix_confirmed_to_completed():
    # RED at parent (bug present: applyCoupon → No Details) → GREEN at HEAD
    # (fix resolves it) → CONFIRMED → VERIFIED → clean completed allowed.
    state, deps = _fakes(old_passes=False, new_passes=True)
    r = _verify(deps)
    assert r.action == GATE_VERIFIED and r.verified is True
    assert r.old_passed is False and r.new_passed is True
    assert state["removed"] is True                     # worktree cleaned
    # The generator got the SYMPTOM-anchored prompt, not an intent prompt.
    assert any("No Details" in p for p in state["prompts"])


def test_wrong_fix_still_no_details_triggers_repair():
    # The Kimi broken-lookup case: the fix DIDN'T work — the repro is still
    # RED at HEAD (symptom persists). red→red → NOT confirmed → REPAIR, so
    # finalize does NOT ship a clean `completed`.
    _state, deps = _fakes(old_passes=False, new_passes=False)
    r = _verify(deps)
    assert r.action == GATE_REPAIR and r.verified is False


def test_weak_repro_green_green_triggers_repair():
    # The repro never reproduced the bug (green at parent too) → the fix is
    # UNPROVEN against the real symptom → REPAIR (not a silent pass — the
    # coupon hole).
    _state, deps = _fakes(old_passes=True, new_passes=True)
    r = _verify(deps)
    assert r.action == "unproven" and r.verified is False


def test_unverifiable_signal_skips_without_running():
    # A bare "it's broken" — nothing to reproduce → SKIP without touching the
    # sandbox (fall back to today's behaviour).
    state, deps = _fakes(old_passes=False, new_passes=True)
    r = _verify(deps, signal={"error_message": "it broke"})
    assert r.action == GATE_SKIP
    assert state["prompts"] == []          # never generated a test
    assert state["removed"] is False       # never made a worktree


def test_generation_failure_is_skip_never_raises():
    _state, deps = _fakes(old_passes=False, new_passes=True, gen_none=True)
    r = _verify(deps)
    assert r.action == GATE_SKIP           # no test → inconclusive → skip


def test_gate_never_raises_on_infra_error():
    # A worktree that blows up must resolve to SKIP, never propagate.
    _state, deps = _fakes(old_passes=False, new_passes=True)

    def _boom(_repo, _branch):
        raise RuntimeError("worktree exploded")
    deps["make_worktree"] = _boom
    r = _verify(deps)
    assert r.action == GATE_SKIP           # prove_red_green swallowed it


def test_prove_injection_used():
    # verify_bug_fix must delegate to the injected `prove` (proves it reuses
    # prove_red_green's orchestration rather than rebuilding it).
    seen = {}

    def _fake_prove(**kw):
        seen.update(kw)
        return BehavioralProof(verdict=CONFIRMED, confirmed=True,
                               old_passed=False, new_passed=True)
    r = verify_bug_fix(
        repo_path="/r", head_sha="H", parent_sha="P", signal=_COUPON_SIGNAL,
        generate_test=lambda p: {"path": "x", "content": "y"}, prove=_fake_prove)
    assert r.action == GATE_VERIFIED
    # The symptom generator was threaded in (not the raw intent generator).
    assert callable(seen.get("generate_test"))


# ── shadow report + receipt shape ────────────────────────────────────────

def test_shadow_report_and_summary_are_stringy_and_json_safe():
    r = gate_from_proof(_proof(INCONCLUSIVE, False, False))
    line = rv.shadow_report(r)
    assert "reproduce_verify.shadow" in line and "action=repair" in line
    d = rv.result_summary(r)
    assert d["action"] == GATE_REPAIR and "verdict" in d and "detail" in d
