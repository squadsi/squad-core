"""2026-11-04 migfix — a migration step exhausted 3/3 with 0 files each, the same
plan reused every time (owner, approved «اي» 06:59). Synthetic fixtures only:
made-up repos / paths / commands, no customer data.

  (a) migration todos write files by hand; scaffolding
      tools get a dedicated budget; background long tools + sleep polling refused.
  (b) a 0-file attempt re-plans with the evidence.
  (c) a code-change plan must name concrete files.
  (d) the owner reads the real reason, in his language.
Flags off → legacy behaviour.
"""
from __future__ import annotations

import json
import subprocess
import types

import pytest

import exec_build_budget as ebb
from v2.agents import plan_reuse_guard as prg
from v2.agents.planning import migration_authoring as mig
from v2.orchestration import contract_redo as cr
from v2.orchestration import failure_copy as fcopy
from v2.orchestration import spec_pipeline as SP
from v2.orchestration import spec_pipeline_v2 as P
from v2.orchestration import zero_change_replan as zcr

FLAGS = ("SQ_EXEC_SCAFFOLD_TIMEOUT_S", "SQ_EXEC_SLEEP_MAX_S")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    ebb._reset_for_tests()
    yield
    ebb._reset_for_tests()


def _all_off(monkeypatch):
    pass


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "widgets-api"
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    return str(d)


PLACEHOLDER_PLAN = json.dumps({
    "machine_plan": {"files_to_modify": [], "files_to_delete": [],
                     "files_to_create": [{"path": "Shop.Data/Migrations/<timestamp>_RetireOldWidgets.cs",
                                          "reason": "new migration"}],
                     "tests_to_run": [{"command": "dotnet ef migrations add RetireOldWidgets"}]},
    "executor_brief": "Run dotnet ef migrations add RetireOldWidgets, then fill Up/Down.",
    "customer_summary": "Old widgets get retired.",
})
CONCRETE_PLAN = json.dumps({
    "machine_plan": {"files_to_modify": [{"path": "Shop.Data/Migrations/ShopDbContextModelSnapshot.cs"}],
                     "files_to_delete": [],
                     "files_to_create": [
                         {"path": "Shop.Data/Migrations/20261104120000_RetireOldWidgets.cs"},
                         {"path": "Shop.Data/Migrations/20261104120000_RetireOldWidgets.Designer.cs"}]},
    "executor_brief": "Write the migration by hand.",
    "customer_summary": "Old widgets get retired.",
})


# ── (a) exec guard ──────────────────────────────────────────────────────────

def test_sleep_polling_is_refused_and_recorded(repo):
    skip, t, tracked = ebb.guard("sleep 200; tail -15 /tmp/gen.log", repo, 300, {})
    assert skip and skip.startswith("[refused]") and "sleep 200" in skip
    assert tracked is False
    ev = ebb.read_evidence(repo)
    assert ev and ev[-1]["kind"] == "sleep_poll_refused"


@pytest.mark.parametrize("cmd", ["sleep 5 && curl -s localhost:5000/health", "echo sleeping", "git status"])
def test_short_or_no_sleep_runs(repo, cmd):
    assert ebb.guard(cmd, repo, 300, {})[0] is None


def test_sleep_shorter_timeout_is_left_alone(repo):
    """A bare sleep whose own timeout is shorter (the runner's timeout test) still runs."""
    assert ebb.guard("sleep 60", repo, 1, {})[0] is None


def test_sleep_minutes_unit(repo):
    assert ebb.longest_sleep_s("sleep 4m") == 240
    assert ebb.guard("sleep 1m; cat x", repo, 300, {})[0]


@pytest.mark.parametrize("cmd", [
    "nohup dotnet ef migrations add X --project Shop.Data > /tmp/ef.log 2>&1 &",
    "dotnet build Shop.sln > /tmp/build.log 2>&1 &",
    "setsid npm run build",
])
def test_background_long_tools_refused(repo, cmd):
    skip, _t, _tr = ebb.guard(cmd, repo, 1800, {})
    assert skip and skip.startswith("[refused]")


