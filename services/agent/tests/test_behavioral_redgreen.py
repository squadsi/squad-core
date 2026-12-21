"""test_behavioral_redgreen.py — focused red→green behavioural proof.

Proves the trust model the 2026-04-22 directive demands: only a test that goes
RED before the change and GREEN after it is CONFIRMED; everything else (flaky
red→red, weak green→green, any side we couldn't run) is INCONCLUSIVE and never
blocks. The orchestrator must NEVER raise and must ALWAYS clean up its worktree.
Pure + injected fakes — no builder, no LLM, no git.
"""
from __future__ import annotations

from dataclasses import dataclass

from v2.behavioral_redgreen import (
    CONFIRMED,
    CONTRADICTORY,
    INCONCLUSIVE,
    NEW_PASSES,
    PROVEN,
    UNVERIFIED,
    BehavioralProof,
    build_test_generation_prompt,
    classify_redgreen,
    proof_summary,
    proof_tier,
    prove_red_green,
    shadow_report,
)


# ── proof tiers (the honest "done" label) ────────────────────────────────
def test_proof_tier_confirmed_is_proven():
    assert proof_tier(CONFIRMED, False, True) == PROVEN


def test_proof_tier_rescues_new_passes():
    # the change's own test passes at HEAD but the RED baseline couldn't run
    assert proof_tier(INCONCLUSIVE, None, True) == NEW_PASSES


def test_proof_tier_red_red_is_unverified():
    assert proof_tier(INCONCLUSIVE, False, False) == UNVERIFIED


def test_proof_tier_both_none_is_unverified():
    assert proof_tier(INCONCLUSIVE, None, None) == UNVERIFIED


def test_proof_tier_green_green_is_unverified():
    assert proof_tier(INCONCLUSIVE, True, True) == UNVERIFIED


def test_proof_tier_contradictory_stays_contradictory():
    assert proof_tier(CONTRADICTORY, True, False) == CONTRADICTORY


def test_new_passes_is_not_full_proof():
    # a rescued positive must never be mistaken for a real red→green proof
    assert NEW_PASSES != PROVEN


def test_proof_summary_carries_tier():
    p = BehavioralProof(verdict=INCONCLUSIVE, confirmed=False,
                        old_passed=None, new_passed=True)
    assert proof_summary(p)["proof_tier"] == NEW_PASSES


def test_judged_is_distinct_and_recorder_assigned():
    from v2.behavioral_redgreen import JUDGED
    # judged is its own tier — never a full proof, never "no signal"
    assert JUDGED not in (PROVEN, NEW_PASSES, UNVERIFIED)
    # proof_tier() must NEVER emit judged — it's a red→green grader; judged is a
    # Jev secondary signal the recorder layers on top.
    for v in (CONFIRMED, INCONCLUSIVE, CONTRADICTORY):
        for old in (True, False, None):
            for new in (True, False, None):
                assert proof_tier(v, old, new) != JUDGED


@dataclass
class _Res:
    passed: bool


# ── verdict core (the whole trust model) ─────────────────────────────────

def test_red_to_green_is_confirmed():
    assert classify_redgreen(old_passed=False, new_passed=True) == CONFIRMED


def test_green_to_red_is_contradictory():
    assert classify_redgreen(old_passed=True, new_passed=False) == CONTRADICTORY


def test_green_to_green_inconclusive():
    # Weak test — doesn't discriminate the change.
    assert classify_redgreen(old_passed=True, new_passed=True) == INCONCLUSIVE


def test_red_to_red_inconclusive():
    # Flaky / infra / broken — red at BOTH revisions → discarded (the
    # 2026-04-22 objection, neutralised).
    assert classify_redgreen(old_passed=False, new_passed=False) == INCONCLUSIVE


def test_missing_side_inconclusive():
    assert classify_redgreen(old_passed=None, new_passed=True) == INCONCLUSIVE
    assert classify_redgreen(old_passed=False, new_passed=None) == INCONCLUSIVE
    assert classify_redgreen(old_passed=None, new_passed=None) == INCONCLUSIVE


def test_confirmed_flag_only_on_confirmed():
    assert BehavioralProof(CONFIRMED, True).confirmed is True
    for v in (INCONCLUSIVE, CONTRADICTORY):
        assert BehavioralProof(v, False).confirmed is False


