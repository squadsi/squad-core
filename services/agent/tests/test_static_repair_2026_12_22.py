"""pytest #14853 run 3 → run 4 (2026-12-22): the static-check repair — the repo's auto-fixers first, then up to
SQ_STATIC_REPAIR_ROUNDS model rounds with the error list, code windows, the change's diff, the baseline and the
tool's docs; reverted when a round does not help, stopped on no progress / the cost cap; never a blanket ignore."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from agent.ci import static_check_runner as scr
from agent.ci import static_checks as sc
from agent.ci import static_repair as sr


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


MYPY = ("src/_pytest/fixtures.py:1545: error: Argument 1 to \"update_wrapper\" has incompatible type "
        "\"FixtureFunctionDefinition[R]\"; expected \"Callable[..., Any]\"  [arg-type]")
CMP = ("src/_pytest/fixtures.py:2292: error: Non-overlapping identity check (left operand type: \"Callable[..., "
       "object]\", right operand type: \"FixtureFunctionDefinition[Any]\")  [comparison-overlap]")
RUFF = "src/_pytest/fixtures.py:1567:121: E501 Line too long (124 > 120)"


def test_parse_errors_mypy_and_ruff_with_codes():
    errs = sr.parse_errors([MYPY, CMP, RUFF, "SQUAD_STATIC: 3 new error(s)", "junk"])
    assert [(e["file"], e["line"], e["code"], e["tool"]) for e in errs] == [
        ("src/_pytest/fixtures.py", 1545, "arg-type", "mypy"),
        ("src/_pytest/fixtures.py", 2292, "comparison-overlap", "mypy"),
        ("src/_pytest/fixtures.py", 1567, "E501", "lint")]
    a = sr.parse_errors(["a.py:10:121: E501 Line too long (124 > 120)"])[0]
    b = sr.parse_errors(["a.py:30:121: E501 Line too long (131 > 120)"])[0]
    assert sr.key(a) == sr.key(b)                 # same error after a line shift / re-wrap = no progress


def test_hints_name_the_codes_to_fix():
    h = sr.hints_for(sr.parse_errors([MYPY, CMP, RUFF, "a.py:1:1: TC004 Move import out of type-checking block"]))
    assert "[arg-type]" in h and "[comparison-overlap]" in h and "E501" in h and "TC004" in h
    assert "[misc]" not in h


def test_pick_model_strongest_coding_model_and_override():
    chains = {"execution": [("openai/deepseek-v4-pro", "deepseek_direct")],
              "planning": [("openai/deepseek-v4-flash", "deepseek_direct")],
              "bug_fix": [("openai/deepseek-v4-flash", "deepseek_direct")]}
    price = {"openai/deepseek-v4-pro": (300, 100), "openai/deepseek-v4-flash": (40, 10)}
    m, p, why = sr.pick_model(chains, "", price=lambda m, p: price[m])
    assert (m, p) == ("openai/deepseek-v4-pro", "deepseek_direct") and "strongest" in why
    m, _p, why = sr.pick_model(chains, "deepseek-v4-flash", price=lambda m, p: price[m])
    assert m == "openai/deepseek-v4-flash" and "SQ_STATIC_REPAIR_MODEL" in why
    m, _p, _why = sr.pick_model(chains, "claude-x", price=lambda m, p: price[m])   # not configured → strongest
    assert m == "openai/deepseek-v4-pro"
    m, _p, _why = sr.pick_model(chains, "", price=lambda m, p: price[m], creds=lambda p: False)
    assert m == ""
    m, _p, _why = sr.pick_model(chains, "", price=lambda m, p: price[m],
                                tools_ok=lambda m, p: "flash" in m)      # a model without tools is never picked
    assert m == "openai/deepseek-v4-flash"


def test_rounds_env(monkeypatch):
    assert sr.rounds() == 3
    monkeypatch.setenv("SQ_STATIC_REPAIR_ROUNDS", "5")
    assert sr.rounds() == 5
    monkeypatch.setenv("SQ_STATIC_REPAIR_ROUNDS", "bad")
    assert sr.rounds() == 3


def test_judge_ignore_policy():
    pol = {"type": {"arg-type", "misc"}, "noqa": {"E501"}}
    assert sr.judge_ignore("x = f()  # type: ignore", pol)["allowed"] is False
    assert sr.judge_ignore("x = f()  # type: ignore[arg-type]  # wrapper is callable at runtime", pol)["allowed"]
    assert sr.judge_ignore("x = f()  # type: ignore[arg-type]", pol)["why"] == "no justification comment"
    assert sr.judge_ignore("x = f()  # type: ignore[arg-type]", pol, "    # update_wrapper accepts it at runtime")[
        "allowed"]
    assert "comparison-overlap" in sr.judge_ignore("a is b  # type: ignore[comparison-overlap]  # why not", pol)["why"]
    assert sr.judge_ignore("import x  # noqa", pol)["allowed"] is False
    assert sr.judge_ignore("s = 'long'  # noqa: E501  # URL cannot be split", pol)["allowed"]
    assert sr.judge_ignore("x = 1  # a normal comment", pol) is None
    assert sr.strip_ignore("x = f()  # type: ignore[misc]  # because") == "x = f()"


@pytest.fixture
def ws(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "a.py").write_text("x = 1\nok = 2  # type: ignore[misc]  # pre-existing, targeted\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    w = tmp_path / "spec" / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(w))
    _git(w, "checkout", "-qb", "squad/x")
    (w / "a.py").write_text("x = 1\nok = 2  # type: ignore[misc]  # pre-existing, targeted\nBAD1 = 3\nBAD2 = 4\n"
                            "BAD3 = 5\n")
    _git(w, "commit", "-qam", "change")
    return w


class _R:
    def __init__(self, passed, out=""):
        self.passed, self.error_output = passed, out


def _prep(w, fixers=None):
    prep = sc.prepare(str(w), "main", checks=[{"kind": "pre-commit", "all_files": [], "fixers": fixers or []}])
    assert prep["ok"], prep
    with open(os.path.join(prep["state_dir"], "baseline.json"), "w") as f:
        json.dump({"errors": {"a.py|old": 1}, "examples": {"a.py|old": ["a.py:2: error: old problem  [misc]"]}}, f)
    return prep


def _checker(w, prep, calls):
    """A compare run: every «BADn» line of a.py is a new mypy error; writes new.json like the runner."""
    def run_cmd(cwd, cmd, timeout):
        calls.append(cmd.split()[2])
        if " autofix " in cmd:
            src = (w / "a.py").read_text().replace("BAD3 = 5", "OK3 = 5")   # the fixer fixes the lint one
            (w / "a.py").write_text(src)
            return _R(True, "SQUAD_STATIC_AUTOFIX: ruff")
        lines = (w / "a.py").read_text().splitlines()
        new = [f"a.py:{i}: error: bad {ln.split('=')[0].strip()}  [misc]" if "BAD3" not in ln
               else f"a.py:{i}:1: E501 Line too long (130 > 120)"
               for i, ln in enumerate(lines, 1) if ln.startswith("BAD")]
        with open(os.path.join(prep["state_dir"], "new.json"), "w") as f:
            json.dump({"new": new}, f)
        if not new:
            return _R(True, "SQUAD_STATIC: clean — no new errors (pre-existing on the base: 1)")
        return _R(False, scr.render(new, 1))
    return run_cmd


def _first(run_cmd, prep):
    return run_cmd("", sc.compare_command(prep), 0).error_output


def test_two_rounds_to_clean_with_context_in_the_prompt(ws):
    prep = _prep(ws)
    calls, tasks = [], []
    run_cmd = _checker(ws, prep, calls)

    async def fix(cwd, task, project_id, **kw):
        tasks.append((task, kw))
        src = (ws / "a.py").read_text()
        (ws / "a.py").write_text(src.replace("BAD1 = 3", "OK1 = 3") if len(tasks) == 1
                                 else src.replace("BAD2 = 4", "OK2 = 4").replace("BAD3 = 5", "OK3 = 5"))
        return ["a.py"]

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix, original_task="expose the type"))
    assert res["ok"] and [(r["round"], r["before"], r["after"]) for r in res["rounds"]] == [(1, 3, 2), (2, 2, 0)]
    assert res["files_changed"] == ["a.py"] and res["iterations"] == 2
    t1, kw = tasks[0]
    assert "a.py:3:misc: error: bad BAD1" in t1 and "a.py:5:E501:" in t1          # the exact error list
    assert "    3| BAD1 = 3" in t1                                                   # the code window
    assert "+BAD1 = 3" in t1                                                         # the diff that introduced it
    assert "a.py:2: error: old problem" in t1 and "do NOT touch" in t1               # the baseline
    assert "E501: line too long" in t1                                               # the tool's docs
    assert kw["cost_stage"] == "static_repair" and kw["system"] == sr.SYSTEM
    assert "round 1: 3→2" in tasks[1][0]                                              # history of the last round
    out = {"static": sc.CLEAN, "tools": "pre-commit", "rounds": res["rounds"], "iterations": 2}
    assert sc.chat_line(out) == "Static checks: round 1 3→2, round 2 2→0 ✅"
    assert "(round 1 3→2, round 2 2→0) ✅" in sc.summary(out)


def test_no_progress_reverts_and_stops(ws):
    prep = _prep(ws)
    run_cmd = _checker(ws, prep, [])
    n = []

    async def fix(cwd, task, project_id, **kw):
        n.append(1)
        (ws / "a.py").write_text((ws / "a.py").read_text() + "# a comment\n")       # no real fix
        return ["a.py"]

    before = (ws / "a.py").read_text()
    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix, max_rounds=3))
    assert not res["ok"] and len(n) == 1 and res["stopped"].startswith("no progress")
    assert res["rounds"] == [{"round": 1, "before": 3, "after": 3, "reverted": True}]
    assert (ws / "a.py").read_text() == before and res["files_changed"] == []
    red = {"static": sc.RED, "tools": "pre-commit", "rounds": res["rounds"], "new_count": 3, "stopped": res["stopped"]}
    assert "FAILED — 3 new error(s)" in sc.summary(red) and "round 1 3→3 (reverted)" in sc.summary(red)
    assert sc.chat_line(red).endswith("❌ (3 new error(s) left)")


def test_a_worse_round_is_reverted_and_the_next_round_still_runs(ws):
    prep = _prep(ws)
    run_cmd = _checker(ws, prep, [])
    n = []

    async def fix(cwd, task, project_id, **kw):
        n.append(1)
        src = (ws / "a.py").read_text()
        (ws / "a.py").write_text(src + "BAD9 = 1\nBAD8 = 2\n" if len(n) == 1 else
                                 src.replace("BAD1 = 3", "OK1 = 3").replace("BAD2 = 4", "OK2 = 4")
                                 .replace("BAD3 = 5", "OK3 = 5"))
        return ["a.py"]

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix))
    assert res["ok"] and res["rounds"][0] == {"round": 1, "before": 3, "after": 5, "reverted": True}
    assert res["rounds"][1] == {"round": 2, "before": 3, "after": 0}
    assert "BAD9" not in (ws / "a.py").read_text()


def test_blanket_ignore_is_removed_targeted_justified_one_is_kept_and_reported(ws):
    prep = _prep(ws)
    run_cmd = _checker(ws, prep, [])

    async def fix(cwd, task, project_id, **kw):
        src = (ws / "a.py").read_text()
        src = src.replace("BAD1 = 3", "BAD1 = 3  # type: ignore")                       # blanket: removed
        src = src.replace("BAD2 = 4", "OK2 = 4  # type: ignore[misc]  # the wrapper is callable at runtime")
        src = src.replace("BAD3 = 5", "OK3 = 5  # type: ignore[arg-type]  # not used by the repo")
        (ws / "a.py").write_text(src)
        return ["a.py"]

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix, max_rounds=1))
    src = (ws / "a.py").read_text()
    assert "BAD1 = 3\n" in src and "# type: ignore\n" not in src                       # blanket ignore stripped
    assert "OK3 = 5\n" in src                                                           # unknown code stripped
    assert "OK2 = 4  # type: ignore[misc]  # the wrapper" in src
    assert res["rounds"][0]["after"] == 1 and res["rounds"][0]["ignores_removed"] == 2
    assert res["ignores"] == [{"file": "a.py", "line": 4, "code": "misc", "why": ""}]
    out = {"static": sc.RED, "tools": "t", "rounds": res["rounds"], "new_count": 1, "ignores": res["ignores"]}
    assert "Targeted ignores added: a.py:4 [misc]" in sc.summary(out)


def test_cost_cap_stops_before_a_model_round(ws):
    prep = _prep(ws)
    run_cmd = _checker(ws, prep, [])
    called = []

    async def fix(*a, **k):
        called.append(1)
        return []

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix, budget_ok=lambda: False))
    assert not called and not res["ok"] and "cost cap" in res["stopped"]


def test_autofix_first_for_lint_errors(ws):
    prep = _prep(ws, fixers=["ruff", "ruff-format"])
    calls = []
    run_cmd = _checker(ws, prep, calls)

    async def fix(cwd, task, project_id, **kw):
        assert "E501" not in task                       # the fixer already took the lint error
        (ws / "a.py").write_text((ws / "a.py").read_text().replace("BAD1 = 3", "OK1 = 3").replace("BAD2 = 4", "OK2 = 4"))
        return ["a.py"]

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix))
    assert "autofix" in calls and res["ok"]
    assert [(r["round"], r["before"], r["after"]) for r in res["rounds"]] == [("auto-fix", 3, 2), (1, 2, 0)]
    assert sc.rounds_text(res["rounds"]) == "auto-fix 3→2, round 1 2→0"


def test_static_checks_run_uses_the_fixer_and_reports_rounds(ws):
    calls = []

    def run_cmd(cwd, cmd, timeout):
        calls.append(cmd.split()[2])
        if " record " in cmd:
            with open(os.path.join(os.path.dirname(str(ws)), ".sq-static", "baseline.json"), "w") as f:
                f.write("{}")
            return _R(True)
        return _R(False, "SQUAD_STATIC: 1 new error(s) from the repo's own checks (pre-existing on the base: 0)\n"
                         "a.py:3: error: bad  [misc]")

    async def fixer(*, prep, command, output, run_cmd):
        assert " compare " in command and "a.py:3" in output and prep["ok"]
        return {"ok": True, "output": "", "rounds": [{"round": 1, "before": 1, "after": 0}],
                "files_changed": ["a.py"], "iterations": 1, "ignores": [], "stopped": ""}

    res = asyncio.run(sc.run(str(ws), base_branch="main", run_cmd=run_cmd, fixer=fixer,
                             checks=[{"kind": "pre-commit", "all_files": ["mypy"]}]))
    assert res["static"] == sc.CLEAN and res["rounds"][0]["after"] == 0 and res["files_changed"] == ["a.py"]
    assert sc.chat_line(res) == "Static checks: round 1 1→0 ✅"


def test_detect_lists_the_repos_own_fixers(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n- repo: x\n  hooks:\n  - id: ruff\n    args: [--fix]\n  - id: ruff-format\n  - id: mypy\n"
        "  - id: check-yaml\n")
    assert sc.detect(str(tmp_path)) == [{"kind": "pre-commit", "all_files": ["mypy"], "fixers": ["ruff", "ruff-format"],
                                         "hooks": ["ruff", "ruff-format", "mypy", "check-yaml"]}]
    d = tmp_path / "b"
    d.mkdir()
    (d / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n[tool.ruff.format]\nquote-style = 'double'\n")
    assert sc.detect(str(d))[0] == {"kind": "ruff", "fixers": ["ruff"], "format": True}


def test_runner_compare_writes_new_json_and_autofix_mode(tmp_path, monkeypatch, capsys):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"checks": [{"kind": "mypy"}], "files": []}))
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"not_run": "", "errors": {}, "examples": {}}))
    monkeypatch.setattr(scr, "collect", lambda p, c: {"not_run": "", "errors": {"a.py|x": 1},
                                                      "examples": {"a.py|x": ["a.py:1: error: x  [misc]"]}})
    assert scr.main(["r", "compare", "--plan", str(plan), "--baseline", str(base)]) == scr.NEW
    assert json.load(open(tmp_path / "new.json"))["new"] == ["a.py:1: error: x  [misc]"]
    capsys.readouterr()
    assert scr.main(["r", "autofix", "--plan", str(plan), "--files", "a.py"]) == scr.CLEAN
    assert "SQUAD_STATIC_AUTOFIX: none" in capsys.readouterr().out


def test_autofix_command_quotes_the_file_list():
    prep = {"runner": "/s/r.py", "plan": "/s/p.json"}
    assert sc.autofix_command(prep, ["a b.py", "c.py"]) == "python3 /s/r.py autofix --plan /s/p.json --files 'a b.py,c.py' 2>&1"


def test_chat_line_for_the_followup():
    from v2.orchestration.final_no_wait import static_chat_line
    an = {"sg_build:p1": {"verdict": "green_build", "static_chat": "Static checks: round 1 6→2, round 2 2→0 ✅"},
          "sg_build:p2": {"verdict": "green_build"}, "other": {"static_chat": "ignored"}}
    assert static_chat_line(an) == "Static checks: round 1 6→2, round 2 2→0 ✅"
    assert static_chat_line({}) == ""


def test_inline_fix_takes_the_repair_model_and_instructions():
    import inspect

    from agent.ci import ratchet
    sig = inspect.signature(ratchet._inline_fix)
    assert {"model_override", "system", "max_rounds", "cost_stage"} <= set(sig.parameters)
    src = inspect.getsource(ratchet._inline_fix)
    assert "model_override if model_override" in src and "_glm_kwargs(model, provider" in src


def test_preflight_static_checks_use_the_static_repair():
    import inspect

    from agent.ci import preflight
    src = inspect.getsource(preflight._static_checks)
    assert "sr.repair(" in src and "budget_ok=_within_cap" in src and "fixer=_fixer" in src



# ── run 4: a round that «fixes» the errors by undoing the requested change is reverted ─────────────────────────────
def test_undone_lines_flags_a_removed_guard_and_a_removed_typing_assertion():
    change_added = [("src/f.py", "    if not TYPE_CHECKING:"), ("src/f.py", "        def __call__(self, *a: Any) -> Any:"),
                    ("src/f.py", '            "https://docs.pytest.org/en/stable/deprecations.html#calling-fixtures-directly"'),
                    ("testing/t.py", 'check("ignored")  # type: ignore[operator]'),
                    ("src/f.py", "    from typing_extensions import TypeVar"), ("src/f.py", "import unused_thing")]
    removed = [("src/f.py", "    if not TYPE_CHECKING:"), ("src/f.py", "        def __call__(self, *a: Any) -> Any:"),
               ("src/f.py", '            "https://docs.pytest.org/en/stable/deprecations.html#calling-fixtures-directly"'),
               ("testing/t.py", 'check("ignored")  # type: ignore[operator]'),
               ("src/f.py", "    from typing_extensions import TypeVar"), ("src/f.py", "import unused_thing")]
    added = [("src/f.py", "    def __call__(self, *a: Any) -> Any:"),                       # re-indented: kept
             ("src/f.py", '            "https://docs.pytest.org/en/stable/deprecations.html"'),  # wrapped: kept
             ("src/f.py", '            "#calling-fixtures-directly"'),
             ("src/f.py", "    from typing_extensions import TypeVar"),                    # moved: kept
             ("testing/t.py", 'check("ignored")')]
    errors_at = {("src/f.py", "importunused_thing")}                                         # F401 fix deletes it
    out = sr.undone_lines(removed, added, change_added, errors_at)
    assert out == ["src/f.py: if not TYPE_CHECKING:",
                   'testing/t.py: check("ignored")  # type: ignore[operator] (a typing-test assertion was removed)']


def test_a_round_that_undoes_the_change_is_reverted_and_reported(ws):
    prep = _prep(ws)
    run_cmd = _checker(ws, prep, [])
    n = []

    async def fix(cwd, task, project_id, **kw):
        n.append(task)
        src = (ws / "a.py").read_text()
        if len(n) == 1:      # «fix» by deleting the change's own lines
            (ws / "a.py").write_text(src.replace("BAD1 = 3\nBAD2 = 4\nBAD3 = 5\n", ""))
        return ["a.py"]

    res = asyncio.run(sr.repair(cwd=str(ws), prep=prep, command=sc.compare_command(prep), output=_first(run_cmd, prep),
                                run_cmd=run_cmd, fix=fix, max_rounds=2))
    assert not res["ok"] and res["rounds"][0]["undid"] == 3 and res["rounds"][0]["reverted"]
    assert "BAD1 = 3" in (ws / "a.py").read_text()
    assert "REVERTED — your edit deleted lines the change was asked to add" in n[1]
    assert "NEVER undo what the change was asked to do" in n[0]
    out = {"static": sc.RED, "tools": "t", "rounds": res["rounds"], "new_count": 3}
    assert "round 1 3→3 (reverted: it undid the requested change)" in sc.summary(out)
