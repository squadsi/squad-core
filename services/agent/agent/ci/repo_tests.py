"""agent/ci/repo_tests.py — Squad never says «ready» without running the repo's OWN test suite (MCP python-sdk #156: red-
green was paused and only a 9 s «build» ran, so 7 broken existing tests and a test that hangs forever shipped as «ready
for review»; pytest #14853: the repo has CI, so the sandbox never ran its tests on a local git host).

At the finalize build (agent/ci/preflight.run_preflight), for every repo with a detectable test suite:

  detect(cwd)     The test command: pytest for a Python repo (its own configuration; an environment from uv.lock, or a
                  venv with the project editable + its test extras / dependency groups / requirements files; xdist when
                  the repo uses it), else the repo's test commands (agent/ci/selftest.test_commands: npm / dotnet / …).
  run(cwd, …)     1. the whole suite on the PR head, with a per-test time limit (a hang is a failure) —
                     agent/ci/repo_test_runner.py + sq_pytest_guard.py in the builder sandbox;
                  2. the BASELINE: every failing / hanging id is run again on the base commit (git worktree): one that
                     fails there too is pre-existing and does not count; a test that does not exist on the base is new;
                  3. each remaining failure is re-run once on the head — one that passes now is reported as flaky;
                  4. new failures go to the repair loop (agent/ci/gate_repair.py — the static repair's undo guard: a
                     round that «fixes» a test by deleting what the change added is reverted) and are re-checked; a
                     repair that changed files gets one more full run so it cannot break other tests unseen.
Verdicts: green (no new failures) | red (new failures / hangs remain — listed) | not_run (the suite could not be set
up or run — never green) | none (no test suite found) | off (SQ_REPO_TESTS=off).
Never raises.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.repo_tests")

GREEN, RED, NOT_RUN, NONE, OFF = "green", "red", "not_run", "none", "off"
FAILING = ("failed", "error", "hang")
_HERE = os.path.dirname(os.path.abspath(__file__))
_RUNNER = os.path.join(_HERE, "repo_test_runner.py")
_GUARD = os.path.join(_HERE, "sq_pytest_guard.py")
_TEST_NAMES = ("test", "tests", "testing", "dev", "develop", "development")
_REQ_FILES = ("requirements-dev.txt", "requirements-test.txt", "requirements-tests.txt", "requirements_dev.txt",
              "requirements_test.txt", "test-requirements.txt", "dev-requirements.txt", "requirements/test.txt",
              "requirements/tests.txt", "requirements/dev.txt", "requirements/testing.txt", "requirements.txt")
_OFF = ("0", "off", "false", "no")


def enabled() -> bool:
    return (os.getenv("SQ_REPO_TESTS", "on") or "on").strip().lower() not in _OFF


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except ValueError:
        _log.warning("repo_tests.bad_env", name=name)
        return default


def timeout_s() -> int:
    """SQ_REPO_TESTS_TIMEOUT_S: the whole head run incl. the environment setup (default 2400)."""
    return _int_env("SQ_REPO_TESTS_TIMEOUT_S", 2400, 300)


def per_test_s() -> int:
    """SQ_REPO_TESTS_PER_TEST_S: one test longer than this is a hang = a failure (default 120)."""
    return _int_env("SQ_REPO_TESTS_PER_TEST_S", 120, 10)


def _read(path: str, limit: int = 400_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError as e:
        _log.debug("repo_tests.read_failed", error=type(e).__name__)
        return ""


def _toml(path: str) -> dict:
    import tomllib  # noqa: PLC0415
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError) as e:
        _log.debug("repo_tests.toml_unreadable", error=type(e).__name__)
        return {}


def _group_reqs(groups: dict, names: list) -> list:
    """PURE. The requirement strings of PEP 735 dependency groups (include-group resolved, cycles cut)."""
    out: list = []
    seen: set = set()

    def walk(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        for e in groups.get(name) or []:
            if isinstance(e, str):
                out.append(e)
            elif isinstance(e, dict) and e.get("include-group"):
                walk(str(e["include-group"]))
    for n in names:
        walk(n)
    return list(dict.fromkeys(out))


def _has_requirements(path: str) -> bool:
    """A requirements file with at least one real requirement line (a comments-only file installs nothing)."""
    return any(ln.strip() and not ln.strip().startswith("#") for ln in _read(path).splitlines())


def python_floor(requires: str) -> str:
    """PURE. «3.12» when requires-python excludes the sandbox's 3.11 (e.g. «>=3.12»); '' = 3.11 is fine."""
    m = re.search(r">=\s*3\.(\d+)", requires or "")
    if m and int(m.group(1)) > 11:
        return f"3.{m.group(1)}"
    return ""


