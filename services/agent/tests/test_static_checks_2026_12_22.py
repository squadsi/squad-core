"""pytest #14853 trial run 2 (2026-12-22): verify with the repo's OWN linters / type checkers, new errors only, through
the build self-heal loop; a local git host never waits for CI; «after Squad's own repair attempts» only when a
repair really ran."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import types

import pytest

from agent.ci import static_check_runner as scr
from agent.ci import static_checks as sc

MYPY_BASE = "src/_pytest/doctest.py:10: error: old problem  [misc]\n"
MYPY_HEAD = (MYPY_BASE + "src/_pytest/fixtures.py:89: error: Incompatible redefinition (redefinition with type "
             "\"Callable\")  [misc]\nsrc/_pytest/fixtures.py:90: note: see this\n")


def test_parse_mypy_skips_notes_and_strips_line_numbers():
    errs = scr.parse(MYPY_HEAD)
    assert len(errs) == 2
    keys = [k for k, _ in errs]
    assert keys[1].startswith("src/_pytest/fixtures.py|error: Incompatible redefinition")
    assert errs[1][1].startswith("src/_pytest/fixtures.py:89: error:")


def test_parse_ruff_concise_and_full_format():
    concise = "src/_pytest/fixtures.py:89:5: TC004 Move import 'typing_extensions.TypeVar' out of type-checking block"
    full = ("E501 Line too long (124 > 120)\n  --> src/_pytest/fixtures.py:1311:121\n   |\n")
    a, b = scr.parse(concise), scr.parse(full)
    assert a[0][1].startswith("src/_pytest/fixtures.py:89:5: TC004")
    assert b[0][1] == "src/_pytest/fixtures.py:1311:121: E501 Line too long (124 > 120)"


def test_hook_errors_counts_failed_hooks_only():
    out = ("ruff check...............................................................Failed\n"
           "- hook id: ruff\n- exit code: 1\n\n"
           "src/_pytest/fixtures.py:89:5: TC004 Move import out of type-checking block\n"
           "ruff format..............................................................Passed\n"
           "trailing whitespace......................................................Failed\n"
           "- hook id: trailing-whitespace\n- exit code: 1\n- files were modified by this hook\n\nFixing a.py\n"
           "check yaml...........................................(no files to check)Skipped\n")
    errs = scr.hook_errors(out)
    assert [k.split("|")[0] for k, _ in errs] == ["src/_pytest/fixtures.py", "hook:trailing-whitespace"]


def test_new_errors_subtracts_the_baseline_counts():
    base = {"errors": {"a.py|E1 x": 1}}
    head = {"errors": {"a.py|E1 x": 2, "b.py|E2 y": 1},
            "examples": {"a.py|E1 x": ["a.py:1: E1 x", "a.py:9: E1 x"], "b.py|E2 y": ["b.py:3: E2 y"]}}
    assert scr.new_errors(head, base) == ["a.py:9: E1 x", "b.py:3: E2 y"]
    assert scr.new_errors(base, base) == []


def test_render_stays_under_the_builder_tail():
    txt = scr.render([f"src/f{i}.py:{i}: error: something long " + "x" * 80 for i in range(100)], 3)
    assert len(txt) <= 1900 and "more" in txt.splitlines()[-1]
    assert txt.startswith("SQUAD_STATIC: 100 new error(s)")


def _write_plan(tmp_path, checks):
    p = tmp_path / "plan.json"
    p.write_text(json.dumps({"checks": checks, "files": ["a.py"], "timeout": 60}))
    return str(p)


def test_runner_compare_reports_new_errors_only(tmp_path, monkeypatch, capsys):
    (tmp_path / "a.py").write_text("x = 1\n")
    plan = _write_plan(tmp_path, [{"kind": "mypy"}])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scr, "_tool", lambda c, f, cwd, d: scr.parse(MYPY_BASE))
    assert scr.main(["r", "record", "--plan", plan, "--out", str(tmp_path / "base.json")]) == scr.CLEAN
    monkeypatch.setattr(scr, "_tool", lambda c, f, cwd, d: scr.parse(MYPY_HEAD))
    capsys.readouterr()
    assert scr.main(["r", "compare", "--plan", plan, "--baseline", str(tmp_path / "base.json")]) == scr.NEW
    out = capsys.readouterr().out
    assert "1 new error(s)" in out and "fixtures.py:89" in out and "doctest.py" not in out


def test_runner_not_run_is_never_clean(tmp_path, monkeypatch, capsys):
    plan = _write_plan(tmp_path, [{"kind": "pre-commit"}])
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise scr.NotRun("could not install pre-commit: no network")
    monkeypatch.setattr(scr, "_precommit", boom)
    assert scr.main(["r", "record", "--plan", plan, "--out", str(tmp_path / "b.json")]) == scr.NOT_RUN
    assert scr.main(["r", "compare", "--plan", plan, "--baseline", str(tmp_path / "b.json")]) == scr.NOT_RUN
    assert "SQUAD_STATIC_NOT_RUN" in capsys.readouterr().out


def test_detect_precommit_with_mypy_hook(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n-   repo: https://github.com/pre-commit/mirrors-mypy\n    rev: v1.13.0\n    hooks:\n"
        "    -   id: mypy\n        files: ^(src/|testing/)\n")
    assert sc.detect(str(tmp_path)) == [{"kind": "pre-commit", "all_files": ["mypy"], "fixers": [], "hooks": ["mypy"]}]


def test_detect_fallback_tools_and_npm(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n\n[tool.mypy]\nfiles = ['src']\n")
    assert sc.detect(str(tmp_path)) == [{"kind": "ruff", "fixers": ["ruff"], "format": False},
                                        {"kind": "mypy", "configured_files": True}]
    js = tmp_path / "js"
    js.mkdir()
    (js / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint .", "typecheck": "tsc --noEmit"}}))
    assert [c["script"] for c in sc.detect(str(js))] == ["lint", "typecheck"]
    empty = tmp_path / "e"
    empty.mkdir()
    assert sc.detect(str(empty)) == []


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / ".pre-commit-config.yaml").write_text("repos: []\n")
    (origin / "a.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    ws = tmp_path / "spec" / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(ws))
    _git(ws, "checkout", "-qb", "squad/x")
    (ws / "a.py").write_text("x = 2\n")
    (ws / "b.py").write_text("y = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-qm", "change")
    return ws


def test_prepare_checks_out_the_base_and_lists_changed_files(repo):
    prep = sc.prepare(str(repo), "main")
    assert prep["ok"], prep
    assert prep["files"] == ["a.py", "b.py"]
    assert open(os.path.join(prep["base_dir"], "a.py")).read() == "x = 1\n"
    assert os.path.exists(prep["runner"]) and json.load(open(prep["plan"]))["files"] == ["a.py", "b.py"]
    sc.finish(str(repo))
    assert not os.path.isdir(prep["base_dir"])


class _R:
    def __init__(self, passed, out=""):
        self.passed, self.error_output = passed, out


def _baseline(repo):
    open(os.path.join(os.path.dirname(str(repo)), ".sq-static", "baseline.json"), "w").write("{}")


def test_run_feeds_new_errors_to_the_repair_loop_and_rechecks(repo):
    calls, repaired = [], []

    def run_cmd(cwd, cmd, timeout):
        calls.append((cwd, cmd.split()[2]))
        if " record " in cmd:
            _baseline(repo)
            return _R(True, "SQUAD_STATIC: baseline 0 error(s)")
        return _R(False, "SQUAD_STATIC: 1 new error(s) from the repo's own checks (pre-existing on the base: 0)\n"
                         "a.py:1: error: bad  [misc]")

    async def repair(cmd):
        repaired.append(cmd)
        return True, "", ["a.py"], 1, ""

    res = asyncio.run(sc.run(str(repo), base_branch="main", run_cmd=run_cmd, repair=repair))
    assert res["static"] == sc.CLEAN and res["iterations"] == 1 and res["files_changed"] == ["a.py"]
    assert calls[0][0].endswith(".sqbase") and calls[0][1] == "record" and calls[1][1] == "compare"
    assert repaired and " compare " in repaired[0]
    assert "after 1 repair round(s)" in sc.summary(res)


def test_run_red_after_budget_and_not_run_reported_honestly(repo):
    def run_cmd(cwd, cmd, timeout):
        if " record " in cmd:
            _baseline(repo)
            return _R(True)
        return _R(False, "SQUAD_STATIC: 2 new error(s) from the repo's own checks (pre-existing on the base: 0)\n"
                         "a.py:1: error: bad\na.py:2: error: worse")

    async def repair(cmd):
        return False, run_cmd("", cmd, 0).error_output, ["a.py"], 3, ""

    res = asyncio.run(sc.run(str(repo), base_branch="main", run_cmd=run_cmd, repair=repair))
    assert res["static"] == sc.RED and res["new_count"] == 2 and res["iterations"] == 3
    assert "FAILED — 2 new error(s)" in sc.summary(res)

    def no_tools(cwd, cmd, timeout):
        return _R(False, "SQUAD_STATIC_NOT_RUN: could not install pre-commit: no network")
    res = asyncio.run(sc.run(str(repo), base_branch="main", run_cmd=no_tools, repair=repair))
    assert res["static"] == sc.NOT_RUN and "not run" in sc.summary(res) and "green" not in sc.summary(res)


def test_run_without_a_base_is_not_run(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    res = asyncio.run(sc.run(str(tmp_path), base_branch="main", run_cmd=lambda *a: _R(True)))
    assert res["static"] == sc.NOT_RUN


def test_off_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_STATIC_CHECKS", "off")
    assert asyncio.run(sc.run(str(tmp_path)))["static"] == sc.OFF


def test_sandbox_verdict_red_static():
    from agent.ci.selftest import sandbox_verdict
    assert sandbox_verdict(types.SimpleNamespace(tests="ci", static="red"), "green") == "red_static"
    assert sandbox_verdict(types.SimpleNamespace(tests="ci", static="clean"), "green") == "green_build"
    assert sandbox_verdict(types.SimpleNamespace(tests="red", static="red"), "green") == "red_tests"


def _ev(builds, monkeypatch, ci=None, local=True):
    from v2.orchestration import success_gate as sg
    monkeypatch.setenv("SQ_GIT_HOST", "local" if local else "github")
    prs = [{"url": "local://o/r/pull/1", "project_id": "p1"}]
    return sg.evaluate(prs=prs, builds=builds, ci=ci or {"local://o/r/pull/1": {"state": "none"}},
                       blockers=[], started_at=0.0, now=10.0)


def test_local_host_verdict_is_immediate(monkeypatch):
    from v2.orchestration import success_gate as sg
    v = _ev({"p1": {"verdict": "green_build", "static": "clean"}}, monkeypatch)
    assert v["status"] == sg.VERIFIED and v["prs"][0]["static"] == "clean"
    assert sg.evidence_kind(v["prs"][0]) == "static"
    v = _ev({"p1": {"verdict": "green_build", "static": "not_run"}}, monkeypatch)
    assert v["status"] == sg.NO_CI          # no 10-min grace, no awaiting_ci on a host without CI
    v = _ev({}, monkeypatch)
    assert v["status"] == sg.AWAITING_CI    # only Squad's own sandbox build is awaited
    v = _ev({"p1": {"verdict": "red_static", "static": "red"}}, monkeypatch)
    assert v["status"] == sg.CI_RED and v["failing"][0]["checks"] == ["static checks"]
    v = _ev({"p1": {"verdict": "green", "static": "not_run"}}, monkeypatch)
    assert v["status"] == sg.NO_CI          # a check that could not run is never green


def test_github_host_still_waits_for_ci(monkeypatch):
    from v2.orchestration import success_gate as sg
    v = _ev({"p1": {"verdict": "green_build", "static": "clean"}}, monkeypatch,
            ci={"local://o/r/pull/1": {"state": "pending"}}, local=False)
    assert v["status"] == sg.AWAITING_CI


def test_repair_ran_only_for_real_repairs():
    from v2.orchestration.final_no_wait import repair_ran
    assert not repair_ran({"journey": {"self_repair": {"actions": [{"kind": "rewalk_not_run"}]}},
                           "sg_build:p1": {"verdict": "green_build", "iterations": 0}})
    assert repair_ran({"sg_build:p1": {"verdict": "green", "iterations": 2}})
    assert repair_ran({"journey": {"self_repair": {"actions": [{"kind": "code_repair", "ok": True}]}}})


def test_pr_body_and_wait_lines(monkeypatch):
    from pr_lifecycle.verdict_block import verdict_lines
    from v2.orchestration import pr_ready_gate as prg
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    lines = verdict_lines({"verdict": "green_build", "tests": "ci",
                           "static_summary": "Static checks (pre-commit): clean — no new errors vs the base branch."})
    assert "this git host runs no CI" in lines[2] and lines[-1].startswith("Static checks (pre-commit): clean")
    assert "GitHub" not in prg.what_line({"kind": prg.AWAITING_CI})
    assert "static checks" in prg.what_line({"kind": prg.CI_RED, "checks": ["static checks"]})
    monkeypatch.setenv("SQ_GIT_HOST", "github")
    assert prg.what_line({"kind": prg.AWAITING_CI}) == "its CI checks on GitHub are still running"


def test_merge_base_fetches_the_base_branch_of_a_single_branch_clone(tmp_path):
    # pytest #14853 run 3: the workspace held only its squad/... branch → «the base commit is unknown»
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "a.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", "squad/x")
    (origin / "a.py").write_text("x = 2\n")
    _git(origin, "commit", "-qam", "change")
    _git(origin, "checkout", "-q", "main")
    base = subprocess.run(["git", "rev-parse", "main"], cwd=origin, capture_output=True, text=True).stdout.strip()
    ws = tmp_path / "ws"
    _git(tmp_path, "clone", "-q", "--single-branch", "-b", "squad/x", str(origin), str(ws))
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "origin/main"], cwd=ws).returncode != 0
    assert sc.merge_base(str(ws), "main") == base


def test_static_not_run_says_it_built():
    from v2.orchestration import final_no_wait as fnw
    an = {"sg_build:p1": {"verdict": "green_build", "static": "not_run"}}
    kinds = fnw.with_static_kind(an, ["unverified"])
    assert kinds[0] == fnw.STATIC_NOT_RUN
    line = fnw.followup_line(True, kinds, ["local://o/r/pull/1"], "en", verdict=True)
    assert "could not confirm that it builds" not in line and "own checks" in line
    assert fnw.status_line(kinds, "en").startswith("Built, but")
    assert fnw.with_static_kind({"sg_build:p1": {"verdict": "green_build", "static": "clean"}},
                                ["unverified"]) == ["unverified"]
    assert fnw.with_static_kind({"sg_build:p1": {"verdict": "red", "static": "not_run"}},
                                ["unverified"]) == ["unverified"]
    for lang, dialect in (("ar", ""), ("ar", "msa")):
        assert fnw.followup_line(True, kinds, ["x"], lang, dialect, verdict=True)
        assert fnw.status_line(kinds, lang, dialect)


def test_build_self_heal_passes_the_provider_credentials():
    # pytest #14853 run 3: every self-heal round of the static-check repair died on «You didn't provide an API key»
    import inspect

    from agent.ci import ratchet
    src = inspect.getsource(ratchet._inline_fix)
    assert '_rat_kwargs.update(_glm_kwargs(model, provider, "execution"))' in src
    assert src.index("_glm_kwargs(model, provider") < src.index("litellm.completion")
