"""agent/ci/selftest.py — Squadcode runs the repo's own TESTS when the repo has no CI
(2026-10-29, Acme Funnels forensics).

Preflight (agent/ci/preflight.py) is build-only by design: "tests are CI's job".
But funnelsfront/funnelsback have NO CI at all, so nobody ever ran a test — and
funnelsback#24 shipped a test project that does not even compile (CS0535 in
FakeAiProjectClient) while every card said "passed".

Rule: at the finalize build (the per-tenant build check, preflight ON), after the
build is green, a repo WITHOUT CI gets its tests run in the builder sandbox (3 GB
cap) at the final head:
  * .NET   -> `dotnet test <sln>` (compiles every test project; a test project
             that doesn't compile is a FAILURE), or each *Tests.csproj when no sln
  * Node   -> the package.json "test" script, non-watch (CI=true, --watch=false)
  * Python -> pytest -q when the repo has tests (plain repos: any test_*.py /
             *_test.py, pytest or stdlib unittest — agent/ci/plain_python.py)
Verdicts: green | red | none (the repo has no tests) | unavailable (the sandbox
can't run them: no headless browser, missing tool, unsupported engine) | ci (the
repo has CI; its tests are CI's job and the success gate waits for CI).

The verdict feeds the ONE success gate (v2/orchestration/success_gate.py,
c59156db): only green/none count as evidence; red is a failing check
("sandbox tests"); unavailable is "not verified". Never raises.

Flag self-test on (default) | off.
"""
from __future__ import annotations

import glob
import json
import os
import re

from observability.logging import get_logger

_log = get_logger("squadcode.selftest")

GREEN, RED, NONE, UNAVAILABLE, CI = "green", "red", "none", "unavailable", "ci"

_CI_FILES = (".gitlab-ci.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml",
             ".circleci/config.yml", "Jenkinsfile", ".travis.yml", "appveyor.yml")
_NPM_DEFAULT_TEST = re.compile(r"no test specified", re.I)
_UNAVAILABLE = re.compile(
    r"No binary for Chrom|CHROME_BIN|Cannot start Chrom|Failed to launch (the )?browser|"
    r"browserType\.launch|Executable doesn't exist|ENOSPC|EBADENGINE|Unsupported engine|"
    r"requires (a )?Node(\.js)? version|The Angular CLI requires|command not found|"
    r"(ng|npx|npm|dotnet|pytest|jest|vitest|karma): not found|No such file or directory: '?(npx|ng)|"
    r"\[builder\] command timed out|You must install or update \.NET|"
    r"A compatible \.NET SDK was not found", re.I)
_COMPILE = re.compile(r"error (CS|TS|NG)\d{3,5}|Build FAILED|Compilation failed|SyntaxError", re.I)


def enabled() -> bool:
    return True


def workflow_checks_prs(text: str) -> bool:
    """A GitHub Actions workflow that runs on a PR's head: a pull_request(_target)
    trigger, or a push trigger WITHOUT a branch/tag filter. A deploy workflow on
    'push: branches: [main]' / workflow_dispatch never checks a PR (2026-11-01:
    acmeAI's deploy.yml made selftest skip the tests as "CI's job" while no
    CI ever ran on its PRs)."""
    t = text or ""
    if re.search(r"\bpull_request(?:_target)?\b", t):
        return True
    lines = t.splitlines()
    for i, ln in enumerate(lines):
        m = re.match(r"^(['\"]?)on\1\s*:\s*(.*)$", ln)
        if not m:
            continue
        rest = m.group(2).strip()
        if rest:
            return bool(re.search(r"\bpush\b", rest))          # on: push / on: [push, ...]
        for j in range(i + 1, len(lines)):
            sub = lines[j]
            if sub.strip() and not sub.startswith((" ", "\t")):
                break
            pm = re.match(r"^(\s+)push\s*:?\s*(.*)$", sub)
            if not pm:
                continue
            if pm.group(2).strip() not in ("", "{}", "null", "~"):
                return False
            ind = len(pm.group(1))
            for k in range(j + 1, len(lines)):
                s2 = lines[k]
                if s2.strip() and (len(s2) - len(s2.lstrip())) <= ind:
                    break
                if re.match(r"^\s+(branches|tags)\s*:", s2):
                    return False
            return True
        return False
    return False


def has_ci(cwd: str, base: str = "") -> bool:
    """The repo carries CI that runs on its PRs (GitHub Actions that trigger on a
    PR / unfiltered push, or another CI system's config). With the PR's base branch
    known: only CI that runs on a PR into THAT base
    counts — Acme's 'pull_request: branches: [main, master, develop]' never runs
    on Squad's PRs into newversion/review, so Squad runs the tests itself."""
    from agent.ci import ci_presence  # noqa: PLC0415
    if base and ci_presence.enabled():
        return ci_presence.presence_of_dir(cwd, base)["state"] in (ci_presence.RUNS, ci_presence.OTHER)
    try:
        wf = glob.glob(os.path.join(cwd, ".github", "workflows", "*.y*ml"))
        for p in wf:
            try:
                if os.path.getsize(p) <= 0:
                    continue
                with open(p, encoding="utf-8", errors="replace") as f:
                    if workflow_checks_prs(f.read()):
                        return True
            except OSError as e:
                _log.debug("selftest.workflow_read_failed", error=type(e).__name__)
        return any(os.path.exists(os.path.join(cwd, f)) for f in _CI_FILES)
    except OSError as e:
        _log.debug("selftest.has_ci_failed", error=type(e).__name__)
        return False


