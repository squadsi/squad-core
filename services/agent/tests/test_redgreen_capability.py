"""2026-10-13 — distinguish an INFRA red→red (the harness could not run the test
on this stack) from a GENUINE red→red (the symptom still reproduces).

A red→red used to always → REPAIR in the reproduce-verify gate; but Angular/.NET
probes that fail at BOTH shas because the sandbox can't run them (no node_modules,
no browser, compile/collect error) are NO SIGNAL — repairing them is a spurious,
model-escalated redo on infra noise. The probe now labels those `harness_incapable`
and (under redgreen-capability on) the gate SKIPs them instead of repairing.
"""
from __future__ import annotations

from v2.behavioral_redgreen import (
    CONFIRMED,
    INCONCLUSIVE,
    BehavioralProof,
    _looks_incapable,
    prove_red_green,
)
from v2.reproduce_verify import (
    GATE_REPAIR,
    GATE_SKIP,
    GATE_VERIFIED,
    gate_from_proof,
)


# ── the infra-vs-assertion classifier ─────────────────────────────────────
def test_looks_incapable_true_for_non_execution():
    for e in [
        "Error: Cannot find module '@angular/core'",
        "ModuleNotFoundError: No module named 'rest_framework'",
        "src/x.cs(5,9): error CS0103: The name 'foo' does not exist",
        "No binary for ChromeHeadless browser was found",
        "collected 0 items",
        "ng: command not found",
        "Build FAILED.",
    ]:
        assert _looks_incapable(e) is True, e


def test_looks_incapable_false_for_real_assertion_failure():
    for e in [
        "Assert.Equal() Failure\nExpected: 200\nActual:   500",
        "AssertionError: expected true to be false",
        "Expected '/home' to equal '/login'",
        "1 failed, 4 passed",
        "",
    ]:
        assert _looks_incapable(e) is False, e


def test_looks_incapable_false_on_real_world_runner_tails():
    # fable's adversarial tails: genuine red→reds whose output mentions a
    # browser/npm/'unable to find' but the suite DID run → must NOT be infra
    # (else a broken fix would wrongly SKIP instead of REPAIR).
    for e in [
        # karma: browser name on the failing line + an assertion
        "Chrome Headless 119.0 (Linux) AppComponent should route FAILED\n"
        "\tExpected 'a' to be 'b'",
        # jest via `npm test`: real failure + npm's always-on error trailer
        "Tests: 1 failed, 2 passed\nnpm error Lifecycle script `test` failed",
        # React Testing Library's canonical assertion
        "Unable to find an element with the text: Submit",
        # python unittest
        "Ran 10 tests in 0.5s\n\nFAILED (failures=1)",
    ]:
        assert _looks_incapable(e) is False, e


# ── the gate policy ────────────────────────────────────────────────────────
def _rr(detail):
    return BehavioralProof(
        verdict=INCONCLUSIVE, confirmed=False, old_passed=False, new_passed=False,
        framework="angular", test_command="ng test", test_path="t", detail=detail)


def test_infra_redred_skips_when_capability_on(monkeypatch):
    assert gate_from_proof(_rr("harness_incapable")).action == GATE_SKIP


def test_genuine_redred_always_repairs(monkeypatch):
    # a real "symptom persists" (ran on both sides, assertion failed) is NOT
    # harness_incapable → must still REPAIR even with capability on
    assert gate_from_proof(_rr("delta_not_red_green")).action == GATE_REPAIR


def test_green_green_and_confirmed_unchanged(monkeypatch):
    gg = BehavioralProof(verdict=INCONCLUSIVE, confirmed=False, old_passed=True,
                         new_passed=True, framework="dotnet", test_command="t",
                         test_path="t", detail="delta_not_red_green")
    assert gate_from_proof(gg).action == "unproven"  # no repair on green→green
    ok = BehavioralProof(verdict=CONFIRMED, confirmed=True, old_passed=False,
                         new_passed=True, framework="dotnet", test_command="t",
                         test_path="t", detail="")
    assert gate_from_proof(ok).action == GATE_VERIFIED


# ── end-to-end: the probe labels infra red→red as harness_incapable ────────
class _R:
    def __init__(self, passed, err=""):
        self.passed = passed
        self.error_output = err


def _deps(err):
    def run_test(wt, cmd, timeout=None):
        return _R(False, err)                      # both sides fail with `err`
    return dict(
        detect=lambda r, p: {"test_cmd": "ng test", "framework": "angular"},
        generate_test=lambda prompt: {"path": "t.spec.ts", "content": "x"},
        run_test=run_test, make_worktree=lambda r, b: (True, "/tmp/wt"),
        remove_worktree=lambda *a: None, write_file=lambda p, c: None,
        checkout=lambda w, s: None)


def _run(deps):
    return prove_red_green(repo_path="/r", head_sha="h", parent_sha="p",
                           todo="fix", acceptance_criteria=["c"], diff="", **deps)


def test_probe_labels_infra_redred(monkeypatch):
    p = _run(_deps("Cannot find module '@angular/core'"))
    assert p.verdict == INCONCLUSIVE and p.detail == "harness_incapable"


def test_probe_keeps_genuine_redred_as_delta(monkeypatch):
    p = _run(_deps("Expected 200 but received 500\nAssert failed"))
    assert p.verdict == INCONCLUSIVE and p.detail == "delta_not_red_green"