@pytest.mark.parametrize("cmd", [
    "dotnet build Shop.sln 2>&1 | tail -5",
    "dotnet restore Shop.sln && dotnet build Shop.sln -v q",
    "npm run build &> /tmp/b.log",
])
def test_foreground_builds_not_refused(repo, cmd):
    skip, _t, tracked = ebb.guard(cmd, repo, 600, {})
    assert skip is None and tracked is True


def test_scaffold_gets_dedicated_budget(repo):
    cmd = "cd . && dotnet ef migrations add RetireOldWidgets --project Shop.Data --startup-project Shop.Api"
    skip, t, tracked = ebb.guard(cmd, repo, 290, {"preflight_enabled": False})
    assert skip is None and t == 1200 and tracked is True


def test_scaffold_budget_env(repo, monkeypatch):
    monkeypatch.setenv("SQ_EXEC_SCAFFOLD_TIMEOUT_S", "900")
    assert ebb.guard("alembic revision --autogenerate -m x", repo, 60, {})[1] == 900


def test_scaffold_timeout_memo_is_separate_from_build_memo(repo):
    cmd = "dotnet ef migrations add RetireOldWidgets"
    ebb.note_timeout(True, repo, cmd, 1200)
    skip, _t, _tr = ebb.guard(cmd, repo, 1200, {})
    assert skip and skip.startswith("[skipped]") and "by hand" in skip
    # a build is NOT skipped because the scaffold tool hung
    assert ebb.guard("dotnet build Shop.sln", repo, 600, {})[0] is None


def test_slow_and_timeout_calls_become_evidence(repo):
    res = types.SimpleNamespace(timed_out=True, duration_s=300.4, returncode=-15, proc_snapshot={})
    ebb.after_builder_run(True, repo, "dotnet build Shop.sln -v q", res, 300)
    slow = types.SimpleNamespace(timed_out=False, duration_s=757.0, returncode=0, proc_snapshot={})
    ebb.after_builder_run(True, repo, "dotnet ef migrations add RetireOldWidgets", slow, 1200)
    ev = ebb.read_evidence(repo)
    assert [e["kind"] for e in ev] == ["timeout", "slow"]
    assert ev[1]["scaffold"] is True and ev[0]["build"] is True
    ebb.clear_evidence(repo)
    assert ebb.read_evidence(repo) == []


# ── (a) prompts ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,scope,want", [
    ("Add a migration that retires the old widget templates", None, True),
    ("أضف ترحيل لقاعدة البيانات يعطّل القوالب القديمة", None, True),
    ("Retire old widgets", ["db_schema"], True),
    ("Fix the typo on the pricing page", None, False),
])
def test_migration_detection(text, scope, want):
    assert mig.is_migration_todo(text, scope=scope) is want


# ── (c) plan validator ──────────────────────────────────────────────────────

def test_placeholder_plan_is_rejected_concrete_is_accepted():
    assert SP._extract_plan_file_paths(PLACEHOLDER_PLAN) == []          # files_expected=0 (the live shape)
    prob = mig.plan_files_problem(PLACEHOLDER_PLAN, SP._extract_plan_file_paths)
    assert "files_expected=0" in prob and "<timestamp>" in prob
    assert mig.plan_files_problem(CONCRETE_PLAN, SP._extract_plan_file_paths) == ""
    mixed = json.loads(CONCRETE_PLAN)
    mixed["machine_plan"]["files_to_create"].append({"path": "Shop.Data/Migrations/YYYYMMDDHHMMSS_X.cs"})
    assert "placeholder" in mig.plan_files_problem(json.dumps(mixed), SP._extract_plan_file_paths)


@pytest.mark.parametrize("p,want", [
    ("src/utils/timestamp.ts", False), ("Shop.Data/Migrations/20261104_X.cs", False),
    ("Migrations/<ts>_X.cs", True), ("src/*.cs", True), ("Migrations/{stamp}_X.cs", True)])
def test_placeholder_paths(p, want):
    assert mig.is_placeholder_path(p) is want


