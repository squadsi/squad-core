"""agent/ci/repo_test_runner.py — the repo's OWN test suite and a clean-environment import check, run in the builder
sandbox (stdlib only; copied next to the workspace by agent/ci/repo_tests.py and agent/ci/pkg_import.py, never
imported by the agent).

    python3 repo_test_runner.py tests  --plan PLAN.json --out RESULT.json [--label head|base] [--select IDS.txt]
    python3 repo_test_runner.py import --plan PLAN.json --out RESULT.json [--label head|base]

tests   Sets up the repo's test environment (uv.lock → «uv sync --frozen --all-extras» into a private environment;
        else a venv with the project installed editable + its test extras / dependency groups / requirements files;
        a plain repo uses the image's Python), then runs pytest with the repo's own configuration plus Squad's guard
        plugin (sq_pytest_guard.py: a per-test time limit — a hang is a failure — and an event log). A process that
        still hangs is killed at the run's time budget; the running test is recorded as a hang and the rest of the
        suite continues without it (at most 3 restarts). --select runs only the given ids (the baseline of the
        failures on the base commit, the re-check of a repair). kind «command» (npm / dotnet / …) runs the commands
        and records pass / fail per command.
import  Builds and installs the package from the checkout into a FRESH environment with only its declared runtime
        dependencies (no extras, no test tools), imports every public top-level module of the distribution and runs a
        smoke script (pytest #14853 run 5: «import pytest» failed without typing_extensions — every check passed
        because the sandbox had it installed).

RESULT = {"not_run": why|"", ...}; stdout ends with one «SQUAD_TESTS: …» / «SQUAD_IMPORT: …» line. Exit 0 = ran
(whatever the outcome; the agent compares head vs base), 3 = could not run.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time

NOT_RUN, OK = 3, 0
HERE = os.path.dirname(os.path.abspath(__file__))
FAILING = ("failed", "error", "hang")


class NotRun(Exception):
    pass


TRACE: list = []


def log(msg: str) -> None:
    """A note about the runner itself, kept in the result file (stdout is the report the agent reads)."""
    TRACE.append(str(msg)[:300])


def say(text: str) -> None:
    sys.stdout.write(str(text) + "\n")
    sys.stdout.flush()


def _cache_root() -> str:
    for d in ("/home/runner/.caches", os.path.join(os.path.expanduser("~"), ".caches")):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return d
    return os.path.join(os.path.expanduser("~"), ".caches")


def _env(extra: dict | None = None) -> dict:
    e = dict(os.environ)
    cache = _cache_root()
    e.setdefault("UV_CACHE_DIR", os.path.join(cache, "uv"))
    e.setdefault("UV_PYTHON_INSTALL_DIR", os.path.join(cache, "uv", "python"))
    e.setdefault("PIP_CACHE_DIR", os.path.join(cache, "pip"))
    e.update({"UV_NO_PROGRESS": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONDONTWRITEBYTECODE": "1",
              "NO_COLOR": "1", "PY_COLORS": "0"})
    e.pop("VIRTUAL_ENV", None)
    e.update(extra or {})
    return e


def _run(cmd: list, cwd: str, timeout: float, env: dict | None = None) -> tuple:
    """(rc, output, timed_out). The whole process group is killed on timeout."""
    if timeout <= 5:
        raise NotRun(f"time budget used up before: {' '.join(cmd)[:120]}")
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=env or _env(), start_new_session=True)
    except OSError as ex:
        raise NotRun(f"{cmd[0]}: {type(ex).__name__}") from None
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out or "", False
    except subprocess.TimeoutExpired:
        log(f"timed out after {int(timeout)} s: {' '.join(cmd)[:120]}")
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError as ex:
            log(f"killpg failed ({type(ex).__name__}), killing the process")
            p.kill()
        out, _ = p.communicate()
        return -9, out or "", True


def _tail(out: str, n: int = 300) -> str:
    return " ".join((out or "").split())[-n:]


# ── environments ─────────────────────────────────────────────────────────────────────────────────────────────────
def _uv() -> str:
    return shutil.which("uv") or ""


def scm_env(cwd: str) -> dict:
    """A VCS-versioned project (setuptools-scm / hatch-vcs / versioningit) in a checkout WITHOUT tags installs as
    «0.1.devN» — pytest #14853 comparison run C1: pytest's own «minversion = 2.0» then refused to start
    («'minversion' requires pytest-2.0, actual pytest-0.1.dev18122»), so the suite never ran. Squad's clones carry no
    tags: pretend a release version for the install (the repo's code is unchanged)."""
    try:
        with open(os.path.join(cwd, "pyproject.toml"), encoding="utf-8", errors="replace") as f:
            pp = f.read(400_000)
    except OSError as ex:
        log(f"pyproject.toml unreadable: {type(ex).__name__}")
        pp = ""
    try:
        with open(os.path.join(cwd, "setup.cfg"), encoding="utf-8", errors="replace") as f:
            pp += f.read(200_000)
    except OSError as ex:
        log(f"setup.cfg unreadable: {type(ex).__name__}")
    if not any(k in pp for k in ("setuptools_scm", "setuptools-scm", "hatch-vcs", "hatch_vcs", "versioningit",
                                 "pdm-backend", "dunamai")):
        return {}
    rc = subprocess.run(["git", "describe", "--tags", "--abbrev=0"], cwd=cwd, capture_output=True, text=True,
                        check=False).returncode
    if rc == 0:
        return {}
    return {"SETUPTOOLS_SCM_PRETEND_VERSION": "9999.0.0", "PDM_BUILD_SCM_VERSION": "9999.0.0"}


def _python_of(env_dir: str) -> str:
    return os.path.join(env_dir, "bin", "python")


def setup_env(plan: dict, cwd: str, env_dir: str, deadline: float) -> str:
    """The Python that runs the repo's tests (installs what the plan names). Raises NotRun."""
    kind = plan.get("env") or "system"
    if kind == "system":
        return sys.executable
    uv = _uv()

    def budget(cap: float) -> float:
        return min(cap, deadline - time.time())
    if kind == "uv":
        if not uv:
            raise NotRun("the repo uses uv (uv.lock) but uv is not installed in the sandbox")
        groups = [a for g in plan.get("groups") or [] for a in ("--group", g)]
        rc, out, to = _run([uv, "sync", "--frozen", "--all-extras", *groups], cwd, budget(900),
                           _env({"UV_PROJECT_ENVIRONMENT": env_dir, **scm_env(cwd)}))
        if rc != 0:
            raise NotRun("uv sync failed: " + ("timed out" if to else _tail(out)))
        py = _python_of(env_dir)
        for pkg in plan.get("add") or []:
            _run([uv, "pip", "install", "--python", py, pkg], cwd, budget(300))
        return py
    # venv: the project editable + its test extras / groups / requirements files
    py = _python_of(env_dir)
    if not os.path.exists(py):
        pyver = ["--python", plan["python"]] if plan.get("python") else []
        # the image's own test runners (pytest & co.) stay visible: nothing to download for them
        mk = ([uv, "venv", "--seed", "--system-site-packages", env_dir, *pyver] if uv
              else [sys.executable, "-m", "venv", "--system-site-packages", env_dir])
        rc, out, _ = _run(mk, cwd, budget(300))
        if rc != 0 or not os.path.exists(py):
            shutil.rmtree(env_dir, ignore_errors=True)
            raise NotRun("could not create the test environment: " + _tail(out))
    args = []
    if plan.get("installable", True):
        args += ["-e", "." + (f"[{','.join(plan['extras'])}]" if plan.get("extras") else "")]
    for r in plan.get("reqs") or []:
        args += ["-r", r]
    args += list(plan.get("group_reqs") or []) + list(plan.get("add") or [])
    if _run([py, "-c", "import pytest"], cwd, budget(60))[0] != 0:
        args.append("pytest")
    if not args:
        return py
    inst = [uv, "pip", "install", "--python", py] if uv else [py, "-m", "pip", "install", "-q"]
    rc, out, to = _run([*inst, *args], cwd, budget(900), _env(scm_env(cwd)))
    if rc != 0:
        raise NotRun("installing the test dependencies failed: " + ("timed out" if to else _tail(out)))
    return py


# ── tests ────────────────────────────────────────────────────────────────────────────────────────────────────────
def outcomes_of(events: list) -> tuple:
    """PURE. ({id: outcome}, {id: failure text}, started-but-unfinished ids) from the guard plugin's event log.
    outcome: passed | failed (call) | error (setup / teardown / collection) | skipped | xfailed | xpassed | hang."""
    out: dict = {}
    text: dict = {}
    started: dict = {}
    hangs: set = set()
    for ev in events:
        i = str(ev.get("id") or "")
        if not i:
            continue
        kind = ev.get("ev")
        if kind == "start":
            started[i] = True
        elif kind == "end":
            started.pop(i, None)
        elif kind == "hang":
            hangs.add(i)
        elif kind == "report":
            when, res = ev.get("when"), ev.get("outcome")
            prev = out.get(i)
            if res == "failed":
                if prev != "failed":
                    out[i] = "failed" if when == "call" else "error"
                if ev.get("text"):
                    text[i] = str(ev["text"])[-1500:]
            elif when == "call" and prev not in ("failed", "error"):
                if res == "skipped":
                    out[i] = "xfailed" if ev.get("xfail") else "skipped"
                elif res == "passed":
                    out[i] = "xpassed" if ev.get("xfail") else "passed"
            elif when == "setup" and res == "skipped" and prev is None:
                out[i] = "xfailed" if ev.get("xfail") else "skipped"
    for i in hangs:
        out[i] = "hang"
        text.setdefault(i, "SQUAD_TEST_HANG: still running at Squad's per-test time limit")
    return out, text, [i for i in started if i not in out]


def _read_events(path: str) -> list:
    evs = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                try:
                    evs.append(json.loads(ln))
                except ValueError:
                    log("a torn event line")
                    continue
    except OSError as ex:
        log(f"no event log: {type(ex).__name__}")
    return evs


def _write_ids(path: str, ids) -> str:
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(set(ids))) + "\n")
    return path