# ── prompt builder (pure) ────────────────────────────────────────────────

def test_prompt_demands_fail_before_pass_after():
    p = build_test_generation_prompt(
        todo="Add a /health endpoint returning 200",
        acceptance_criteria=["GET /health returns 200"],
        diff="+ @app.get('/health')",
        framework="pytest",
    )
    low = p.lower()
    assert "fail" in low and "pass" in low          # the red→green requirement
    assert "pytest" in low                          # framework threaded
    assert "/health" in p                           # todo threaded
    assert "infrastructure" in low or "infra" in low  # the no-infra guard
    assert "PATH:" in p and "---TEST---" in p        # strict output contract


def test_prompt_excludes_the_diff_to_break_the_tautology():
    # QUALITY v3: the diff is NEVER shown to the test-writer — the test is
    # derived from INTENT (todo + acceptance), so red→green is an independent
    # oracle, not a rubber-stamp of whatever the diff did.
    p = build_test_generation_prompt(
        todo="add phone field", acceptance_criteria=["shows country code"],
        diff="SECRET_IMPLEMENTATION_" + "D" * 9000, framework="pytest")
    assert "SECRET_IMPLEMENTATION_" not in p     # the implementation is withheld
    assert "DIFF UNDER TEST" not in p
    assert "add phone field" in p and "country code" in p  # intent IS present
    assert "do NOT get to see the code change" in p


# ── orchestrator: happy path = red→green = CONFIRMED ─────────────────────

def _fakes(*, old_passes: bool, new_passes: bool, gen=None):
    """Build an injectable dependency set. `run_test` returns new/old result
    based on a mutable 'current sha' that `checkout` flips."""
    state = {"sha": "HEAD", "removed": False, "written": []}

    def detect(_repo, _proj):
        return {"test_cmd": "pytest -q", "build_cmd": "", "framework": "pytest"}

    def generate_test(_prompt):
        return gen if gen is not None else {"path": "tests/test_probe.py", "content": "def test_x():\n    assert True"}

    def run_test(_cwd, _cmd, timeout=None):
        return _Res(passed=(new_passes if state["sha"] == "HEAD" else old_passes))

    def make_worktree(_repo, _branch):
        return True, "/tmp/wt"

    def remove_worktree(_repo, _path):
        state["removed"] = True
        return True

    def write_file(path, _content):
        state["written"].append(path)

    def checkout(_cwd, sha):
        state["sha"] = sha

    return state, dict(
        detect=detect, generate_test=generate_test, run_test=run_test,
        make_worktree=make_worktree, remove_worktree=remove_worktree,
        write_file=write_file, checkout=checkout,
    )


def _call(deps, **over):
    kw = dict(repo_path="/repo", head_sha="HEAD", parent_sha="PARENT",
              todo="do x", acceptance_criteria=["x"], diff="+x")
    kw.update(over)
    return prove_red_green(**kw, **deps)


def test_orchestrator_confirmed_on_red_then_green():
    state, deps = _fakes(old_passes=False, new_passes=True)
    proof = _call(deps)
    assert proof.verdict == CONFIRMED and proof.confirmed is True
    assert proof.old_passed is False and proof.new_passed is True
    assert state["removed"] is True            # worktree cleaned up


def test_orchestrator_inconclusive_on_green_green():
    _state, deps = _fakes(old_passes=True, new_passes=True)
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and proof.confirmed is False


def test_orchestrator_contradictory_on_green_then_red():
    _state, deps = _fakes(old_passes=True, new_passes=False)
    proof = _call(deps)
    assert proof.verdict == CONTRADICTORY and proof.confirmed is False


def test_orchestrator_skips_when_no_test_command():
    _state, deps = _fakes(old_passes=False, new_passes=True)
    deps["detect"] = lambda _r, _p: {"test_cmd": "", "framework": "unknown"}
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and proof.detail == "no_test_command"


def test_orchestrator_inconclusive_when_generation_fails():
    _state, deps = _fakes(old_passes=False, new_passes=True, gen={})  # empty → fail
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and proof.detail == "generation_failed"


def test_orchestrator_never_raises_on_infra_error_and_cleans_up():
    state, deps = _fakes(old_passes=False, new_passes=True)

    def boom(_cwd, _cmd, timeout=None):
        raise RuntimeError("builder exploded")

    deps["run_test"] = boom
    proof = _call(deps)                      # must NOT raise
    assert proof.verdict == INCONCLUSIVE
    assert "infra_error" in proof.detail
    assert state["removed"] is True          # cleaned up even on failure