def detect(cwd: str) -> dict:
    """The plan for the repo's test suite ({} = no test suite found)."""
    files = set(os.listdir(cwd)) if os.path.isdir(cwd) else set()
    pp = _toml(os.path.join(cwd, "pyproject.toml")) if "pyproject.toml" in files else {}
    tox, setup_cfg = _read(os.path.join(cwd, "tox.ini")), _read(os.path.join(cwd, "setup.cfg"))
    pytest_cfg = bool(((pp.get("tool") or {}).get("pytest")) or "pytest.ini" in files or "conftest.py" in files
                      or re.search(r"^\[pytest\]", tox, re.M) or re.search(r"^\[tool:pytest\]", setup_cfg, re.M))
    test_dirs = [d for d in ("tests", "testing", "test") if os.path.isdir(os.path.join(cwd, d))]
    root_tests = [f for f in files if re.fullmatch(r"test_.+\.py|.+_test\.py", f)]
    py_project = bool(files & {"pyproject.toml", "setup.py", "setup.cfg"}) or any(
        os.path.exists(os.path.join(cwd, r)) for r in _REQ_FILES)
    if (pytest_cfg or test_dirs or root_tests) and (py_project or root_tests or pytest_cfg):
        if test_dirs and not pytest_cfg and not any(
                re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", os.path.join(dp, f))
                for d in test_dirs for dp, _dn, fs in os.walk(os.path.join(cwd, d)) for f in fs):
            return _other(cwd)
        proj = pp.get("project") or {}
        extras = [k for k in (proj.get("optional-dependencies") or {}) if k.lower() in _TEST_NAMES]
        dgroups = pp.get("dependency-groups") or {}
        groups = [k for k in dgroups if k.lower() in _TEST_NAMES]
        reqs = [r for r in _REQ_FILES if _has_requirements(os.path.join(cwd, r))]
        installable = bool(pp.get("build-system") or proj.get("name") or files & {"setup.py", "setup.cfg"})
        env = "uv" if "uv.lock" in files else ("venv" if (installable or reqs) else "system")
        blob = "\n".join([_read(os.path.join(cwd, "pyproject.toml")), tox, setup_cfg, _read(os.path.join(cwd, "noxfile.py")),
                          *[_read(os.path.join(cwd, r)) for r in reqs], _read(os.path.join(cwd, "scripts", "test"))]
                         + [_read(os.path.join(cwd, ".github", "workflows", w))
                            for w in (os.listdir(os.path.join(cwd, ".github", "workflows"))
                                      if os.path.isdir(os.path.join(cwd, ".github", "workflows")) else [])])
        addopts = str((((pp.get("tool") or {}).get("pytest") or {}).get("ini_options") or {}).get("addopts") or "")
        uses_xdist = bool(re.search(r"pytest-xdist|\bxdist\b|pytest\b[^\n]*\s-n\s*(auto|\d)", blob))
        in_deps = "pytest-xdist" in blob or "pytest-xdist" in _read(os.path.join(cwd, "uv.lock"), 4_000_000)
        xdist = uses_xdist and not re.search(r"(^|\s)-n\s", addopts)
        return {"kind": "pytest", "env": env, "installable": installable, "extras": extras, "groups": groups,
                "group_reqs": _group_reqs(dgroups, groups) if env == "venv" else [], "reqs": reqs if env == "venv" else [],
                "xdist": xdist, "workers": 4, "add": ["pytest-xdist"] if xdist and not in_deps else [],
                "python": python_floor(str(proj.get("requires-python") or "")),
                "per_test_timeout": per_test_s(), "timeout": timeout_s(),
                "label": "python -m pytest" + (" -n 4" if xdist else "")}
    return _other(cwd)


