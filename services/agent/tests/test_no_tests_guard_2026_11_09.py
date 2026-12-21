"""2026-11-09 — no-tests-guard (v2/no_tests_guard): Squad never writes tests unless the
user's own words ask. Synthetic fixtures modelled on the acmeAI#40 leak: the milestone
planner planned '<Svc>.Tests/<X>Tests.cs' (files_to_create + a '━━━ FILE:' block) and the
executor wrote it with a shell heredoc, past the write_file guard, into the commit."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from v2 import no_tests_guard as ntg
from v2 import test_policy as tp


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


# ── the ask (user's own words, conservative) ──────────────────────────────

AR_NO_TESTS = ("بدي نعيد بناء محرر الفانلات بالكامل، الرسم صعب التنقل والسحب، "
               "وبدي زر يكمل الخطوة الناقصة بالذكاء الاصطناعي")


@pytest.mark.parametrize("text,asked,reason", [
    (AR_NO_TESTS, False, "none"),
    ("Rebuild the funnel editor and add unit tests for the new service", True, "explicit"),
    ("اكتب اختبارات للخدمة الجديدة", True, "explicit"),
    ("ضيف تستات للـ endpoint", True, "explicit"),
    ("the login test page shows a blank screen", True, "mention"),       # conservative
    ("التست ما بيشتغل بعد التعديل", True, "mention"),                     # conservative
    ("بدنا نعمل اختبار للفانل قبل الإطلاق", False, "none"),               # a try-out, not code tests
    ("اختبارات وحدة للخدمة", True, "explicit"),
    ("fix the endpoint, no tests please", False, "none"),
    ("صلّح الصفحة بدون تستات", False, "none"),
    ("أضف صفحة اختبار للطلاب في الدورة", False, "none"),                  # a student exam
    ("enable Stripe test mode on checkout", False, "none"),
    ("run an A/B test on the landing page", False, "none"),
])
def test_decide_user_words(text, asked, reason):
    d = ntg.decide([text])
    assert (d["asked"], d["reason"]) == (asked, reason)


def test_user_texts_spec_and_project(monkeypatch):
    import db
    rows = {"spec_a": {"tenant_id": "t1", "user_message": AR_NO_TESTS, "initiative_id": None},
            "spec_p": {"tenant_id": "t1", "user_message": "Squad brief: add tests " + tp.MARK_OFF,
                       "initiative_id": "ini_1"}}
    monkeypatch.setattr(db, "fetch_one", lambda q, a: rows.get(a[0]))
    from initiatives import test_guard
    monkeypatch.setattr(test_guard, "owner_texts", lambda t, i: ["بدي صفحة فانل جديدة"])
    assert ntg.user_texts("spec_a") == [AR_NO_TESTS]
    # a project step: the decision-maker's own texts, never Squad's brief
    assert ntg.user_texts("spec_p") == ["بدي صفحة فانل جديدة"]
    assert ntg.decide_for("spec_p", "", where="t")["asked"] is False
    assert ntg.user_texts("", fallback="add tests please") == ["add tests please"]

    def boom(*a):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "fetch_one", boom)
    assert ntg.user_texts("spec_a", fallback="x") == ["x"]


# ── spec stage ────────────────────────────────────────────────────────────

def test_strip_spec_todos():
    todos = [
        {"title": "AI service: explain a funnel step", "description": "Add an endpoint that explains a step."},
        {"title": "Add unit tests for the guide endpoint",
         "description": "Write unit tests that cover supported and unsupported steps."},
        {"title": "Testing page for course exams", "description": "Build the exam page UI for students."},
    ]
    kept, idx, gone = ntg.strip_spec_todos(todos, False)
    assert [t["title"] for t in kept] == [todos[0]["title"], todos[2]["title"]]
    assert idx == [0, 2] and gone == ["Add unit tests for the guide endpoint"]
    assert ntg.strip_spec_todos(todos, True)[0] == todos            # asked → untouched
    only = [todos[1]]
    assert ntg.strip_spec_todos(only, False) == (only, [0], [])     # never drops every todo


def test_spec_generator_strip_uses_guard():
    from v2.agents import spec_generator as sg
    parsed = {"todos": [
        {"title": "AI service: explain a funnel step", "description": "Add an endpoint.", "todo_type": "code_change"},
        {"title": "Add unit tests for the guide endpoint", "todo_type": "code_change",
         "description": "Write unit tests that cover supported and unsupported steps."}]}
    assert sg._strip_unsolicited_test_todos(parsed, AR_NO_TESTS) == 1
    assert [t["title"] for t in parsed["todos"]] == ["AI service: explain a funnel step"]
    asked = {"todos": [dict(t) for t in parsed["todos"]] + [
        {"title": "Add unit tests for X", "description": "Write unit tests for X.", "todo_type": "code_change"}]}
    assert sg._strip_unsolicited_test_todos(asked, "and add unit tests please") == 0


# ── plan stage ────────────────────────────────────────────────────────────

def _plan():
    return {
        "machine_plan": {
            "files_to_modify": [{"path": "Controllers/GuideController.cs", "reason": "route"},
                                {"path": "Program.cs", "reason": "DI"}],
            "files_to_create": [{"path": "Services/GuideService.cs", "reason": "logic", "purpose": "Service"},
                                {"path": "Svc.Tests/GuideServiceTests.cs", "reason": "Unit tests", "purpose": "Tests"}],
            "files_to_delete": [],
            "tests_to_run": [{"command": "dotnet build Svc.sln", "required": True, "reason": "build"},
                             {"command": "dotnet test Svc.sln", "required": True, "reason": "Existing and new tests"}],
        },
        "executor_brief": ("━━━ FILE: Services/GuideService.cs (NEW) ━━━\nclass GuideService {}\n"
                           "━━━ FILE: Svc.Tests/GuideServiceTests.cs (NEW) ━━━\npublic class GuideServiceTests {}\n"
                           "━━━ FILE: Program.cs ━━━\n+++ NEW ---\nservices.AddScoped<GuideService>();\n"),
        "customer_summary": "x",
    }


def test_strip_plan_drops_planned_test_file_and_brief_block():
    new, dropped = ntg.strip_plan(_plan())
    assert dropped == ["Svc.Tests/GuideServiceTests.cs"]
    mp = new["machine_plan"]
    assert [f["path"] for f in mp["files_to_create"]] == ["Services/GuideService.cs"]
    assert [f["path"] for f in mp["files_to_modify"]] == ["Controllers/GuideController.cs", "Program.cs"]
    assert "GuideServiceTests" not in new["executor_brief"]
    assert "class GuideService {}" in new["executor_brief"] and "AddScoped<GuideService>" in new["executor_brief"]
    assert len(mp["tests_to_run"]) == 2          # running existing tests stays allowed
    # an all-test plan is left for the commit guard (an emptied plan only re-plans)
    p = _plan()
    p["machine_plan"]["files_to_modify"] = []
    p["machine_plan"]["files_to_create"] = p["machine_plan"]["files_to_create"][1:]
    assert ntg.strip_plan(p) == (p, [])


def test_strip_plan_text():
    t = json.dumps(_plan(), ensure_ascii=False)
    out = ntg.strip_plan_text(t, False, "ms_x", "spec_x")
    assert out != t and "GuideServiceTests.cs" not in out
    assert ntg.strip_plan_text(t, True) is t
    assert ntg.strip_plan_text("prose plan, not json", False) == "prose plan, not json"
    assert ntg.planner_rule(False).strip().startswith("6. TESTS")
    assert ntg.planner_rule(True) == ""


def test_planner_wiring_in_plan_milestone():
    import inspect

    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._plan_milestone)
    i_rule, i_gate = src.index("_ntg.planner_rule("), src.index("_mig.plan_files_gate(")
    i_strip = src.index("_ntg.strip_result(plan_text, result, _ntg_d")
    assert i_rule < i_gate < i_strip


# ── executor: shell writes ────────────────────────────────────────────────

HEREDOC = ("cat > Services/GuideService.cs <<'EOF'\nclass GuideService {}\nEOF\n"
           "cat > Svc.Tests/GuideServiceTests.cs <<'EOF'\npublic class T {}\nEOF\n"
           "dotnet build Svc.sln -v q 2>&1 | tail -8; dotnet test Svc.sln -v q 2>&1 | tail -8")


def test_shell_targets():
    assert ntg.shell_test_targets(HEREDOC) == ["Svc.Tests/GuideServiceTests.cs"]
    assert ntg.shell_test_targets("echo x > /dev/null; ls 2>&1 | tail -3") == []
    assert ntg.shell_test_targets("printf x | tee src/app/a.component.spec.ts") == ["src/app/a.component.spec.ts"]
    assert ntg.shell_test_targets("echo hi >> tests/test_api.py") == ["tests/test_api.py"]
    assert ntg.shell_test_targets("cat > src/app/a.component.ts <<'EOF'") == []


def test_shell_block_and_exec_tool(tmp_path):
    assert "BLOCKED" in ntg.shell_block(HEREDOC, {"tests_ok": False})
    assert ntg.shell_block(HEREDOC, {"tests_ok": True}) == ""
    assert ntg.shell_block(HEREDOC, {"tests_ok": False, "tests_remove_only": True}) == ""
    assert ntg.shell_block(HEREDOC, None) == ""
    from claude_runner import _exec_tool
    out = _exec_tool("bash", {"command": HEREDOC}, str(tmp_path), {"tests_ok": False})
    assert out.startswith("⛔ BLOCKED") and not (tmp_path / "Services").exists()


# ── commit stage ──────────────────────────────────────────────────────────

def test_commit_drops():
    ns = ("A\tServices/GuideService.cs\nA\tSvc.Tests/GuideServiceTests.cs\nM\tSvc.Tests/OldTests.cs\n"
          "M\tProgram.cs\nR100\tsrc/a.ts\tsrc/a.spec.ts\nD\ttests/test_gone.py\nC75\tx.py\ttests/test_x.py\n")
    d = ntg.commit_drops(ns)
    assert [(x["path"], x["action"]) for x in d] == [
        ("Svc.Tests/GuideServiceTests.cs", "remove"), ("Svc.Tests/OldTests.cs", "restore"),
        ("src/a.spec.ts", "remove"), ("tests/test_x.py", "remove")]
    # an owner-requested removal step may edit existing tests, never add one
    assert [x["path"] for x in ntg.commit_drops(ns, removal=True)] == [
        "Svc.Tests/GuideServiceTests.cs", "src/a.spec.ts", "tests/test_x.py"]


SLN = """Microsoft Visual Studio Solution File, Format Version 12.00
Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Svc", "Svc.csproj", "{11111111-1111-1111-1111-111111111111}"
EndProject
Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Svc.Tests", "Svc.Tests\\Svc.Tests.csproj", "{22222222-2222-2222-2222-222222222222}"
EndProject
Global
	GlobalSection(ProjectConfigurationPlatforms) = postSolution
		{11111111-1111-1111-1111-111111111111}.Debug|Any CPU.Build.0 = Debug|Any CPU
		{22222222-2222-2222-2222-222222222222}.Debug|Any CPU.Build.0 = Debug|Any CPU
	EndGlobalSection