def test_orchestrator_inconclusive_when_old_side_checkout_fails():
    # If we can run HEAD (green) but the parent checkout fails, we have no red
    # baseline → INCONCLUSIVE, never a false CONFIRMED.
    state, deps = _fakes(old_passes=False, new_passes=True)

    def bad_checkout(_cwd, _sha):
        raise RuntimeError("detached head boom")

    deps["checkout"] = bad_checkout
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and proof.confirmed is False
    assert proof.new_passed is True and proof.old_passed is None
    assert state["removed"] is True


def test_orchestrator_worktree_failure_is_inconclusive():
    _state, deps = _fakes(old_passes=False, new_passes=True)
    deps["make_worktree"] = lambda _r, _b: (False, "no disk")
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and "worktree_failed" in proof.detail


# ── confirm-rate: framework timeout headroom + one bounded retry ──────────
def test_effective_timeout_gives_slow_stacks_headroom():
    from v2.behavioral_redgreen import _effective_timeout
    assert _effective_timeout("dotnet", 120) == 420   # cold-build headroom
    assert _effective_timeout("java", 120) == 420
    assert _effective_timeout("pytest", 120) == 120    # fast stacks unchanged
    assert _effective_timeout("dotnet", 600) == 600    # never shrinks a bigger base


def test_retry_hint_differs_by_failure_mode():
    from v2.behavioral_redgreen import _retry_hint
    assert "did not assert the NEW behaviour" in _retry_hint(True)   # green→green
    assert "self-contained UNIT-scope" in _retry_hint(False)         # red→red
    assert _retry_hint(True) != _retry_hint(False)


def _content_aware_fakes():
    """run_test reads the LAST-written content: a 'weak' test passes on both
    sides (green→green); a 'strong' test is red→green. generate_test returns weak
    first, strong on retry."""
    state = {"sha": "HEAD", "content": "", "gen": 0, "removed": False}

    def detect(_r, _p):
        return {"test_cmd": "pytest -q", "framework": "pytest"}

    def generate_test(_prompt):
        state["gen"] += 1
        return {"path": "tests/t.py",
                "content": "weak" if state["gen"] == 1 else "strong"}

    def run_test(_cwd, _cmd, timeout=None):
        if state["content"] == "weak":
            return _Res(passed=True)                       # passes on both sides
        return _Res(passed=(state["sha"] == "HEAD"))       # strong: red→green

    def write_file(_path, content):
        state["content"] = content

    def checkout(_cwd, sha):
        state["sha"] = sha

    def remove_worktree(_r, _p):
        state["removed"] = True
        return True

    return state, dict(
        detect=detect, generate_test=generate_test, run_test=run_test,
        make_worktree=lambda _r, _b: (True, "/tmp/wt"),
        remove_worktree=remove_worktree, write_file=write_file, checkout=checkout,
    )


def test_orchestrator_retry_rescues_a_weak_test():
    state, deps = _content_aware_fakes()
    proof = _call(deps)
    assert proof.verdict == CONFIRMED and proof.confirmed is True
    assert state["gen"] == 2                     # regenerated exactly once
    assert state["removed"] is True


def test_orchestrator_retry_never_downgrades():
    # both attempts weak (green→green) → stays INCONCLUSIVE, never worse.
    _state, deps = _fakes(old_passes=True, new_passes=True)
    proof = _call(deps)
    assert proof.verdict == INCONCLUSIVE and proof.confirmed is False


# ── shadow report + dataclass ────────────────────────────────────────────

def test_shadow_report_is_one_greppable_line():
    proof = BehavioralProof(CONFIRMED, True, old_passed=False, new_passed=True,
                            framework="pytest", test_command="pytest -q")
    line = shadow_report(proof)
    assert line.startswith("[redgreen.shadow]")
    assert "verdict=confirmed" in line and "confirmed=True" in line
    assert "\n" not in line


def test_proof_frozen():
    p = BehavioralProof(INCONCLUSIVE, False)
    try:
        p.verdict = "x"  # type: ignore[misc]
        raised = False
    except Exception:
        raised = True
    assert raised
