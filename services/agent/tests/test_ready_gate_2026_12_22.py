"""The strict «ready» gate (2026-12-22, MCP python-sdk #156 + pytest #14853 run 5):

1. a static check / hook that cannot execute is «not run», never «clean»; every pre-commit hook runs on its own;
2. never «ready» without the repo's own test suite — baseline on the base commit, only new failures count, a hang is
   a failure, new failures go through the repair loop;
3. the request's items are a checklist from the plan to the verdict (a revision that drops one gets it back; the diff
   is checked with evidence lines; missing items → repair or «ready except: …»);
4. a Python library must install + import in a clean environment with only its declared dependencies.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import types

import pytest

from agent.ci import repo_test_runner as rtr
from agent.ci import repo_tests as rt
from agent.ci import static_check_runner as scr
from agent.ci import static_checks as sc

UV_MISSING = ("Ruff Format..............................................................Failed\n"
              "- hook id: ruff-format\n- exit code: 1\n\nExecutable `uv` not found\n")
PYRIGHT_FAIL = ("Pyright..................................................................Failed\n"
                "- hook id: pyright\n- exit code: 1\n\n"
                "src/mcp/os/win32/utilities.py:195:20 - error: Argument of type \"TextIO | int | None\" ...\n"
                "/w/src/mcp/os/win32/utilities.py:195:20: error: Argument of type \"TextIO | int | None\" cannot be "
                "assigned  [reportArgumentType]\n")
PASS = "Ruff.....................................................................Passed\n"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


# ── 1. static checks: a hook that cannot run is never clean ─────────────────────────────────────────────────────
def test_hook_status_tells_a_crash_from_a_real_failure():
    assert scr.hook_status(UV_MISSING, 1) == ("crashed", "Executable `uv` not found")
    assert scr.hook_status(PYRIGHT_FAIL, 1)[0] == "failed"
    assert scr.hook_status(PASS, 0) == ("passed", "")
    assert scr.hook_status("check yaml...........................(no files to check)Skipped\n", 0)[0] == "skipped"
    assert scr.hook_status("No hook with id `manual-x` in stage `pre-commit`\n", 1)[0] == "skipped"
    assert scr.hook_status("An unexpected error has occurred: CalledProcessError", 3)[0] == "crashed"


def _fake_precommit(monkeypatch, outputs, calls):
    monkeypatch.setattr(scr, "ensure_tools", lambda pkgs, deadline: None)

    def run(cmd, cwd, timeout, env=None):
        hook = cmd[4]
        calls.append(hook)
        out = outputs.get(hook, PASS)
        return (1 if "Failed" in out else 0), out
    monkeypatch.setattr(scr, "_run", run)


def test_every_hook_runs_on_its_own_so_fail_fast_hides_nothing(tmp_path, monkeypatch):
    calls: list = []
    _fake_precommit(monkeypatch, {"ruff-format": UV_MISSING, "pyright": PYRIGHT_FAIL}, calls)
    (tmp_path / "a.py").write_text("x = 1\n")
    found = scr._precommit({"kind": "pre-commit", "hooks": ["ruff-format", "ruff", "pyright"]}, ["a.py"],
                           str(tmp_path), 10**12)
    assert calls == ["ruff-format", "ruff", "pyright"]          # pyright ran although ruff-format failed first
    assert scr.HOOKS["ruff-format"]["status"] == "crashed" and scr.HOOKS["pyright"]["status"] == "failed"
    assert any("utilities.py" in k for k, _ in found)


def _plan(tmp_path, hooks):
    p = tmp_path / "plan.json"
    p.write_text(json.dumps({"checks": [{"kind": "pre-commit", "hooks": hooks}], "files": ["a.py"], "timeout": 60}))
    return str(p)


def test_compare_a_hook_that_cannot_run_on_base_and_head_is_not_run(tmp_path, monkeypatch, capsys):
    calls: list = []
    _fake_precommit(monkeypatch, {"ruff-format": UV_MISSING}, calls)
    (tmp_path / "a.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)
    plan = _plan(tmp_path, ["ruff-format", "pyright"])
    assert scr.main(["r", "record", "--plan", plan, "--out", str(tmp_path / "baseline.json")]) == scr.CLEAN
    _fake_precommit(monkeypatch, {"ruff-format": UV_MISSING, "pyright": PYRIGHT_FAIL}, calls)
    rc = scr.main(["r", "compare", "--plan", plan, "--baseline", str(tmp_path / "baseline.json")])
    out = capsys.readouterr().out
    assert rc == scr.NEW and "utilities.py:195" in out            # pyright's new errors are reported
    assert "not_run=ruff-format" in out
    hooks = json.load(open(tmp_path / "hooks.json"))
    assert hooks["not_run"] == {"ruff-format": "Executable `uv` not found"} and hooks["ran"] == ["pyright"]
    # same without pyright errors: «clean among the hooks that ran» — and static_checks.run calls that NOT RUN
    _fake_precommit(monkeypatch, {"ruff-format": UV_MISSING}, calls)
    assert scr.main(["r", "compare", "--plan", plan, "--baseline", str(tmp_path / "baseline.json")]) == scr.CLEAN
    assert json.load(open(tmp_path / "hooks.json"))["not_run"]


def test_a_hook_that_crashes_only_on_the_head_is_a_new_failure():
    head = {"hooks": {"x": {"status": "crashed", "why": "Traceback (most recent call last)"}},
            "errors": {"hook:x|failed": 1}, "examples": {"hook:x|failed": ["x: failed"]}}
    base = {"hooks": {"x": {"status": "passed", "why": ""}}, "errors": {}}
    assert scr.hooks_not_run(head, base) == {}
    assert scr.new_errors(head, base) == ["x: failed"]


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / ".pre-commit-config.yaml").write_text("fail_fast: true\nrepos:\n- repo: local\n  hooks:\n"
                                                    "  - id: ruff-format\n  - id: pyright\n")
    (origin / "a.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    ws = tmp_path / "spec" / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(ws))
    _git(ws, "checkout", "-qb", "squad/x")
    (ws / "a.py").write_text("x = 2\n")
    _git(ws, "commit", "-qam", "change")
    return ws


class _R:
    def __init__(self, passed, out=""):
        self.passed, self.error_output = passed, out


def test_static_run_is_not_run_when_a_hook_could_not_execute(repo):
    assert sc.detect(str(repo))[0]["hooks"] == ["ruff-format", "pyright"]
    state = os.path.join(os.path.dirname(str(repo)), ".sq-static")

    def run_cmd(cwd, cmd, timeout):
        if " record " in cmd:
            open(os.path.join(state, "baseline.json"), "w").write("{}")
            return _R(True, "SQUAD_STATIC: baseline 0 error(s)")
        json.dump({"ran": ["pyright"], "not_run": {"ruff-format": "Executable `uv` not found"}, "skipped": []},
                  open(os.path.join(state, "hooks.json"), "w"))
        return _R(True, "SQUAD_STATIC: clean — no new errors (pre-existing on the base: 0)")

    res = asyncio.run(sc.run(str(repo), base_branch="main", run_cmd=run_cmd))
    assert res["static"] == sc.NOT_RUN
    s = sc.summary(res)
    assert "not run" in s and "ran: pyright" in s and "ruff-format (Executable" in s and "clean" not in s


# ── 2. the repo's own tests: baseline, new failures only, hangs, repair ─────────────────────────────────────────
def test_outcomes_of_reads_the_guard_log():
    evs = [{"ev": "start", "id": "t::a"}, {"ev": "report", "id": "t::a", "when": "call", "outcome": "passed"},
           {"ev": "end", "id": "t::a"},
           {"ev": "start", "id": "t::b"}, {"ev": "report", "id": "t::b", "when": "call", "outcome": "failed",
                                           "text": "assert 1 == 2"}, {"ev": "end", "id": "t::b"},
           {"ev": "start", "id": "t::c"}, {"ev": "report", "id": "t::c", "when": "setup", "outcome": "failed"},
           {"ev": "start", "id": "t::d"}, {"ev": "hang", "id": "t::d"},
           {"ev": "report", "id": "t::d", "when": "call", "outcome": "failed"},
           {"ev": "report", "id": "t::e", "when": "call", "outcome": "skipped", "xfail": True},
           {"ev": "start", "id": "t::f"}]
    out, text, running = rtr.outcomes_of(evs)
    assert out == {"t::a": "passed", "t::b": "failed", "t::c": "error", "t::d": "hang", "t::e": "xfailed"}
    assert text["t::b"] == "assert 1 == 2" and running == ["t::f"]


def test_new_failures_need_a_baseline_and_new_tests_count():
    head = {"outcomes": {"a": "failed", "b": "failed", "c": "hang", "d": "passed"}}
    base = {"outcomes": {"a": "failed", "b": "passed"}}             # c does not exist on the base
    assert rt.new_failures(head, base, rt.failing_ids(head)) == (["b", "c"], ["a"])


def test_detect_pytest_plans(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.12"\n'
                                             '[project.optional-dependencies]\ndev = ["hypothesis"]\n'
                                             '[dependency-groups]\ntesting = ["pytest", {include-group = "lint"}]\n'
                                             'lint = ["ruff"]\n[build-system]\nrequires = ["setuptools"]\n'
                                             '[tool.pytest.ini_options]\ntestpaths = ["testing"]\n')
    (tmp_path / "tox.ini").write_text("[testenv]\ndeps = pytest-xdist\ncommands = pytest -n auto\n")
    (tmp_path / "testing").mkdir()
    (tmp_path / "testing" / "test_x.py").write_text("def test_x():\n    pass\n")
    p = rt.detect(str(tmp_path))
    assert p["kind"] == "pytest" and p["env"] == "venv" and p["extras"] == ["dev"] and p["groups"] == ["testing"]
    assert p["group_reqs"] == ["pytest", "ruff"] and p["xdist"] and p["python"] == "3.12"
    (tmp_path / "uv.lock").write_text("pytest-xdist\n")
    p = rt.detect(str(tmp_path))
    assert p["env"] == "uv" and p["add"] == [] and p["group_reqs"] == []
    assert rt.detect(str(tmp_path / "testing")) == {} or rt.detect(str(tmp_path / "testing"))["kind"] in (
        "pytest", "command")


def test_a_tagless_checkout_of_a_vcs_versioned_project_gets_a_release_version(tmp_path):
    """Comparison run C1: pytest installed as 0.1.devN from a tagless clone; its own minversion refused to start."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools", "setuptools-scm"]\n')
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "x")
    assert rtr.scm_env(str(tmp_path)) == {"SETUPTOOLS_SCM_PRETEND_VERSION": "9999.0.0",
                                          "PDM_BUILD_SCM_VERSION": "9999.0.0"}
    _git(tmp_path, "tag", "v8.0.0")
    assert rtr.scm_env(str(tmp_path)) == {}                    # a real tag: the real version
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.0"\n')
    _git(tmp_path, "tag", "-d", "v8.0.0")
    assert rtr.scm_env(str(tmp_path)) == {}                    # a static version: nothing to pretend