EndGlobal
"""


def test_strip_sln():
    new, guids = ntg.strip_sln(SLN, ["Svc.Tests/Svc.Tests.csproj"])
    assert guids == ["22222222-2222-2222-2222-222222222222"]
    assert "Svc.Tests" not in new and "22222222" not in new
    assert '"Svc.csproj"' in new and "11111111-1111-1111-1111-111111111111}.Debug" in new
    assert ntg.strip_sln(SLN, ["Other/Other.csproj"]) == (SLN, [])


def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _run(argv, cwd, deadline_seconds=60):
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    return SimpleNamespace(stdout=p.stdout, stderr=p.stderr, returncode=p.returncode, ok=p.returncode == 0)


def _repo():
    d = tempfile.mkdtemp()
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    files = {"Svc.csproj": "<Project/>", "Program.cs": "// app\n",
             "Svc.sln": SLN.replace(SLN[SLN.index('Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Svc.Tests"'):SLN.index("Global")], "").replace(
                 "\t\t{22222222-2222-2222-2222-222222222222}.Debug|Any CPU.Build.0 = Debug|Any CPU\n", ""),
             "Legacy.Tests/LegacyTests.cs": "// customer test, untouched\n",
             "Legacy.Tests/EditedTests.cs": "// customer test v1\n"}
    for k, v in files.items():
        Path(d, k).parent.mkdir(parents=True, exist_ok=True)
        Path(d, k).write_text(v)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "base")
    # the step: prod code + a new test project wired into the .sln + an edit of a customer test
    Path(d, "Services").mkdir()
    Path(d, "Services/GuideService.cs").write_text("class GuideService {}\n")
    Path(d, "Program.cs").write_text("// app\n// guide\n")
    Path(d, "Svc.Tests").mkdir()
    Path(d, "Svc.Tests/Svc.Tests.csproj").write_text("<Project/>")
    Path(d, "Svc.Tests/GuideServiceTests.cs").write_text("public class T {}\n")
    Path(d, "Legacy.Tests/EditedTests.cs").write_text("// customer test v2 (by the step)\n")
    Path(d, "Svc.sln").write_text(SLN)
    _git(d, "add", "-A")
    return d


def test_apply_commit_guard_end_to_end():
    d = _repo()
    dropped = ntg.apply_commit_guard(d, _run, decision={"asked": False, "removal": False, "reason": "none"})
    assert sorted(x["path"] for x in dropped) == [
        "Legacy.Tests/EditedTests.cs", "Svc.Tests/GuideServiceTests.cs", "Svc.Tests/Svc.Tests.csproj"]
    staged = sorted(_git(d, "diff", "--cached", "--name-only").split())
    assert staged == ["Program.cs", "Services/GuideService.cs"]           # prod code stays
    assert not Path(d, "Svc.Tests/GuideServiceTests.cs").exists()          # the new test is gone
    assert Path(d, "Legacy.Tests/EditedTests.cs").read_text() == "// customer test v1\n"   # restored
    assert Path(d, "Legacy.Tests/LegacyTests.cs").read_text() == "// customer test, untouched\n"
    sln = Path(d, "Svc.sln").read_text()
    assert "Svc.Tests" not in sln and '"Svc.csproj"' in sln                 # the build stays whole
    _git(d, "commit", "-q", "-m", "step")
    assert sorted(_git(d, "show", "--name-only", "--format=", "HEAD").split()) == [
        "Program.cs", "Services/GuideService.cs"]


def test_commit_guard_wired_before_git_commit():
    src = Path(os.path.dirname(ntg.__file__), "..", "claude_runner.py").read_text()
    i_guard = src.index("_no_tests_guard.commit_step(tmpdir, safe_run, pr_meta, task, changed_files, _meta)")
    i_commit = src.index('["git", "commit", "-m", _commit_msg]')
    i_nodel = src.index("No-deletion guarantee (founder rule 2026-05-21)")
    assert i_nodel < i_guard < i_commit
    assert "_no_tests_guard.shell_block(cmd, bctx)" in src


# ── the one-line hooks ────────────────────────────────────────────────────

def test_plan_decision_and_strip_result(monkeypatch):
    seen = {}

    def fake_decide_for(spec_id, task, fallback="", where=""):
        seen.update(spec_id=spec_id, fallback=fallback, where=where)
        return {"asked": False, "removal": False, "reason": "none"}
    monkeypatch.setattr(ntg, "decide_for", fake_decide_for)
    d = ntg.plan_decision({"data": {"todo_pipeline_v2": {"spec_id": "spec_1"}}}, {"description": "x"}, AR_NO_TESTS)
    assert d["asked"] is False and seen == {"spec_id": "spec_1", "fallback": AR_NO_TESTS, "where": "planner"}
    res = SimpleNamespace(analysis="old")
    t = json.dumps(_plan(), ensure_ascii=False)
    out = ntg.strip_result(t, res, d, "ms_1")
    assert "GuideServiceTests" not in out and res.analysis == out
    res2 = SimpleNamespace(analysis="old")
    assert ntg.strip_result(t, res2, {"asked": True}, "ms_1") is t and res2.analysis == "old"
    assert ntg.strip_result(t, None, d) != t                       # no result object: still stripped


def test_spec_strip_helper():
    todos = [{"title": "Explain a funnel step", "description": "Add an endpoint."},
             {"title": "Add unit tests for the guide", "description": "Write unit tests for the guide."}]
    kept, old, n = ntg.spec_strip(list(todos), [0, 3], AR_NO_TESTS)
    assert n == 1 and old == [0] and kept == todos[:1]
    assert ntg.spec_strip(list(todos), [0, 3], "with unit tests please") == (todos, [0, 3], 0)


def test_commit_step_filters_changed_files(monkeypatch):
    d = _repo()
    monkeypatch.setattr(ntg, "user_texts", lambda spec_id="", fallback="": [AR_NO_TESTS])
    meta: dict = {}
    files = ["Services/GuideService.cs", "Program.cs", "Svc.Tests/GuideServiceTests.cs",
             "Svc.Tests/Svc.Tests.csproj", "Legacy.Tests/EditedTests.cs", "Svc.sln"]
    out = ntg.commit_step(d, _run, {"spec_id": "spec_1"}, "brief", files, meta)
    assert out == ["Services/GuideService.cs", "Program.cs", "Legacy.Tests/EditedTests.cs", "Svc.sln"]
    assert sorted(meta["no_tests_guard_dropped"]) == [
        "Legacy.Tests/EditedTests.cs", "Svc.Tests/GuideServiceTests.cs", "Svc.Tests/Svc.Tests.csproj"]
    # asked in the user's own words → nothing touched
    d2 = _repo()
    monkeypatch.setattr(ntg, "user_texts", lambda spec_id="", fallback="": ["add unit tests too"])
    assert ntg.commit_step(d2, _run, {"spec_id": "spec_1"}, "brief", files, {}) == files