def test_plan_files_gate_is_wired_in_the_planner():
    import inspect
    src = inspect.getsource(SP._plan_milestone)
    gate = src.index("_mig.plan_files_gate(")
    assert gate < src.index("ok_flag = result.ok")
    assert "_pf_err or _vs.empty_plan_error(milestone[\"id\"], (" in src and "_mig.resume_block_reason(" in src


# ── (b) zero-change re-plan ─────────────────────────────────────────────────

def _zero(err=""):
    return {"ok": False, "error": "", "milestones": [
        {"milestone_id": "ms_syn", "ok": False, "files_changed": [], "error": err}]}


def test_is_zero_change():
    assert zcr.is_zero_change(_zero()) is True
    assert zcr.is_zero_change(_zero("execution produced 0 file changes")) is True
    assert zcr.is_zero_change({"ok": True, "milestones": []}) is False
    assert zcr.is_zero_change(_zero("NO_CHANGES_NEEDED: already present")) is False
    assert zcr.is_zero_change(_zero("CONTRACT_ROUTE_LOCK_VIOLATION …")) is False
    tr = _zero()
    tr["milestones"][0]["files_changed"] = ["a.cs"]
    assert zcr.is_zero_change(tr) is False
    tr = _zero()
    tr["milestones"][0]["no_diff"] = True
    assert zcr.is_zero_change(tr) is False
    assert zcr.is_zero_change({"ok": False, "error": "", "milestones": []}) is False


def test_planner_section_is_prepended_and_generic_unchanged():
    ev = zcr.summary([{"attempt": 1, "evidence": [
        {"kind": "timeout", "cmd": "dotnet build Shop.sln", "seconds": 300}], "error": ""}])
    out = cr.planner_prior_failure_context("CTX", zcr.PLAN_ERROR_PREFIX + ev)
    assert out.startswith("## ⚠️ THE PREVIOUS ATTEMPT") and out.endswith("CTX")
    assert "TIMED OUT after 300 s" in out and "CONCRETE repo-relative path" in out
    assert cr.planner_prior_failure_context("CTX", "plan_parse_failed").startswith("CTX")


@pytest.mark.asyncio
async def test_prepare_retry_marks_only_on_a_zero_change_note(monkeypatch):
    import v2.spec as VS
    monkeypatch.setattr(VS, "list_milestones_for_todo",
                        lambda tid: [{"id": "ms_syn", "status": "failed"}, {"id": "ms_done", "status": "complete"}])
    monkeypatch.setattr(VS, "update_milestone_status", lambda *a, **k: None)
    monkeypatch.setattr(P._cr, "record_retry_attempt", lambda *a, **k: 2)
    monkeypatch.setattr(P._cr, "mark_contract_redo_replan", lambda mid, err: False)
    monkeypatch.setattr(P._ws_pool, "is_enabled", lambda: False)
    marked = []
    monkeypatch.setattr(P._zcr, "mark_replan", lambda mid, note: marked.append((mid, note)))
    await P._parallel_prepare_retry({"id": "s"}, "todo_syn", {}, idx=0, last_attempt_no=1)
    assert marked == []
    await P._parallel_prepare_retry({"id": "s"}, "todo_syn", {}, idx=0, last_attempt_no=1,
                                    zero_change_note="attempt 1: wrote 0 files", zero_change_mids=["ms_syn"])
    assert marked == [("ms_syn", "attempt 1: wrote 0 files")]


async def _noop(*_a, **_k):
    return None