def _find(cwd: str, pattern: str, depth: int = 4) -> list:
    out = []
    root_depth = cwd.rstrip(os.sep).count(os.sep)
    for dp, dns, fns in os.walk(cwd):
        dns[:] = [d for d in dns if d not in ("node_modules", "bin", "obj", ".git", "dist")]
        if dp.count(os.sep) - root_depth >= depth:
            dns[:] = []
        out += [os.path.join(dp, f) for f in fns if re.fullmatch(pattern, f)]
    return sorted(out)


def _is_test_csproj(path: str) -> bool:
    if re.search(r"tests?\.csproj$", path, re.I):
        return True
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "Microsoft.NET.Test.Sdk" in f.read()
    except OSError as e:
        _log.debug("selftest.csproj_read_failed", error=type(e).__name__)
        return False


def test_commands(cwd: str) -> list:
    """The commands that run the repo's tests ([] = the repo has no tests)."""
    rel = lambda p: os.path.relpath(p, cwd)  # noqa: E731
    slns = [p for p in glob.glob(os.path.join(cwd, "*.sln")) + glob.glob(os.path.join(cwd, "*.slnx"))]
    tests = [p for p in _find(cwd, r".+\.csproj") if _is_test_csproj(p)]
    if tests:
        if slns:
            return [f"dotnet test {rel(slns[0])} -v q --nologo"]
        return [f"dotnet test {rel(p)} -v q --nologo" for p in tests[:6]]
    pkg = os.path.join(cwd, "package.json")
    if os.path.exists(pkg):
        try:
            with open(pkg, encoding="utf-8") as f:
                scripts = (json.load(f) or {}).get("scripts") or {}
        except (OSError, ValueError) as e:
            _log.debug("selftest.package_json_unreadable", error=type(e).__name__)
            scripts = {}
        script = str(scripts.get("test") or "")
        if not script or _NPM_DEFAULT_TEST.search(script):
            return []
        pm = ("pnpm" if os.path.exists(os.path.join(cwd, "pnpm-lock.yaml")) else
              "yarn" if os.path.exists(os.path.join(cwd, "yarn.lock")) else "npm")
        if re.search(r"\b(ng|jest|vitest|karma|react-scripts)\b", script):
            return [f"CI=true {pm} test -- --watch=false"]
        return [f"CI=true {pm} test"]
    has_py_tests = (os.path.exists(os.path.join(cwd, "pytest.ini"))
                    or os.path.exists(os.path.join(cwd, "conftest.py"))
                    or os.path.isdir(os.path.join(cwd, "tests")))
    if has_py_tests and (os.path.exists(os.path.join(cwd, "pyproject.toml"))
                         or os.path.exists(os.path.join(cwd, "requirements.txt"))
                         or os.path.exists(os.path.join(cwd, "setup.py"))):
        return ["python -m pytest -q -x"]
    # Plain Python: root/any test_*.py / *_test.py, no tests/ dir or pytest config
    # needed (pytest, or stdlib unittest when pytest is absent).
    from agent.ci import plain_python  # noqa: PLC0415
    _plain = plain_python.detect(cwd).get("test_cmd") or ""
    return [_plain] if _plain else []


def classify(passed: bool, output: str) -> str:
    """PURE. One test command's outcome -> green | red | unavailable."""
    if passed:
        return GREEN
    out = output or ""
    if _COMPILE.search(out):
        return RED                        # a test project that doesn't compile = failure
    if _UNAVAILABLE.search(out):
        return UNAVAILABLE
    return RED


def aggregate(verdicts: list) -> str:
    """PURE. red > unavailable > green; [] -> none."""
    if not verdicts:
        return NONE
    if RED in verdicts:
        return RED
    if UNAVAILABLE in verdicts:
        return UNAVAILABLE
    return GREEN


async def run(cwd: str, *, runner=None, timeout: int = 900, base: str = "") -> dict:
    """{tests, command, error} for a checkout whose build is already green.
    `runner(cwd, cmd, timeout) -> LocalTestResult` (default: the builder)."""
    import asyncio  # noqa: PLC0415
    if has_ci(cwd, base):
        return {"tests": CI, "command": "", "error": ""}
    if runner is None:
        from agent.ci.ratchet import run_local_test as runner  # noqa: PLC0415
    verdicts, err, last = [], "", ""
    for cmd in test_commands(cwd):
        last = cmd
        res = await asyncio.get_running_loop().run_in_executor(
            None, lambda c=cmd: runner(cwd, c, timeout))
        v = classify(bool(getattr(res, "passed", False)), getattr(res, "error_output", "") or "")
        verdicts.append(v)
        if v != GREEN:
            err = (getattr(res, "error_output", "") or "")[-2000:]
            if v == RED:
                break
    return {"tests": aggregate(verdicts), "command": last, "error": err}


def sandbox_verdict(pf, outcome: str) -> str:
    """The success-gate build verdict of one finalize preflight (build + tests)."""
    if outcome != "green":
        return outcome
    tests = str(getattr(pf, "tests", "") or "")
    v = {RED: "red_tests", UNAVAILABLE: "tests_unavailable", CI: "green_build"}.get(tests, "green")
    if v != "red_tests" and str(getattr(pf, "static", "") or "") == "red":   # the repo's own linters/type checks
        return "red_static"
    return v


__all__ = ["has_ci", "test_commands", "classify", "aggregate", "run", "sandbox_verdict",
           "enabled", "GREEN", "RED", "NONE", "UNAVAILABLE", "CI"]