def run_pytest(plan: dict, cwd: str, py: str, state: str, label: str, select: list, deadline: float) -> dict:
    log = os.path.join(state, f"events-{label}.jsonl")
    if os.path.exists(log):
        os.remove(log)
    base_args = [py, "-m", "pytest", "-p", "sq_pytest_guard", "-p", "no:cacheprovider", "-q", "-rN", "--color=no",
                 *list(plan.get("args") or [])]
    if plan.get("xdist") and len(select or []) != 1:
        base_args += ["-n", str(plan.get("workers") or 4)]
    pp = HERE + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
    extra_env = {"SQ_TEST_TIMEOUT_S": str(int(plan.get("per_test_timeout") or 120)), "SQ_TEST_LOG": log,
                 "PYTHONPATH": pp}
    if select:
        extra_env["SQ_TEST_SELECT"] = _write_ids(os.path.join(state, f"select-{label}.txt"), select)
    files = sorted({s.split("::", 1)[0] for s in select or [] if "::" in s})
    files = [f for f in files if os.path.exists(os.path.join(cwd, f))]
    if select and not files and all("::" in s for s in select):
        return {"not_run": "", "rc": 0, "outcomes": {}, "details": {}, "counts": {}, "restarts": 0, "tail": "",
                "absent": True}            # none of these tests exists here (e.g. new tests on the base commit)
    skip: set = set()
    restarts, rc, out, killed = 0, 0, "", []
    while True:
        env = dict(extra_env)
        if skip:
            env["SQ_TEST_SKIP"] = _write_ids(os.path.join(state, f"skip-{label}.txt"), skip)
        args = list(base_args)
        if select and len(select) <= 150 and files:
            args += files                  # collect only the files that matter (the guard keeps only the ids)
        rc, out, timed_out = _run(args, cwd, deadline - time.time() - 20, _env(env))
        outs, _t, running = outcomes_of(_read_events(log))
        if not timed_out:
            break
        # the process hung past the run's budget: the running test(s) are hangs; go on without them
        killed += running or ["<test run killed at the time budget>"]
        restarts += 1
        if restarts > 3 or deadline - time.time() < 120 or not running:
            break
        skip |= set(outs) | set(running)
    outs, texts, _running = outcomes_of(_read_events(log))
    for i in killed:
        outs[i] = "hang"
        texts[i] = "SQUAD_TEST_HANG: the test run had to be killed while this test was running"
    counts: dict = {}
    for o in outs.values():
        counts[o] = counts.get(o, 0) + 1
    res = {"not_run": "", "rc": rc, "outcomes": outs,
           "details": {i: texts[i] for i in texts if outs.get(i) in FAILING},
           "counts": counts, "restarts": restarts, "tail": _tail(out, 1500)}
    if not outs:
        if rc == 5:
            res["none"] = True                     # no tests collected
        elif rc != 0:              # pytest itself could not start (an import error, a broken conftest, …)
            res["not_run"] = "pytest did not run any test (exit %s): %s" % (rc, _tail(out, 240))
            res["stage"] = "start"
    return res