async def _drive_dag(monkeypatch, repo, attempts=3):
    """Run the DAG retry loop on a synthetic todo whose attempts all write 0 files;
    the fake executor leaves tool evidence like the live case."""
    seen = {"feedback": [], "prep": [], "final": None}
    monkeypatch.setattr(P, "_get_todo", lambda tid: {"id": tid, "project_ids": ["proj_syn"],
                                                     "title": "Retire old widgets (migration)"})
    monkeypatch.setattr(P, "_safe_send", _noop)
    monkeypatch.setattr(P, "_resolve_spec_id_for_pool", lambda *a, **k: "spec_syn")
    monkeypatch.setattr(P._ws_pool, "is_enabled", lambda: False)
    monkeypatch.setattr(P, "_zc_ws_paths", lambda session, todo: [repo])
    import v2.spec as VS
    monkeypatch.setattr(VS, "list_milestones_for_todo",
                        lambda tid: [{"id": "ms_syn", "status": "planning", "project_id": "proj_syn"}])
    monkeypatch.setenv("SQ_MAX_ATTEMPTS_PER_TODO", str(attempts))
    script = [("dotnet ef migrations add RetireOldWidgets", 757.0, False),
              ("dotnet build Shop.sln -v q", 300.4, True), None]

    async def _fake_pipeline(*, feedback="", **_k):
        n = len(seen["feedback"])
        seen["feedback"].append(feedback)
        step = script[n] if n < len(script) else None
        if step:
            res = types.SimpleNamespace(timed_out=step[2], duration_s=step[1], returncode=0, proc_snapshot={})
            ebb.after_builder_run(True, repo, step[0], res, 1200)
        else:
            ebb.guard("sleep 200; tail /tmp/ef.log", repo, 300, {})
        return {"todo_id": "todo_syn", "ok": False, "error": "", "milestones": [
            {"milestone_id": "ms_syn", "ok": False, "files_changed": [], "error": "",
             "project_name": "Widgets API"}]}
    monkeypatch.setattr(P, "_run_one_todo_full_pipeline_v2", _fake_pipeline)

    async def _prep(*a, **k):
        seen["prep"].append(k)
    monkeypatch.setattr(P, "_parallel_prepare_retry", _prep)
    monkeypatch.setattr(P._fc, "dag_mark_todo_failed",
                        lambda tid, tr, error_override=None: seen.__setitem__("final", (error_override, tr)))

    def _persist(sid, v2d, session=None):
        if session is not None:
            session.setdefault("data", {})["todo_pipeline_v2"] = v2d
    monkeypatch.setattr(P, "_v2_persist", _persist)
    session = {"id": "sid_syn", "phone": "p", "data": {"todo_pipeline_v2": {
        "todo_ids": ["todo_syn"], "total": 1, "branches_per_project": [],
        "last_touch_per_project": [], "completed_todos": []}}}
    await P._run_one_todo_parallel_v2(session=session, spec={"id": "spec_syn"}, idx=0, wa_send=_noop)
    return seen


@pytest.mark.asyncio
async def test_dag_zero_change_replans_with_evidence_and_reports_real_reason(monkeypatch, repo):
    seen = await _drive_dag(monkeypatch, repo)
    assert len(seen["feedback"]) == 3
    assert "ZERO file changes" in seen["feedback"][1] and "ran 757 s" in seen["feedback"][1]
    assert "TIMED OUT after 300 s" in seen["feedback"][2]
    notes = [k.get("zero_change_note") for k in seen["prep"]]
    assert "ran 757 s" in notes[0] and "TIMED OUT after 300 s" in notes[1]
    assert all(k.get("zero_change_mids") == ["ms_syn"] for k in seen["prep"])
    err, tr = seen["final"]
    assert err.startswith(zcr.EXHAUST_PREFIX)
    assert "scaffold_s=757" in err and "timeout_s=300" in err and "sleep_polls=1" in err
    assert P._classify_failure_cause(err) == "executor_no_writes"
    reason, _nxt = fcopy.customer_failure(tr["milestones"][0]["error"], lang="ar")
    assert "13 دقيقة" in reason and "5 دقايق" in reason and "مش من طلبك" in reason
    reason_en, _ = fcopy.customer_failure(err)
    assert "about 13 min" in reason_en and "timed out after 5 min" in reason_en


def test_step_failure_lines_use_reader_lang():
    err = zcr.exhaustion_error([{"attempt": 1, "evidence": [
        {"kind": "timeout", "cmd": "dotnet build S.sln", "seconds": 300}], "error": ""}])
    tr = {"ok": False, "reader_lang": "ar", "milestones": [
        {"ok": False, "error": err, "project_name": "Widgets API"}]}
    out = fcopy.step_failure_lines({}, tr, 1, 12, ["", "_x_", ""])
    assert any("بناء الكود وقف" in line for line in out)
    assert fcopy.NEXT_PLAIN_AR in out   # verifyfix 2026-11-12: never a generic «by hand»
