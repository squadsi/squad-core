"""sq-repro-gate (owner 2026-11-24, SQ-ca415d2a / Example v1API#468): the reproduce gate wrote its .NET test to
MAS.Tests/ (no .csproj) → never compiled → dotnet test ran the other tests → green→green «repro never reproduced the
bug» → draft with «لم يثبت الإصلاح». These tests replay that run offline and pin the fix."""
import os

import pytest

from v2 import reproduce_verify as rv
from v2 import test_placement as tp
from v2.behavioral_redgreen import CONFIRMED, INCONCLUSIVE, NOTES_MARK, prove_red_green
from v2.orchestration import pr_ready_gate as g

CSPROJ_TEST = """<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>
<PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.8.0" /><PackageReference Include="xunit" Version="2.6.1" />
<PackageReference Include="Microsoft.EntityFrameworkCore.InMemory" Version="8.0.0" />
<ProjectReference Include="..\\MAS.APII.csproj" /></ItemGroup></Project>"""
TEST_CS = "namespace MAS.APII.Tests;\npublic class NewAPIServiceScormProgressTests { }\n"
DIFF = ("diff --git a/MAS.Services/Services/NewAPIService.cs b/MAS.Services/Services/NewAPIService.cs\n"
        "-                        percent = 0,\n+                        percent = done ? 100 : 0,\n")


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before hold-info-only (default on now)."""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "MAS.APII" / "MAS.APII.Tests").mkdir(parents=True)
    (tmp_path / "MAS.APII" / "MAS.APII.Tests" / "MAS.APII.Tests.csproj").write_text(CSPROJ_TEST)
    (tmp_path / "MAS.APII" / "MAS.APII.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    (tmp_path / "MAS.Services").mkdir()
    (tmp_path / "MAS.Services" / "MAS.Services.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>')
    (tmp_path / "ExampleAcademy.sln").write_text("MAS.Services\\MAS.Services.csproj")
    return str(tmp_path)


def test_plan_finds_the_only_test_project_and_moves_the_stray_file(repo):
    p = tp.plan(repo, "dotnet", ["MAS.Services/Services/NewAPIService.cs"])
    assert [t["csproj"] for t in p["tests"]] == ["MAS.APII/MAS.APII.Tests/MAS.APII.Tests.csproj"]
    rel, t = tp.place(p, "MAS.Tests/NewAPIServiceScormProgressTests.cs")
    assert rel == "MAS.APII/MAS.APII.Tests/NewAPIServiceScormProgressTests.cs" and t["dir"] == "MAS.APII/MAS.APII.Tests"
    assert tp.place(p, "MAS.APII/MAS.APII.Tests/A.cs")[0] == "MAS.APII/MAS.APII.Tests/A.cs"
    note = tp.prompt_note(p)
    assert "MAS.APII/MAS.APII.Tests/" in note and "InMemory" in note
    assert tp.plan(repo, "pytest")["tests"] == [] and tp.place({"framework": "pytest"}, "t/x.py") == ("t/x.py", None)


def test_focused_command_runs_only_the_test_and_flags_a_non_run(repo):
    p = tp.plan(repo, "dotnet")
    cmd = tp.focused_command(p, "dotnet test ExampleAcademy.sln -v q", p["tests"][0], TEST_CS)
    assert "dotnet test MAS.APII/MAS.APII.Tests/MAS.APII.Tests.csproj" in cmd
    assert 'FullyQualifiedName~MAS.APII.Tests.NewAPIServiceScormProgressTests' in cmd and tp.NOT_RUN in cmd
    assert tp.not_run("x\nSQUAD-TEST-NOT-RUN") and tp.not_run("Foo.cs(3,1): error CS0103: x", "dotnet")
    assert not tp.not_run("Assert.Equal() Failure Expected: 100 Actual: 0", "dotnet")


class _Fake:
    """dotnet as it really behaves: a .cs outside a test project is never compiled; a solution run exits 0."""

    def __init__(self, repo):
        self.repo, self.side, self.cmds, self.prompts = repo, "", [], []

    def detect(self, repo, project=None):
        return {"test_cmd": "dotnet test ExampleAcademy.sln -v q", "framework": "dotnet"}

    def gen(self, prompt):
        self.prompts.append(prompt)
        return {"path": "MAS.Tests/NewAPIServiceScormProgressTests.cs", "content": TEST_CS}

    def checkout(self, cwd, sha):
        self.side = sha

    def run(self, cwd, command, timeout=None):
        self.cmds.append(command)
        inside = os.path.exists(os.path.join(cwd, "MAS.APII/MAS.APII.Tests/NewAPIServiceScormProgressTests.cs"))
        if "--filter" in command and inside:          # the test really runs: old code returns percent 0
            ok = self.side != "base"
            return type("R", (), {"passed": ok, "error_output": "" if ok else "Assert.Equal() Failure"})()
        return type("R", (), {"passed": True, "error_output": ""})()   # the repo's other tests

    def prove(self, **kw):
        return prove_red_green(repo_path=self.repo, head_sha="head", parent_sha="base", todo="t", diff=DIFF,
                               detect=self.detect, generate_test=self.gen, run_test=self.run,
                               make_worktree=lambda r, b: (True, r), remove_worktree=lambda r, w: True,
                               checkout=self.checkout, **kw)


def test_a_side_that_never_ran_is_no_signal_and_the_retry_says_why(repo):
    f = _Fake(repo)
    f.run = lambda cwd, command, timeout=None: type("R", (), {"passed": False,
                                                               "error_output": "Build FAILED\nSQUAD-TEST-NOT-RUN"})()
    p = f.prove(retry_context="SEED CTX")
    assert p.verdict == INCONCLUSIVE and p.old_passed is None and p.detail == "test_not_run"
    assert len(f.prompts) == 2 and "NEVER RAN" in f.prompts[1] and "SEED CTX" in f.prompts[1]
    assert "SEED CTX" not in f.prompts[0]


def _sig():
    return {"endpoint": "/v2/assigned-training", "http_method": "GET", "actual": "percent 0 for a completed SCORM course",
            "expected": "percent 100"}


def test_symptom_retries_carry_notes_and_seed_context_then_targeted_test(repo, monkeypatch):
    prompts, calls = [], []

    def gen(prompt):
        prompts.append(prompt)
        return {"path": "MAS.Tests/T.cs", "content": TEST_CS}

    def prove(**kw):
        calls.append(kw)
        kw["generate_test"]("INTENT" + NOTES_MARK + "RETRY — previous passed\n\nSEED")
        from v2.behavioral_redgreen import BehavioralProof
        if len(calls) == 1:
            return BehavioralProof(verdict=INCONCLUSIVE, confirmed=False, old_passed=True, new_passed=True)
        return BehavioralProof(verdict=CONFIRMED, confirmed=True, old_passed=False, new_passed=True, test_path="x")

    r = rv.verify_bug_fix(repo_path=repo, head_sha="h", parent_sha="p", signal=_sig(), diff=DIFF,
                          generate_test=gen, prove=prove, acceptance_criteria=["SCORM percent 100 when completed"])
    assert r.action == rv.GATE_VERIFIED and r.detail.startswith("targeted_test")
    assert "REPRODUCES the diagnosed bug" in prompts[0] and "RETRY — previous passed" in prompts[0]
    assert "seed" in calls[0]["retry_context"].lower() and "percent = done" in calls[0]["retry_context"]
    assert calls[1]["acceptance_criteria"] == ["SCORM percent 100 when completed"] and calls[1]["max_generations"] == 2
    assert r.as_dict()["tries"][0].startswith("repro:inconclusive")


def test_all_attempts_missed_is_recorded_as_exhausted(repo):
    from v2.behavioral_redgreen import BehavioralProof

    def prove(**kw):
        return BehavioralProof(verdict=INCONCLUSIVE, confirmed=False, old_passed=True, new_passed=True)
    r = rv.verify_bug_fix(repo_path=repo, head_sha="h", parent_sha="p", signal=_sig(),
                          generate_test=lambda p: None, prove=prove)
    d = r.as_dict()
    assert d["action"] == rv.GATE_UNPROVEN and d["exhausted"] is True and len(d["tries"]) == 2


def test_injected_prove_without_new_kwargs_keeps_old_behaviour(repo):
    from v2.behavioral_redgreen import BehavioralProof
    n = []

    def prove(*, repo_path, head_sha, parent_sha, todo, acceptance_criteria, diff, project, timeout_s, detect,
              generate_test, run_test, make_worktree, remove_worktree, write_file, checkout, worktree_branch):
        n.append(1)
        return BehavioralProof(verdict=INCONCLUSIVE, confirmed=False, old_passed=True, new_passed=True)
    r = rv.verify_bug_fix(repo_path=repo, head_sha="h", parent_sha="p", signal=_sig(),
                          generate_test=lambda p: None, prove=prove)
    assert r.action == rv.GATE_UNPROVEN and n == [1] and "tries" not in r.as_dict()


URL = "https://github.com/Example-Academy/v1API/pull/468"


def _an(exhausted):
    rvd = {"action": "unproven", "detail": "green->green: repro never reproduced the bug — fix unproven"}
    if exhausted:
        rvd.update(exhausted=True, tries=["repro:…", "targeted:…"])
    # the live record of SQ-ca415d2a at 11:37 (CI green on the PR head, gate blocked only by the reproduction)
    return {"reproduce_verify": rvd, "success_gate": {
        "status": "blocked", "positive": False, "reasons": ["blocker:repro_unproven"], "failing": [],
        "prs": [{"url": URL, "ci": "green", "verdict": "green", "sandbox": "green_build",
                 "project_id": "proj_27940e9afbc2"}]}}


def test_reprove_needs_only_unproven_or_skip_once():
    from v2 import repro_reprove as rr
    assert rr.needs({"reproduce_verify": {"action": "unproven"}})
    assert rr.needs({"reproduce_verify": {"action": "skip"}})
    assert not rr.needs({"reproduce_verify": {"action": "verified"}})
    assert not rr.needs({"reproduce_verify": {"action": "unproven", "reproved_at": 1.0}})
    assert rr.needs({"reproduce_verify": {"action": "unproven", "reproved_at": 1.0}}, force=True)
    assert not rr.needs({})


def test_no_time_left_in_finalize_skips_the_targeted_test_and_is_not_exhausted(repo):
    import time

    from v2.behavioral_redgreen import BehavioralProof
    n = []

    def prove(**kw):
        n.append(1)
        return BehavioralProof(verdict=INCONCLUSIVE, confirmed=False, old_passed=True, new_passed=True)
    r = rv.verify_bug_fix(repo_path=repo, head_sha="h", parent_sha="p", signal=_sig(),
                          generate_test=lambda p: None, prove=prove, fallback_by=time.monotonic() - 1)
    assert n == [1] and r.as_dict()["exhausted"] is False and r.action == rv.GATE_UNPROVEN