def _other(cwd: str) -> dict:
    from agent.ci import selftest  # noqa: PLC0415
    try:
        cmds = selftest.test_commands(cwd)
    except Exception as e:  # noqa: BLE001
        _log.debug("repo_tests.test_commands_failed", error=type(e).__name__)
        cmds = []
    if not cmds:
        return {}
    return {"kind": "command", "commands": cmds, "timeout": timeout_s(), "label": " && ".join(cmds)[:160]}


def state_dir_of(cwd: str) -> str:
    return os.path.join(os.path.dirname(cwd.rstrip(os.sep)), ".sq-tests")


def prepare(cwd: str, plan: dict) -> dict:
    """{state, plan, runner} — the runner, the guard plugin and the plan beside the workspace. Raises OSError."""
    state = state_dir_of(cwd)
    os.makedirs(state, exist_ok=True)
    runner = os.path.join(state, "repo_test_runner.py")
    shutil.copyfile(_RUNNER, runner)
    shutil.copyfile(_GUARD, os.path.join(state, "sq_pytest_guard.py"))
    path = os.path.join(state, "plan.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(plan, f)
    os.chmod(state, 0o777)
    for p in (runner, os.path.join(state, "sq_pytest_guard.py"), path):
        os.chmod(p, 0o666)
    return {"state": state, "plan": path, "runner": runner}


def command(prep: dict, label: str, select: Optional[list] = None, collect: bool = False) -> str:
    sel = " --collect 1" if collect else ""
    if select:
        p = os.path.join(prep["state"], f"want-{label}.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(select) + "\n")
        os.chmod(p, 0o666)
        sel += f" --select {p}"
    out = os.path.join(prep["state"], f"{label}.json")
    return f"python3 {prep['runner']} tests --plan {prep['plan']} --out {out} --label {label}{sel} 2>&1"


def _load(prep: dict, label: str) -> dict:
    try:
        with open(os.path.join(prep["state"], f"{label}.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError) as e:
        _log.debug("repo_tests.no_result", label=label, error=type(e).__name__)
        return {}


def failing_ids(res: dict) -> list:
    return sorted(i for i, o in (res.get("outcomes") or {}).items() if o in FAILING)


def new_failures(head: dict, base: dict, failing: list) -> tuple:
    """PURE. (new, pre_existing) — a failing head id that also fails / hangs on the base is pre-existing; one that
    passes there, or does not exist there, is new."""
    bo = base.get("outcomes") or {}
    pre = [i for i in failing if bo.get(i) in FAILING]
    return [i for i in failing if i not in pre], pre


def counts_text(counts: dict) -> str:
    order = ("passed", "failed", "error", "hang", "skipped", "xfailed", "xpassed")
    return ", ".join(f"{counts[k]} {k}" for k in order if counts.get(k)) or "no tests ran"


def summary(r: Any) -> str:
    """PURE. One honest line for the PR body / chat."""
    r = r if isinstance(r, dict) else {}
    st, label = str(r.get("tests") or ""), str(r.get("command") or "the repo's tests")
    pre = len(r.get("pre_existing") or [])
    flaky = len(r.get("flaky") or [])
    tail = (f"; pre-existing failures on the base: {pre}" if pre else "") + (f"; flaky (passed on a re-run): {flaky}"
                                                                         if flaky else "")
    rounds = r.get("rounds") or []
    rt = (" (repair " + ", ".join(f"round {x.get('round')} {x.get('before')}→{x.get('after')}"
                                  + (" reverted" if x.get("reverted") else "") for x in rounds) + ")") if rounds else ""
    if st == GREEN:
        return f"Repo tests ({label}): {counts_text(r.get('counts') or {})} — no new failures vs the base commit{tail}{rt}."
    if st == RED:
        new = list(r.get("new") or [])
        hangs = [i for i in new if (r.get("outcomes") or {}).get(i) == "hang"]
        names = ", ".join(new[:6]) + (f" and {len(new) - 6} more" if len(new) > 6 else "")
        hang_txt = f" ({len(hangs)} hang{'s' if len(hangs) != 1 else ''})" if hangs else ""
        return (f"Repo tests ({label}): FAILED — {len(new)} new failure(s){hang_txt} vs the base commit: {names}"
                f"{tail}{rt}.")
    if st == NOT_RUN:
        return f"Repo tests ({label}): not run — {str(r.get('why') or 'could not run')[:200]}."
    if st == NONE:
        return "Repo tests: none found in the repository."
    return ""


async def _side(run_cmd: Callable, cwd: str, prep: dict, label: str, timeout: int,
                select: Optional[list] = None, collect: bool = False) -> dict:
    import asyncio  # noqa: PLC0415
    cmd = command(prep, label, select, collect)
    try:
        os.remove(os.path.join(prep["state"], f"{label}.json"))
    except OSError as e:
        _log.debug("repo_tests.no_old_result", error=type(e).__name__)
    out = await asyncio.get_running_loop().run_in_executor(None, lambda: run_cmd(cwd, cmd, timeout + 120))
    res = _load(prep, label)
    if not res:
        tail = (getattr(out, "error_output", "") or "")[-240:]
        res = {"not_run": "the test runner left no result" + (f": {' '.join(tail.split())}" if tail else "")}
    return res


async def run(cwd: str, *, base_branch: str = "", run_cmd: Any = None, fixer: Any = None,
              plan: Optional[dict] = None) -> dict:
    """→ {tests, command, summary, counts, new, pre_existing, flaky, outcomes (failing only), details, why, rounds,
    files_changed}. fixer(new=, details=, recheck=) -> awaitable {ok, rounds, files_changed} (agent/ci/gate_repair).
    Never raises."""
    from agent.ci import static_checks as sc  # noqa: PLC0415 — merge_base / ensure_base / finish
    res: dict = {"tests": NONE, "command": "", "summary": "", "counts": {}, "new": [], "pre_existing": [],
                 "flaky": [], "outcomes": {}, "details": {}, "why": "", "rounds": [], "files_changed": []}
    if not enabled():
        res["tests"] = OFF
        return res
    base_dir = ""
    try:
        plan = detect(cwd) if plan is None else plan
        if not plan:
            res["summary"] = summary(res)
            return res
        res["command"] = str(plan.get("label") or "")
        if run_cmd is None:
            from agent.ci.ratchet import run_local_test as run_cmd  # noqa: PLC0415
        import asyncio  # noqa: PLC0415
        prep = await asyncio.to_thread(prepare, cwd, plan)
        t = int(plan.get("timeout") or timeout_s())

        async def full_head() -> dict:
            return await _side(run_cmd, cwd, prep, "head", t)

        head = await full_head()
        sha = await asyncio.to_thread(sc.merge_base, cwd, base_branch)
        base_dir = await asyncio.to_thread(sc.ensure_base, cwd, sha) if sha else ""
        if head.get("not_run") and head.get("stage") == "start" and base_dir:
            # the suite could not even START on the head: when it starts on the base, the change broke it (pytest
            # #14853 run 5: «import pytest» needs typing_extensions now) — a failure, not «could not run»
            b = await _side(run_cmd, base_dir, prep, "base", t, collect=True)
            if b.get("collected_ok"):
                why = str(head["not_run"])
                res.update(tests=RED, new=["<the test suite cannot start>"], why="",
                           outcomes={"<the test suite cannot start>": "error"},
                           details={"<the test suite cannot start>": why[-800:]})
                fixed = False
                if fixer is not None:
                    async def recheck_start() -> tuple:
                        h = await full_head()
                        ok = not (h.get("not_run") and h.get("stage") == "start")
                        return ok, ([] if ok else ["<the test suite cannot start>"]), {
                            "<the test suite cannot start>": str(h.get("not_run") or "")[-800:]}
                    fx = await fixer(new=["<the test suite cannot start>"], details=dict(res["details"]),
                                     recheck=recheck_start) or {}
                    res.update(rounds=list(fx.get("rounds") or []), files_changed=list(fx.get("files_changed") or []))
                    fixed = bool(fx.get("ok"))
                if not fixed:
                    return res
                res.update(new=[], outcomes={}, details={})
                head = await full_head()
        if head.get("not_run"):
            res.update(tests=NOT_RUN, why=str(head["not_run"]))
            return res
        if head.get("none") and not head.get("outcomes"):
            res.update(tests=NONE, why="no tests collected")
            return res

        async def classify(h: dict) -> tuple:
            failing = failing_ids(h)
            if not failing:
                return [], [], []
            if base_dir:
                b = await _side(run_cmd, base_dir, prep, "base", t, select=failing)
            else:
                b = {"not_run": "the base commit is unknown"}
            if b.get("not_run"):
                res["why"] = f"baseline not available ({str(b['not_run'])[:120]}) — every failure counts as new"
                b = {}
            new, pre = new_failures(h, b, failing)
            flaky: list = []
            if new:       # one re-run on the head: a test that passes now is flaky, not a failure of the change …
                again = await _side(run_cmd, cwd, prep, "recheck", t, select=new)
                still = set(failing_ids(again)) if not again.get("not_run") else set(new)
                flaky = [i for i in new if i not in still and (again.get("outcomes") or {}).get(i) == "passed"]
                # … unless its test file is one the change touched (MCP #156: the change's own shared fixture leaked
                # a stream, so its tests failed in the full run and passed alone)
                touched = set(await asyncio.to_thread(sc.changed_files, cwd, sha)) if sha else set()
                flaky = [i for i in flaky if i.split("::", 1)[0] not in touched]
                new = [i for i in new if i not in flaky]
            return new, pre, flaky

        new, pre, flaky = await classify(head)
        if new and fixer is not None:
            async def recheck() -> tuple:
                r = await _side(run_cmd, cwd, prep, "recheck", t, select=new)
                if r.get("not_run"):
                    return False, list(new), {}
                left = [i for i in new if (r.get("outcomes") or {}).get(i) in FAILING
                        or i not in (r.get("outcomes") or {})]
                return not left, left, r.get("details") or {}
            fx = await fixer(new=list(new), details={i: (head.get("details") or {}).get(i, "") for i in new},
                             recheck=recheck) or {}
            res.update(rounds=list(fx.get("rounds") or []), files_changed=list(fx.get("files_changed") or []))
            if fx.get("files_changed"):      # the repair edited code: one more full run, compared again
                head = await full_head()
                if head.get("not_run"):
                    res.update(tests=NOT_RUN, why="after the repair: " + str(head["not_run"]))
                    return res
                new, pre, flaky2 = await classify(head)
                flaky = sorted(set(flaky) | set(flaky2))
        out = head.get("outcomes") or {}
        res.update(counts=dict(head.get("counts") or {}), new=new, pre_existing=pre, flaky=flaky,
                   outcomes={i: out.get(i, "failed") for i in new + pre},
                   details={i: str((head.get("details") or {}).get(i) or "")[-800:] for i in new[:20]},
                   tests=RED if new else GREEN)
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("repo_tests.run_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        res.update(tests=NOT_RUN, why=f"internal error ({type(e).__name__})")
        return res
    finally:
        res["summary"] = summary(res)
        if base_dir:
            import asyncio  # noqa: PLC0415
            await asyncio.to_thread(sc.finish, cwd)
        _log.info("repo_tests.done", tests=res.get("tests"), new=len(res.get("new") or []),
                  pre=len(res.get("pre_existing") or []), why=str(res.get("why") or "")[:120])


__all__ = ["detect", "run", "summary", "new_failures", "failing_ids", "python_floor", "enabled",
           "GREEN", "RED", "NOT_RUN", "NONE", "OFF"]
