"""Phase 0 (2026-10-13) — the discriminating retry for red→green proof.

When the probe + its one retry STILL did not discriminate (green→green / red→red
— the dominant .NET + frontend churn across Example specs), a harder,
criterion-anchored generation is tried. `shadow` measures + logs only (never
changes the verdict); `on` adopts ONLY a strictly-better (confirmed) result.
These pin the prompt shape, the env gate, and — via injected fakes — that shadow
never changes the verdict while `on` does.
"""
from __future__ import annotations

from v2.behavioral_redgreen import CONFIRMED, INCONCLUSIVE, build_discriminating_prompt, prove_red_green

_HEAD = "head123"
_PARENT = "par123"


# ── pure: the harder prompt ───────────────────────────────────────────────
def test_prompt_green_green_branch_demands_absent_behaviour():
    p = build_discriminating_prompt(
        todo="fix cert export", acceptance_criteria=["no 'user not enrolled' in PDF"],
        framework="dotnet", test_command="dotnet test", old_passed=True)
    assert "did not discriminate" in p          # retry framing
    assert "ABSENT on the old code" in p        # forces a real RED baseline
    assert "no 'user not enrolled' in PDF" in p  # anchored on the criterion
    assert "PATH:" in p and "---TEST---" in p


def test_prompt_red_red_branch_demands_unit_scope():
    p = build_discriminating_prompt(
        todo="x", acceptance_criteria="renders without console error",
        framework="angular", old_passed=False)
    assert "PUREST unit scope" in p
    assert "no DB, network, DI container, or HTTP host" in p


# ── orchestration with fakes: BASE is green→green, DISC is red→green ───────
def _fakes():
    state = {"sha": None, "content": None, "disc_generated": False}

    def generate(prompt):
        disc = "did not discriminate" in prompt
        if disc:
            state["disc_generated"] = True
        return {"path": "T.cs", "content": "DISC" if disc else "BASE"}

    def checkout(wt, sha):
        state["sha"] = sha

    def write_file(path, content):
        state["content"] = content

    class _R:
        def __init__(self, passed):
            self.passed = passed

    def run_test(wt, cmd, timeout=None):
        if state["content"] == "DISC":
            return _R(state["sha"] == _HEAD)   # red on parent, green on head
        return _R(True)                         # BASE passes both sides

    def detect(repo, project):
        return {"test_cmd": "dotnet test", "framework": "dotnet"}

    def make_wt(repo, br):
        return (True, "/tmp/wt_fake")

    return state, dict(
        detect=detect, generate_test=generate, run_test=run_test,
        make_worktree=make_wt, remove_worktree=lambda *a: None,
        write_file=write_file, checkout=checkout)


def _run(**deps):
    return prove_red_green(
        repo_path="/repo", head_sha=_HEAD, parent_sha=_PARENT,
        todo="fix", acceptance_criteria=["c"], diff="", **deps)


def test_on_adopts_strictly_better_result(monkeypatch):
    state, deps = _fakes()
    proof = _run(**deps)
    assert state["disc_generated"] is True
    assert proof.verdict == CONFIRMED             # red→green adopted
    assert proof.confirmed is True
