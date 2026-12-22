"""The strict «ready» gate, part 2 (2026-12-22): requested items (plan → revision → diff), the clean-environment
import, the verdict text, the per-stage model presets (C2 / C3 comparison configs)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import types

import pytest

from agent.ci import pkg_import as pi
from v2 import requirements_coverage as rc
from v2.orchestration import gate_checks as gc
from v2.orchestration import success_gate as sg

REQUEST = ("Expose FixtureFunctionDefinition as part of the public API.\n"
           "- make FixtureFunctionDefinition generic, @final, with a one-line docstring\n"
           "- export it from pytest/__init__.py\n- the existing test suite must keep passing\n")
ITEMS = [{"id": "R1", "text": "FixtureFunctionDefinition is @final", "kind": "code"},
         {"id": "R2", "text": "FixtureFunctionDefinition has a one-line docstring", "kind": "code"},
         {"id": "R3", "text": "export it from pytest/__init__.py", "kind": "code"},
         {"id": "R4", "text": "the existing test suite must keep passing", "kind": "process"}]


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


# ── 3a. the checklist ───────────────────────────────────────────────────────────────────────────────────────────
def test_checklist_from_the_model_else_from_bullets():
    items, src = rc.extract_items(REQUEST, llm=lambda s, u, t: {"items": [
        {"text": "FixtureFunctionDefinition is @final", "kind": "code"}, {"text": "  "},
        {"text": "FixtureFunctionDefinition is @final", "kind": "code"},
        {"text": "keep the test suite passing", "kind": "weird"}]})
    assert src == "model" and [i["id"] for i in items] == ["R1", "R2"] and items[1]["kind"] == "process"
    items, src = rc.extract_items(REQUEST, llm=lambda s, u, t: {})
    assert src == "bullets" and len(items) == 3 and items[2]["kind"] == "process"


# ── 3b. the plan and its revisions ──────────────────────────────────────────────────────────────────────────────
def _todos(step1):
    return [{"id": "t1", "description": step1}, {"id": "t2", "description": "export FixtureFunctionDefinition"},
            {"id": "t3", "description": "run the suite"}]


def test_a_revision_that_drops_an_item_gets_it_back(monkeypatch):
    prior = {"id": "spec_v1", "analysis": {"requirements": {"items": ITEMS, "source": "model"}}}
    new_spec = {"id": "spec_v2", "analysis": {}, "user_message": REQUEST}
    todos = _todos("make FixtureFunctionDefinition generic in return type only")       # lost @final + docstring
    saved, todo_updates = {}, {}

    def llm(system, user, tool):
        assert "Step 1: make FixtureFunctionDefinition generic in return type only" in user
        assert "drop step 3" in user                         # the user's revision words reach the judge
        return {"rows": [{"id": "R1", "steps": [], "best_step": 1}, {"id": "R2", "steps": [], "best_step": 1},
                         {"id": "R3", "steps": [2]}, {"id": "R4", "steps": [0]}]}
    note = rc.on_plan(new_spec, todos, prior=prior, feedback="drop step 3, it duplicates step 2", llm=llm,
                      update_spec=lambda sid, analysis: saved.update({sid: analysis}),
                      update_todo=lambda tid, description: todo_updates.update({tid: description}))
    assert "I put them back" in note and "@final" in note and "(step 1)" in note
    assert rc.RESTORE_PREFIX + "FixtureFunctionDefinition is @final" in todos[0]["description"]
    assert todo_updates["t1"] == todos[0]["description"]
    rec = saved["spec_v2"]["requirements"]
    assert [r["id"] for r in rec["restored"]] == ["R1", "R2"] and rec["source"] == "model"   # carried, not re-extracted


def test_an_item_the_user_explicitly_dropped_is_not_put_back():
    prior = {"analysis": {"requirements": {"items": ITEMS}}}
    todos = _todos("generic FixtureFunctionDefinition")
    saved = {}
    llm = lambda s, u, t: {"rows": [{"id": "R1", "steps": [], "dropped_by_user": True}, {"id": "R2", "steps": [1]},  # noqa: E731
                                    {"id": "R3", "steps": [2]}, {"id": "R4", "steps": [0]}]}
    note = rc.on_plan({"id": "s2", "analysis": {}}, todos, prior=prior, feedback="no @final please", llm=llm,
                      update_spec=lambda sid, analysis: saved.update(analysis), update_todo=lambda *a, **k: None)
    assert "Removed from the checklist because you asked" in note and "put them back" not in note
    assert [i["id"] for i in saved["requirements"]["items"]] == ["R2", "R3", "R4"]
    assert "@final" not in todos[0]["description"]


def test_the_card_note_sits_above_the_action_lines():
    card = ("Here's my plan for: x\n  1. step\n\nReply ✅ to go, 📝 to tweak, or ❌ to cancel.\n\n---\n\n"
            "✅ Looks good — go\n📝 Tweak something\n❌ Cancel")
    out = rc.place_note(card, "⚠️ put back: «@final» (step 1)")
    assert out.index("put back") < out.index("Reply ✅") and out.rstrip().endswith("❌ Cancel")
    assert rc.place_note("plain card", "note") == "plain card\n\nnote" and rc.place_note("c", "") == "c"


def test_without_a_model_the_coverage_falls_back_to_identifiers():
    cov = rc.fallback_coverage(ITEMS, _todos("make FixtureFunctionDefinition generic, @final"))
    assert cov["R1"]["steps"] == [1] and cov["R4"]["steps"] == [0]


# ── 3c. the diff before «ready» ─────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def lib(tmp_path):
    origin = tmp_path / "origin"
    (origin / "src" / "pkg").mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    (origin / "src" / "pkg" / "__init__.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    ws = tmp_path / "spec" / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(ws))
    _git(ws, "checkout", "-qb", "squad/x")
    (ws / "src" / "pkg" / "__init__.py").write_text("x = 1\n\n\nclass FixtureFunctionDefinition:\n    pass\n")
    _git(ws, "commit", "-qam", "change")
    return ws


def test_verify_needs_evidence_that_really_exists(lib):
    base = subprocess.run(["git", "rev-parse", "main"], cwd=lib, capture_output=True, text=True).stdout.strip()

    def llm(system, user, tool):
        assert "class FixtureFunctionDefinition" in user          # the diff reaches the judge
        return {"rows": [
            {"id": "R1", "delivered": True, "evidence": [{"file": "src/pkg/__init__.py", "line": "@final"}]},
            {"id": "R2", "delivered": False, "why": "no docstring"},
            {"id": "R3", "delivered": True, "evidence": [{"file": "b/src/pkg/__init__.py",
                                                         "line": "+class FixtureFunctionDefinition:"}]}]}
    v = rc.verify(str(lib), base, ITEMS, gates={"tests": "green", "static": "clean"}, llm=llm)
    st = {r["id"]: r["status"] for r in v["rows"]}
    assert st == {"R1": "missing", "R2": "missing", "R3": "done", "R4": "done"}   # R1: hallucinated evidence
    assert v["requirements"] == rc.RED
    assert "2/4 delivered — MISSING" in rc.summary(v) and "@final" in rc.summary(v)
    v = rc.verify(str(lib), base, ITEMS, gates={"tests": "red", "static": "clean"}, llm=lambda *a: {})
    assert v["requirements"] == rc.NOT_RUN and {r["id"]: r["status"] for r in v["rows"]}["R4"] == "missing"


def test_a_removal_is_proven_by_the_removed_line(lib):
    base = subprocess.run(["git", "rev-parse", "main"], cwd=lib, capture_output=True, text=True).stdout.strip()
    (lib / "src" / "pkg" / "__init__.py").write_text("class FixtureFunctionDefinition:\n    pass\n")    # x = 1 removed
    items = [{"id": "R1", "text": "drop x = 1", "kind": "code"}]
    v = rc.verify(str(lib), base, items, llm=lambda s, u, t: {"rows": [
        {"id": "R1", "delivered": True, "evidence": [{"file": "src/pkg/__init__.py", "line": "x = 1", "removed": True}]}]})
    assert v["rows"][0]["status"] == "done" and v["rows"][0]["evidence"][0]["removed"]
    v = rc.verify(str(lib), base, items, llm=lambda s, u, t: {"rows": [
        {"id": "R1", "delivered": True, "evidence": [{"file": "src/pkg/__init__.py", "line": "-class Nope:"}]}]})
    assert v["rows"][0]["status"] == "missing"


def test_run_repairs_missing_items_then_rechecks(lib):
    base = subprocess.run(["git", "rev-parse", "main"], cwd=lib, capture_output=True, text=True).stdout.strip()
    state = {"fixed": False}
    spec = {"id": "s", "user_message": REQUEST, "analysis": {"requirements": {"items": ITEMS[:1]}}}

    def llm(system, user, tool):
        ok = state["fixed"]
        return {"rows": [{"id": "R1", "delivered": ok,
                          "evidence": [{"file": "src/pkg/__init__.py", "line": "@final"}] if ok else []}]}

    async def fixer(problems, details, recheck):
        assert problems == ["FixtureFunctionDefinition is @final"]
        (lib / "src" / "pkg" / "__init__.py").write_text("from typing import final\n\n\n@final\nclass F:\n    pass\n")
        state["fixed"] = True
        ok, left, _d = await recheck()
        return {"ok": ok, "rounds": [{"round": 1, "before": 1, "after": len(left)}], "files_changed": ["x"]}
    saved = {}
    res = asyncio.run(rc.run(str(lib), spec_id="s", base_sha=base, fixer=fixer, llm=llm, get_spec=lambda i: spec,
                             update_spec=lambda sid, analysis: saved.update(analysis)))
    assert res["requirements"] == rc.GREEN and res["rounds"][0]["after"] == 0
    assert saved["requirements"]["verdict"]["status"] == "green"


# ── 4. the clean-environment import ─────────────────────────────────────────────────────────────────────────────
def test_import_compare_only_counts_what_the_change_broke():
    head = {"install": {"ok": True}, "checks": {"import pytest": {"ok": False, "error": "ModuleNotFoundError: "
                                                                  "No module named 'typing_extensions'"},
                                                "import py": {"ok": True}, "smoke: mcp --version": {"ok": False}}}
    base = {"install": {"ok": True}, "checks": {"import pytest": {"ok": True}, "import py": {"ok": True},
                                                "smoke: mcp --version": {"ok": False}}}
    assert pi.compare(head, base) == [("import pytest", "ModuleNotFoundError: No module named 'typing_extensions'")]
    assert pi.compare({"install": {"ok": False, "error": "no build backend"}}, base)[0][0] == "install"
    assert pi.compare({"install": {"ok": False}}, {"install": {"ok": False}}) == []


def test_detect_a_python_distribution(tmp_path):
    assert pi.detect(str(tmp_path)) == {}
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "pytest"\n[project.scripts]\npytest = "x:y"\n'
                                             '[build-system]\nrequires = ["setuptools"]\n')
    d = pi.detect(str(tmp_path))
    assert d["dist"] == "pytest" and d["scripts"] == ["pytest"]


class _R:
    def __init__(self, passed=True, out=""):
        self.passed, self.error_output = passed, out


def test_import_run_is_red_when_the_head_breaks_the_clean_import(lib):
    import json

    def run_cmd(cwd, cmd, timeout):
        parts = cmd.split()
        out, label = parts[parts.index("--out") + 1], parts[parts.index("--label") + 1]
        ok = label == "base"
        json.dump({"not_run": "", "install": {"ok": True}, "meta": {"tops": ["pkg"]},
                   "checks": {"import pkg": {"ok": ok, "error": "" if ok else "ModuleNotFoundError: typing_extensions"}}},
                  open(out, "w"))
        return _R()
    res = asyncio.run(pi.run(str(lib), base_branch="main", run_cmd=run_cmd, plan={"dist": "pkg", "timeout": 60}))
    assert res["import"] == pi.RED and "FAILED — import pkg: ModuleNotFoundError" in pi.summary(res)


# ── the verdict: which checks ran, honest «ready except», never ready on a check that did not run ──────────────
def _ev(rec, monkeypatch):
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    prs = [{"url": "local://o/r/pull/1", "project_id": "p1"}]
    return sg.evaluate(prs=prs, builds={"p1": rec}, ci={"local://o/r/pull/1": {"state": "none"}},
                       blockers=[], started_at=0.0, now=10.0)


LINES = ["✅ Static checks (pre-commit — ran: ruff, pyright): clean — no new errors vs the base branch.",
         "✅ Repo tests (python -m pytest): 592 passed — no new failures vs the base commit."]


def test_items_missing_only_reads_ready_except(monkeypatch):
    rec = {"verdict": "green", "tests": "green", "static": "clean", "gates": 1, "requirements": "red",
           "pkg_import": "green", "requirements_missing": ["FixtureFunctionDefinition is @final"],
           "gate_lines": [*LINES, "❌ Requested items: 26/27 delivered — MISSING: FixtureFunctionDefinition is @final."]}
    v = _ev(rec, monkeypatch)
    assert v["status"] == sg.CI_RED and v["failing"][0]["checks"] == [gc.GATE_ITEMS]
    msg = sg.customer_message(v, "en")
    assert msg.startswith("⚠️ Ready for review EXCEPT") and "– FixtureFunctionDefinition is @final" in msg
    assert "ran: ruff, pyright" in msg and "Done" not in msg


def test_failing_tests_or_import_read_not_ready(monkeypatch):
    rec = {"verdict": "red_tests", "tests": "red", "static": "clean", "gates": 1, "requirements": "green",
           "pkg_import": "red", "gate_lines": ["❌ Repo tests (pytest): FAILED — 8 new failure(s) (1 hang)"]}
    v = _ev(rec, monkeypatch)
    assert v["status"] == sg.CI_RED and set(v["failing"][0]["checks"]) == {gc.GATE_TESTS, gc.GATE_IMPORT}
    msg = sg.customer_message(v, "en")
    assert msg.startswith("⚠️ NOT ready — Squad's own checks") and "8 new failure(s) (1 hang)" in msg


def test_a_check_that_did_not_run_is_never_ready(monkeypatch):
    rec = {"verdict": "green", "tests": "green", "static": "not_run", "gates": 1, "requirements": "green",
           "pkg_import": "none", "gate_lines": ["⚠️ Static checks (pre-commit — not run: ruff-format "
                                                 "(Executable uv not found)): not run"]}
    v = _ev(rec, monkeypatch)
    assert v["status"] == sg.NO_CI and v["prs"][0]["gate_not_run"] == [gc.GATE_STATIC]
    msg = sg.customer_message(v, "en")
    assert msg.startswith("⚠️ NOT verified — some of Squad's checks could not run") and "ruff-format" in msg


def test_ready_lists_the_checks_that_ran(monkeypatch):
    rec = {"verdict": "green", "tests": "green", "static": "clean", "gates": 1, "requirements": "green",
           "pkg_import": "green", "gate_lines": LINES}
    v = _ev(rec, monkeypatch)
    assert v["status"] == sg.VERIFIED
    msg = sg.verified_message(v, "en")
    assert msg.startswith("✅ Done") and "592 passed" in msg and "ran: ruff, pyright" in msg


def test_record_build_keeps_the_gate_fields():
    saved = {}
    pf = types.SimpleNamespace(tests="green", test_command="pytest", iterations=0, static="clean",
                               static_summary="s", static_tools="pre-commit", static_chat="", gate_lines=LINES,
                               tests_summary="592 passed", tests_new=[], requirements="red",
                               requirements_missing=["@final"], pkg_import="green")
    sg.record_build("spec_x", "p1", "green", pf=pf, update_spec=lambda sid, analysis: saved.update(analysis))
    rec = saved["sg_build:p1"]
    assert rec["gates"] == 1 and rec["requirements"] == "red" and rec["requirements_missing"] == ["@final"]
    assert gc.gate_problems(rec) == ([gc.GATE_ITEMS], [])


def test_preflight_ready_gates_feed_the_result(monkeypatch, tmp_path):
    from agent.ci import pkg_import, preflight, repo_tests, static_checks
    from v2 import requirements_coverage

    async def fake_static(cwd, **kw):
        return {"static": "clean", "tools": "pre-commit", "ran": ["ruff"], "rounds": []}

    async def fake_tests(cwd, **kw):
        return {"tests": "red", "command": "pytest", "new": ["t::a"], "summary": "Repo tests (pytest): FAILED",
                "rounds": [{"round": 1}], "files_changed": ["a.py"], "details": {"t::a": "boom"}}

    async def fake_items(cwd, **kw):
        assert kw["gates"] == {"tests": "red", "static": "clean"}
        return {"requirements": "green", "summary": "Requested items: 3/3 delivered", "missing": []}

    async def fake_import(cwd, **kw):
        return {"import": "not_run", "summary": "Clean-environment import (x): not run — no network"}
    monkeypatch.setattr(preflight, "_static_checks", fake_static)
    monkeypatch.setattr(repo_tests, "run", fake_tests)
    monkeypatch.setattr(requirements_coverage, "run", fake_items)
    monkeypatch.setattr(pkg_import, "run", fake_import)
    monkeypatch.setattr(static_checks, "merge_base", lambda cwd, b="": "abc")
    out = asyncio.run(preflight._ready_gates(str(tmp_path), base_branch="main", project_id="p", spec_id="",
                                             tenant_id="", build_cmd="true", on_status=None))
    assert out["files_changed"] == ["a.py"] and out["iterations"] == 1
    assert out["lines"][1].startswith("❌ Repo tests") and out["lines"][3].startswith("⚠️ Clean-environment")
    assert out["lines"][0].startswith("✅ Static checks") and out["lines"][2].startswith("✅ Requested items")


# ── per-stage models: the comparison presets ────────────────────────────────────────────────────────────────────
def test_stage_overrides_and_claude_prices():
    import model_setup as ms
    from cost import pricing
    rows = {s: (p, m) for s, p, m in ms.preset_rows("claude-plan-deepseek-code")}
    assert rows["planning"] == ("anthropic_api", "claude-sonnet-5-6")
    assert rows["execution"] == ("deepseek_direct", "deepseek-v4-pro")
    assert rows["static_repair"] == ("anthropic_api", "claude-sonnet-5-6")
    assert rows["atlas_summary"] == ("deepseek_direct", "deepseek-v4-flash")
    rows = {s: m for s, _p, m in ms.preset_rows("claude")}
    assert rows["atlas_summary"] == "claude-haiku-5-5" and rows["requirements_check"] == "claude-sonnet-5-6"
    rows = {s: m for s, _p, m in ms.preset_rows("claude-opus-plan")}
    assert rows["planning"] == rows["static_repair"] == "claude-opus-5-6" and rows["execution"] == "claude-sonnet-5-6"
    assert pricing.rates_for("anthropic/claude-sonnet-5-6", 1000, "anthropic_api") == (200.0, 1000.0, 10.0, 250.0)
    assert pricing.price_for_model("anthropic/claude-haiku-5-5", "anthropic_api") == (10, 50)
    assert pricing.price_for_model("anthropic.claude-sonnet-5", "") == (220, 1100)     # Bedrock rate unchanged


def test_repair_model_prefers_the_static_repair_stage(monkeypatch):
    import claude_runner
    from agent.ci import static_repair as sr
    from v2 import stage_models
    chains = {"static_repair": [("anthropic/claude-sonnet-5-6", "anthropic_api")],
              "execution": [("deepseek/deepseek-v4-pro", "deepseek_direct")]}
    monkeypatch.setattr(stage_models, "get_stage_models", lambda s: chains.get(s, []))
    monkeypatch.setattr(claude_runner, "_provider_creds_present", lambda p: True)
    monkeypatch.delenv("SQ_STATIC_REPAIR_MODEL", raising=False)
    assert sr.repair_model() == ("anthropic/claude-sonnet-5-6", "anthropic_api", "the static_repair stage model")
    chains.pop("static_repair")
    assert sr.repair_model()[0] == "deepseek/deepseek-v4-pro"