def collect_only(plan: dict, cwd: str, py: str, deadline: float) -> dict:
    """Does the suite even start here? (pytest --collect-only) — the base side of a head that could not start."""
    pp = HERE + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
    rc, out, to = _run([py, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q", "--color=no",
                        *list(plan.get("args") or [])], cwd, min(900, deadline - time.time()), _env({"PYTHONPATH": pp}))
    return {"not_run": "", "collected_ok": rc in (0, 5) and not to, "rc": rc, "tail": _tail(out, 600)}


def run_commands(plan: dict, cwd: str, deadline: float) -> dict:
    outs, details = {}, {}
    for cmd in plan.get("commands") or []:
        rc, out, to = _run(["bash", "-lc", cmd], cwd, deadline - time.time())
        outs[cmd] = "hang" if to else ("passed" if rc == 0 else "failed")
        if outs[cmd] != "passed":
            details[cmd] = _tail(out, 1500)
    counts: dict = {}
    for o in outs.values():
        counts[o] = counts.get(o, 0) + 1
    return {"not_run": "", "outcomes": outs, "details": details, "counts": counts}


def counts_line(res: dict) -> str:
    c = res.get("counts") or {}
    order = ("passed", "failed", "error", "hang", "skipped", "xfailed", "xpassed")
    return ", ".join(f"{c[k]} {k}" for k in order if c.get(k)) or "no tests"