def test_the_guard_plugin_turns_a_hang_into_a_failure_for_real(tmp_path, monkeypatch):
    """A real pytest run through the runner: a passing test, a failing one and one that never returns."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_m.py").write_text(
        "import time\n\ndef test_ok():\n    assert True\n\ndef test_bad():\n    assert 1 == 2\n\n"
        "def test_hangs():\n    while True:\n        time.sleep(0.05)\n")
    state = tmp_path / ".state"
    state.mkdir()
    plan = state / "plan.json"
    plan.write_text(json.dumps({"kind": "pytest", "env": "system", "per_test_timeout": 2, "timeout": 120}))
    monkeypatch.chdir(tmp_path)
    assert rtr.main(["r", "tests", "--plan", str(plan), "--out", str(state / "head.json"), "--label", "head"]) == 0
    res = json.load(open(state / "head.json"))
    assert res["outcomes"] == {"tests/test_m.py::test_ok": "passed", "tests/test_m.py::test_bad": "failed",
                               "tests/test_m.py::test_hangs": "hang"}
    assert "SQUAD_TEST_HANG" in res["details"]["tests/test_m.py::test_hangs"]
    # --select runs only the given ids (the baseline / re-check)
    sel = state / "want.txt"
    sel.write_text("tests/test_m.py::test_bad\n")
    rtr.main(["r", "tests", "--plan", str(plan), "--out", str(state / "base.json"), "--label", "base",
              "--select", str(sel)])
    assert json.load(open(state / "base.json"))["outcomes"] == {"tests/test_m.py::test_bad": "failed"}


def _fake_runner(results):
    """run_cmd that writes <label>.json into the state dir like the real runner would."""
    seen = []

    def run_cmd(cwd, cmd, timeout):
        parts = cmd.split()
        out = parts[parts.index("--out") + 1]
        label = parts[parts.index("--label") + 1]
        seen.append((cwd, label))
        r = results[label]
        r = r(cwd) if callable(r) else r
        json.dump(r, open(out, "w"))
        return _R(True, "SQUAD_TESTS: …")
    return run_cmd, seen


def test_run_counts_only_new_failures_and_reports_flaky(repo):
    plan = {"kind": "pytest", "env": "system", "label": "python -m pytest", "timeout": 600}
    head = {"outcomes": {"t::old": "failed", "t::new": "failed", "t::hang": "hang", "t::flaky": "failed",
                         "t::ok": "passed"}, "counts": {"passed": 1, "failed": 3, "hang": 1},
            "details": {"t::new": "assert x"}}
    base = {"outcomes": {"t::old": "failed", "t::new": "passed", "t::flaky": "passed"}}
    recheck = {"outcomes": {"t::new": "failed", "t::hang": "hang", "t::flaky": "passed"}}
    run_cmd, seen = _fake_runner({"head": head, "base": base, "recheck": recheck})
    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd, plan=plan))
    assert res["tests"] == rt.RED and res["new"] == ["t::hang", "t::new"] and res["pre_existing"] == ["t::old"]
    assert res["flaky"] == ["t::flaky"]
    assert seen[1][0].endswith(".sqbase")                  # the baseline ran on the base commit
    s = rt.summary(res)
    assert "FAILED — 2 new failure(s) (1 hang)" in s and "pre-existing failures on the base: 1" in s


def test_a_flaky_failure_in_a_test_file_the_change_touched_still_counts(repo):
    plan = {"kind": "pytest", "env": "system", "label": "pytest", "timeout": 600}
    head = {"outcomes": {"a.py::test_leaks": "failed", "t::other": "failed"}, "counts": {"failed": 2}}
    again = {"outcomes": {"a.py::test_leaks": "passed", "t::other": "passed"}}
    run_cmd, _seen = _fake_runner({"head": head, "base": {"outcomes": {}}, "recheck": again})
    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd, plan=plan))
    assert res["new"] == ["a.py::test_leaks"] and res["flaky"] == ["t::other"] and res["tests"] == rt.RED


def test_run_repairs_new_failures_then_runs_the_full_suite_again(repo):
    plan = {"kind": "pytest", "env": "system", "label": "pytest", "timeout": 600}
    state = {"fixed": False}

    def head(cwd):
        if state["fixed"]:
            return {"outcomes": {"t::new": "passed", "t::ok": "passed"}, "counts": {"passed": 2}}
        return {"outcomes": {"t::new": "failed", "t::ok": "passed"}, "counts": {"passed": 1, "failed": 1}}
    run_cmd, seen = _fake_runner({"head": head, "base": {"outcomes": {"t::new": "passed"}},
                                  "recheck": lambda cwd: {"outcomes": {"t::new": "passed" if state["fixed"]
                                                                       else "failed"}}})

    async def fixer(new, details, recheck):
        assert new == ["t::new"]
        state["fixed"] = True
        ok, left, _d = await recheck()
        return {"ok": ok, "rounds": [{"round": 1, "before": 1, "after": len(left)}], "files_changed": ["a.py"]}

    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd, fixer=fixer, plan=plan))
    assert res["tests"] == rt.GREEN and res["rounds"][0]["after"] == 0
    assert [lbl for _c, lbl in seen].count("head") == 2      # the full suite again after the repair


def test_tests_that_cannot_run_are_never_green(repo):
    run_cmd, _seen = _fake_runner({"head": {"not_run": "uv sync failed: no network"}})
    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd,
                             plan={"kind": "pytest", "env": "uv", "label": "pytest"}))
    assert res["tests"] == rt.NOT_RUN and "not run — uv sync failed" in rt.summary(res)


def test_a_suite_that_cannot_start_on_the_head_but_starts_on_the_base_is_a_failure(repo):
    """pytest #14853 run 5: «import pytest» needs typing_extensions after the change — pytest cannot even start."""
    start_fail = {"not_run": "pytest did not run any test (exit 1): ModuleNotFoundError: No module named "
                             "'typing_extensions'", "stage": "start"}
    run_cmd, seen = _fake_runner({"head": start_fail, "base": {"collected_ok": True}})
    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd,
                             plan={"kind": "pytest", "env": "venv", "label": "pytest"}))
    assert res["tests"] == rt.RED and res["new"] == ["<the test suite cannot start>"]
    assert "typing_extensions" in res["details"]["<the test suite cannot start>"]
    assert seen[1][0].endswith(".sqbase")
    # the base cannot start either: the environment, not the change → not run
    run_cmd, _seen = _fake_runner({"head": start_fail, "base": {"collected_ok": False}})
    res = asyncio.run(rt.run(str(repo), base_branch="main", run_cmd=run_cmd,
                             plan={"kind": "pytest", "env": "venv", "label": "pytest"}))
    assert res["tests"] == rt.NOT_RUN