def tests_main(plan: dict, args: dict) -> int:
    cwd = os.getcwd()
    label = args.get("--label") or "head"
    state = os.path.dirname(os.path.abspath(args["--out"]))
    deadline = time.time() + float(plan.get("timeout") or 1800)
    select = []
    if args.get("--select"):
        try:
            with open(args["--select"], encoding="utf-8") as f:
                select = [ln.strip() for ln in f if ln.strip()]
        except OSError as ex:
            log(f"select file unreadable: {type(ex).__name__}")
            select = []
    try:
        if plan.get("kind") == "command":
            res = run_commands(plan, cwd, deadline)
        else:
            py = setup_env(plan, cwd, os.path.join(state, f"env-{label}"), deadline)
            if args.get("--collect"):
                res = collect_only(plan, cwd, py, deadline)
            else:
                res = run_pytest(plan, cwd, py, state, label, select, deadline)
    except NotRun as ex:
        log(f"not run: {ex}")
        res = {"not_run": str(ex)[:400], "stage": "setup"}
    res["trace"] = TRACE[-20:]
    with open(args["--out"], "w", encoding="utf-8") as f:
        json.dump(res, f)
    if res.get("not_run"):
        say("SQUAD_TESTS_NOT_RUN: " + res["not_run"])
        return NOT_RUN
    tail = f" (restarts after a hang: {res['restarts']})" if res.get("restarts") else ""
    say(f"SQUAD_TESTS: {counts_line(res)}{tail}")
    return OK


# ── clean-environment import ─────────────────────────────────────────────────────────────────────────────────────
_LIST_TOP = r'''
import importlib.metadata as m, json, sys
name = sys.argv[1]
try:
    d = m.distribution(name)
except Exception as e:
    print(json.dumps({"error": f"{type(e).__name__}: {e}"})); raise SystemExit(0)
tops = set()
for f in d.files or []:
    p = f.parts
    if not p or p[0].endswith((".dist-info", ".data")) or p[0] in ("..", "__pycache__"):
        continue
    if len(p) == 1 and p[0].endswith(".py"):
        tops.add(p[0][:-3])
    elif len(p) == 2 and p[-1] == "__init__.py":
        tops.add(p[0])
scripts = [e.name for e in d.entry_points if e.group == "console_scripts"]
print(json.dumps({"tops": sorted(tops), "scripts": scripts, "version": d.version}))
'''


def import_main(plan: dict, args: dict) -> int:
    """Install the checkout (non-editable, declared deps only) into a fresh env and import its public modules."""
    cwd = os.getcwd()
    label = args.get("--label") or "head"
    state = os.path.dirname(os.path.abspath(args["--out"]))
    deadline = time.time() + float(plan.get("timeout") or 900)
    env_dir = os.path.join(state, f"clean-{label}")
    shutil.rmtree(env_dir, ignore_errors=True)
    res: dict = {"not_run": "", "checks": {}}
    try:
        uv = _uv()
        py = _python_of(env_dir)
        pyver = ["--python", plan["python"]] if plan.get("python") else []
        mk = [uv, "venv", env_dir, *pyver] if uv else [sys.executable, "-m", "venv", env_dir]
        rc, out, _ = _run(mk, cwd, min(300, deadline - time.time()))
        if rc != 0 or not os.path.exists(py):
            raise NotRun("could not create a clean environment: " + _tail(out))
        inst = [uv, "pip", "install", "--python", py] if uv else [py, "-m", "pip", "install", "-q"]
        rc, out, to = _run([*inst, "."], cwd, min(900, deadline - time.time()), _env(scm_env(cwd)))
        if rc != 0:
            res["install"] = {"ok": False, "error": ("timed out" if to else _tail(out, 600))}
        else:
            res["install"] = {"ok": True}
            rc, out, _ = _run([py, "-c", _LIST_TOP, plan.get("dist") or ""], "/", min(120, deadline - time.time()))
            try:
                meta = json.loads((out or "").strip().splitlines()[-1])
            except (ValueError, IndexError):
                log("distribution metadata unreadable")
                meta = {"error": _tail(out)}
            res["meta"] = meta
            mods = [m for m in dict.fromkeys([*(plan.get("modules") or []), *(meta.get("tops") or [])])
                    if not str(m).startswith("_")]
            for mod in mods[:12]:
                rc, out, to = _run([py, "-c", f"import {mod}"], "/", min(120, deadline - time.time()))
                res["checks"][f"import {mod}"] = {"ok": rc == 0, "error": "" if rc == 0 else _tail(out, 600)}
            # smoke: the distribution's first console script answers --version (or --help)
            for script in list(meta.get("scripts") or [])[:1]:
                exe = os.path.join(env_dir, "bin", script)
                rc, out, to = _run([exe, "--version"], "/", min(60, deadline - time.time()))
                if rc != 0:
                    rc, out, to = _run([exe, "--help"], "/", min(60, deadline - time.time()))
                res["checks"][f"smoke: {script} --version"] = {"ok": rc == 0,
                                                               "error": "" if rc == 0 else _tail(out, 600)}
            smoke = str(plan.get("smoke") or "").strip()
            if smoke:
                rc, out, to = _run([py, "-c", smoke], "/", min(180, deadline - time.time()))
                res["checks"]["smoke script"] = {"ok": rc == 0, "error": "" if rc == 0 else _tail(out, 600)}
    except NotRun as ex:
        log(f"import check not run: {ex}")
        res["not_run"] = str(ex)[:300]
    finally:
        shutil.rmtree(env_dir, ignore_errors=True)
    with open(args["--out"], "w", encoding="utf-8") as f:
        json.dump(res, f)
    if res["not_run"]:
        say("SQUAD_IMPORT_NOT_RUN: " + res["not_run"])
        return NOT_RUN
    bad = [k for k, v in res["checks"].items() if not v.get("ok")]
    if not (res.get("install") or {}).get("ok"):
        bad = ["install", *bad]
    say("SQUAD_IMPORT: " + ("ok " + ", ".join(res["checks"]) if not bad else "FAILED " + ", ".join(bad)))
    return OK


def main(argv: list) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    args = dict(zip(argv[2::2], argv[3::2]))
    try:
        with open(args["--plan"], encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, KeyError, ValueError) as ex:
        log(f"no plan: {type(ex).__name__}")
        say(f"SQUAD_TESTS_NOT_RUN: no plan ({type(ex).__name__})")
        return NOT_RUN
    if mode == "import":
        return import_main(plan, args)
    return tests_main(plan, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
