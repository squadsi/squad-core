"""Tests that RUN inside the single-agent session (sa-fixes2, sa-run-tests; Alex 2026-12-14 «اي» on
NEW-MODE-SCORECARD.md §5.1).

Measured on the 6 real single-agent requests (12-13 → 12-14): no test in any PR was ever executed. The agent session
had no Django / .NET test runtime (E's 7 and F's 11 tests: «Django is not installed»), the Acme PRs got no test at
all (the prompt said «never write tests unless asked»), and redgreen_testgen paid $0.11–0.15 per request for a harness
that cannot run these stacks (D/E/F: harness_incapable).

Now, per repo of the request (detected from the repo's own files only):
  * python  — manage.py / pytest.ini / pyproject / requirements*: a venv (system site = pytest) + the repo's
              requirements; Django runner (manage.py test <modules>) unless the repo uses pytest(-django);
  * dotnet  — test projects (*.csproj referencing Microsoft.NET.Test.Sdk / xunit / nunit / MSTest): restore +
              dotnet test --filter on the touched test classes; no test project → explicitly not runnable;
  * node    — package.json with a vitest / jest / mocha test script: npm ci; Karma (needs a browser) → not runnable.
Provisioning runs in the builder (the same sandbox as the session, /run children, never the agent container) WHILE the
agent works; the agent gets one helper, `bash .sq-tests/run <repo dir> [test files…]`, and the rule «add/adjust a test
for every behaviour change and run it before you finish». After the session Squad runs the relevant tests itself (the
tests the diff touched, else the tests named after the changed modules): failures — or a behaviour change with no
test in a runnable stack — go into the SAME session's single repair round. Results go into every approved todo's
evidence; a stack that cannot run says so: «لم تُشغَّل الاختبارات: <reason>». A stack the red/green harness is known
not to run (python with third-party requirements it never installs, dotnet without a test project, Karma) skips
redgreen_testgen / reproduce-verify (skip_redgreen).
Never raises; every runner is injectable (the offline replay runs them locally).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
from typing import Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.single_agent")

DIR = ".sq-tests"
KEY = "sa_tests"
NOT_RUN = "لم تُشغَّل الاختبارات"
PROVISION_TIMEOUT_S = 900
RUN_TIMEOUT_S = 900
_OFF = ("0", "off", "false", "no")
_SKIP_DIRS = {"node_modules", ".git", "bin", "obj", "dist", "build", ".angular", "__pycache__", "venv", ".venv",
              "env", ".tox", "vendor", "wwwroot", DIR, ".sq-agent"}
_TEST_SDK = re.compile(r"Microsoft\.NET\.Test\.Sdk|\bxunit\b|\bnunit\b|MSTest\.Test(?:Framework|Adapter)", re.I)
Runner = Callable[[str, str, int], Awaitable[tuple]]       # (command, cwd, timeout) -> (returncode, output, timed_out)


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── detection (repo files only) ─────────────────────────────────────────────────────────────────────────────────
def _walk(path: str, depth: int = 3):
    base = path.rstrip(os.sep)
    for d, dirs, files in os.walk(base):
        rel = os.path.relpath(d, base)
        lvl = 0 if rel == "." else rel.count(os.sep) + 1
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS and not x.startswith(".")] if lvl < depth else []
        yield ("" if rel == "." else rel), files


def _read(p: str, limit: int = 200_000) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError as e:
        _log.debug("tests_run.read_failed", error=type(e).__name__)
        return ""


def detect(path: str) -> list:
    """The test stacks of one checkout: [{kind, root, runner, reqs|projects, runnable, reason, redgreen_ok}]."""
    out: list = []
    try:
        py_roots: dict = {}
        test_projects: list = []
        any_cs = False
        for rel, files in _walk(path):
            fs = set(files)
            if "manage.py" in fs or fs & {"pytest.ini", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini"} or \
                    any(f.startswith("requirements") and f.endswith(".txt") for f in fs):
                if "" not in py_roots and not any(r and (rel == r or rel.startswith(r + os.sep)) for r in py_roots):
                    py_roots.setdefault(rel, fs)
            for f in files:
                if f.endswith(".csproj"):
                    any_cs = True
                    if _TEST_SDK.search(_read(os.path.join(path, rel, f), 60_000)):
                        test_projects.append(os.path.join(rel, f) if rel else f)
            if "package.json" in fs and rel.count(os.sep) < 2:
                n = _node(path, rel)
                if n:
                    out.append(n)
        for rel, fs in py_roots.items():
            out.append(_python(path, rel, fs))
        if any_cs:
            big = bool(test_projects) and _cs_mb(path) >= _cs_large_mb()
            out.append({"kind": "dotnet", "root": "", "projects": test_projects[:6],
                        "runnable": bool(test_projects) and not big,
                        "reason": ("" if test_projects and not big else
                                   "مشروع ‎.NET كبير لا تكفيه ذاكرة بيئة الاختبار في Squad" if big else
                                   "لا يوجد مشروع اختبارات في المستودع"),
                        "redgreen_ok": bool(test_projects) and not big})
    except Exception as e:  # noqa: BLE001
        _log.warning("tests_run.detect_failed", error=type(e).__name__)
    return out


def _cs_large_mb() -> float:
    """The same line as the build tier (SQ_COMPUTE_CS_PROJECT_LARGE_MB): a C# code base this big compiles only on a
    LARGE CodeBuild host (acmev1: Roslyn OOM on MEDIUM) — never in the shared builder container."""
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return float(env_or_flag("SQ_COMPUTE_CS_PROJECT_LARGE_MB", "48") or 48)
    except Exception as e:  # noqa: BLE001
        _log.debug("tests_run.cs_flag_failed", error=type(e).__name__)
        return 48.0


def _cs_mb(path: str) -> float:
    total = 0
    for d, dirs, files in os.walk(path):
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS and not x.startswith(".")]
        for f in files:
            if f.endswith(".cs"):
                try:
                    total += os.path.getsize(os.path.join(d, f))
                except OSError as e:
                    _log.debug("tests_run.cs_size_failed", error=type(e).__name__)
    return total / 1_000_000


def _python(path: str, rel: str, fs: set) -> dict:
    root = os.path.join(path, rel)
    reqs = sorted(f for f in fs if f.startswith("requirements") and f.endswith(".txt"))
    reqs = [r for r in reqs if r == "requirements.txt"] or reqs[:2]
    cfg = " ".join(_read(os.path.join(root, f), 40_000) for f in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
                   if f in fs)
    req_txt = " ".join(_read(os.path.join(root, r), 80_000) for r in reqs).lower()
    pytest_cfg = "[pytest]" in cfg or "[tool.pytest" in cfg or "pytest-django" in req_txt or "conftest.py" in fs
    runner = "django" if ("manage.py" in fs and not pytest_cfg) else "pytest"
    third_party = bool(re.search(r"^\s*[A-Za-z][\w.-]*\s*(?:[=<>~!]=|$|\[|;)", req_txt, re.M))
    return {"kind": "python", "root": rel, "runner": runner, "reqs": reqs, "runnable": True, "reason": "",
            "redgreen_ok": not third_party}


def _node(path: str, rel: str) -> Optional[dict]:
    try:
        pkg = json.loads(_read(os.path.join(path, rel, "package.json")) or "{}")
    except ValueError as e:
        _log.debug("tests_run.package_json_unreadable", error=type(e).__name__)
        return None
    test = str((pkg.get("scripts") or {}).get("test") or "")
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    if not test or "no test specified" in test:
        return None
    if "karma" in test or "karma" in deps or "ng test" in test:
        return {"kind": "node", "root": rel, "runner": "karma", "runnable": False, "redgreen_ok": False,
                "reason": "اختبارات الواجهة تحتاج متصفحًا (Karma) غير متوفر في بيئة Squad"}
    runner = next((r for r in ("vitest", "jest", "mocha") if r in deps or r in test), "")
    if not runner:
        return None
    return {"kind": "node", "root": rel, "runner": runner, "runnable": True, "reason": "", "redgreen_ok": True}


def redgreen_ok(stacks: list) -> bool:
    """PURE. Can the red/green harness (no venv, no restore) run this repo's tests at all?"""
    return bool(stacks) and all(s.get("redgreen_ok") for s in stacks)


# ── commands ─────────────────────────────────────────────────────────────────────────────────────────────────
def env_dir(env_root: str, dir_name: str) -> str:
    return os.path.join(env_root, dir_name)


def setup_command(stack: dict, repo_path: str, env: str) -> str:
    """The provisioning shell command of one stack (runs in the builder, cwd = the repo)."""
    q = shlex.quote
    root = os.path.join(repo_path, stack.get("root") or "")
    if stack["kind"] == "python":
        reqs = " ".join(f"-r {q(os.path.join(root, r))}" for r in stack.get("reqs") or [])
        pip = f"{q(env)}/venv/bin/pip install -q --disable-pip-version-check {reqs}" if reqs else "true"
        return f"python3 -m venv --system-site-packages {q(env)}/venv && {pip}"
    if stack["kind"] == "dotnet":
        return " && ".join(f"dotnet restore {q(os.path.join(repo_path, p))} -v q" for p in stack.get("projects") or [])
    if stack["kind"] == "node":
        return (f"cd {q(root)} && (npm ci --no-audit --no-fund --ignore-scripts --loglevel=error || "
                f"npm install --no-audit --no-fund --ignore-scripts --loglevel=error)")
    return "true"


def _dotted(rel_file: str) -> str:
    return rel_file[:-3].replace(os.sep, ".").replace("/", ".") if rel_file.endswith(".py") else ""


def _under(stack: dict, files: list) -> list:
    rr = stack.get("root") or ""
    return [f[len(rr) + 1:] if rr and f.startswith(rr + "/") else f for f in files]


def test_command(stack: dict, repo_path: str, env: str, files: list) -> str:
    """The command that runs the given test files of one stack ('' = nothing to run)."""
    q = shlex.quote
    rel = _under(stack, files)
    root = os.path.join(repo_path, stack.get("root") or "")
    if stack["kind"] == "python":
        py = f"{q(env)}/venv/bin/python"
        rel = [f for f in rel if f.endswith(".py")]
        if not rel:
            return ""
        if stack.get("runner") == "django":
            return f"cd {q(root)} && {py} manage.py test {' '.join(q(_dotted(f)) for f in rel)} --noinput -v 2"
        return f"cd {q(root)} && {py} -m pytest -q -p no:cacheprovider {' '.join(q(f) for f in rel)}"
    if stack["kind"] == "dotnet":
        classes = sorted({os.path.splitext(os.path.basename(f))[0] for f in files if f.endswith(".cs")})
        flt = "|".join(f"FullyQualifiedName~{c}" for c in classes)
        projs = stack.get("projects") or []
        if not projs or not flt:
            return ""
        return " && ".join(f"dotnet test {q(os.path.join(repo_path, p))} -v q --filter {q(flt)}" for p in projs)
    if stack["kind"] == "node":
        rel = [f for f in rel if re.search(r"\.(spec|test)\.[cm]?[jt]sx?$", f)]
        if not rel:
            return ""
        tool = {"vitest": "npx vitest run", "jest": "npx jest --ci", "mocha": "npx mocha"}[stack.get("runner") or "jest"]
        return f"cd {q(root)} && {tool} {' '.join(q(f) for f in rel)}"
    return ""


def is_test_file(path: str) -> bool:
    try:
        from v2 import test_policy as _tp  # noqa: PLC0415
        return bool(_tp.is_test_path(path))
    except Exception as e:  # noqa: BLE001
        _log.debug("tests_run.test_policy_failed", error=type(e).__name__)
        return bool(re.search(r"(^|/)(test_[^/]+\.py|[^/]+_test\.py|[^/]*Tests?\.cs|[^/]+\.(spec|test)\.[jt]sx?)$", path))


def relevant(stack: dict, name_status: str, repo_path: str) -> tuple:
    """(test files to run, changed non-test code files) of one stack: the tests the diff touched, else existing tests
    named after the changed modules (test_<module>.py / <Class>Tests.cs / <name>.spec.ts)."""
    rows = [ln.split("\t") for ln in (name_status or "").splitlines() if "\t" in ln]
    rr = stack.get("root") or ""
    ext = {"python": (".py",), "dotnet": (".cs",), "node": (".ts", ".tsx", ".js", ".jsx", ".mjs")}.get(stack["kind"], ())
    mine = [(r[0][:1], r[-1]) for r in rows if r[-1].endswith(ext) and (not rr or r[-1].startswith(rr + "/"))]
    tests = [p for st, p in mine if st != "D" and is_test_file(p)]
    code = [p for st, p in mine if st != "D" and not is_test_file(p)]
    if tests or not code:
        return tests, code
    stems = {os.path.splitext(os.path.basename(p))[0].lower() for p in code}
    want = {f"{p}{x}" for x in stems for p in ("test_",)} | {f"{x}{s}" for x in stems
                                                           for s in ("_test", "tests", "test", ".spec", ".test")}
    found: list = []
    for rel, files in _walk(os.path.join(repo_path, rr), depth=6):
        for f in files:
            if is_test_file(f) and os.path.splitext(f)[0].lower() in want:
                found.append("/".join(x for x in (rr, rel, f) if x))
    return found[:12], code


# ── outcome parsing ───────────────────────────────────────────────────────────────────────────────────────────
_ENV_RX = re.compile(
    r"(ModuleNotFoundError: No module named '[^']+'|: No module named [\w.]+|ImproperlyConfigured[^\n]*|OperationalError[^\n]*|"
    r"could not connect to server[^\n]*|Connection refused[^\n]*|Login failed for user[^\n]*|"
    r"ODBC Driver[^\n]*not found[^\n]*|Can't open lib[^\n]*|A network-related or instance-specific error[^\n]*|"
    r"No space left on device|error NU1\d{3}[^\n]*|The SDK '[^']+' specified could not be found[^\n]*|"
    r"MSB4236[^\n]*|Cannot find module '[^']+'[^\n]*|ERR_PNPM[^\n]*|npm ERR! code [A-Z_]+|ChromeHeadless[^\n]*|"
    r"No browser[^\n]*|out of memory|OutOfMemory|[\w.-]+: command not found|\[builder sandbox unavailable[^\]]*\])",
    re.I)
_DJ_RX = re.compile(r"Ran (\d+) tests? in [\d.]+s\s+(OK|FAILED \(([^)]*)\))", re.S)
_PYTEST_RX = re.compile(r"(?:(\d+) failed)?[ ,]*(?:(\d+) passed)?[ ,]*(?:\d+ skipped)?[ ,]*(?:(\d+) errors?)? in [\d.]+s")
_DOTNET_RX = re.compile(r"(Passed|Failed)!\s*-\s*Failed:\s*(\d+),\s*Passed:\s*(\d+)", re.I)
_JS_RX = re.compile(r"Tests?:?\s+(?:(\d+) failed,?\s*)?(?:(\d+) passed)", re.I)


def parse(rc: int, output: str, timed_out: bool = False) -> dict:
    """PURE. {status: passed | failed | not_run, passed, failed, reason}."""
    out = str(output or "")
    if timed_out:
        return {"status": "not_run", "passed": 0, "failed": 0, "reason": "انتهت مهلة تشغيل الاختبارات في بيئة Squad"}
    p = f = 0
    parsed = False
    m = _DJ_RX.search(out)
    if m:
        parsed, n = True, int(m.group(1))
        if m.group(2) == "OK":
            p = n
        else:
            bad = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", m.group(3) or ""))
            f, p = bad, max(0, n - bad)
    for m in _DOTNET_RX.finditer(out):
        parsed = True
        f, p = f + int(m.group(2)), p + int(m.group(3))
    if not parsed:
        for m in _PYTEST_RX.finditer(out):
            if m.group(1) or m.group(2) or m.group(3):
                parsed = True
                f, p = f + int(m.group(1) or 0) + int(m.group(3) or 0), p + int(m.group(2) or 0)
    if not parsed:
        m = _JS_RX.search(out)
        if m:
            parsed, f, p = True, int(m.group(1) or 0), int(m.group(2) or 0)
    env = _ENV_RX.search(out)
    if env and (not parsed or (p == 0 and rc != 0)):
        return {"status": "not_run", "passed": 0, "failed": 0, "reason": friendly(env.group(0))}
    if parsed and p + f == 0:
        return {"status": "not_run", "passed": 0, "failed": 0, "reason": "لم يُعثر على اختبارات لتشغيلها"}
    if parsed:
        return {"status": "passed" if f == 0 and rc == 0 else "failed", "passed": p, "failed": f or (1 if rc else 0),
                "reason": ""}
    if rc == 0:
        return {"status": "passed", "passed": 0, "failed": 0, "reason": ""}
    return {"status": "failed", "passed": 0, "failed": 1, "reason": ""}


def evidence_line(res: Optional[dict]) -> str:
    """PURE. One evidence line per repo result («لم تُشغَّل الاختبارات: …» when it could not run)."""
    r = res or {}
    if not r:
        return ""
    files = ", ".join(r.get("files") or [])[:200]
    if r.get("status") in ("not_run", "missing"):
        return f"{NOT_RUN}: {r.get('reason') or 'سبب غير معروف'}"
    db = " — على قاعدة SQLite مؤقتة" if r.get("db") == "sqlite" else ""
    if r.get("status") == "passed":
        return f"الاختبارات نجحت: {r.get('passed', 0)}" + (f" ({files}{db})" if files else db)
    return f"الاختبارات فشلت: {r.get('failed', 0)} من {r.get('passed', 0) + r.get('failed', 0)}" + \
        (f" ({files})" if files else "")


# ── I/O ──────────────────────────────────────────────────────────────────────────────────────────────────────
def builder_runner() -> Runner:
    """Commands in the builder sandbox (/run: demoted uid, allowlisted env) — never in the agent container."""
    async def run(command: str, cwd: str, timeout: int) -> tuple:
        from integrations import builder_client  # noqa: PLC0415

        def go():
            try:
                r = builder_client.run_sync(command, cwd, timeout)
                return (124 if r.timed_out else r.returncode), (r.stdout or "") + "\n" + (r.stderr or ""), r.timed_out
            except builder_client.BuilderUnavailable as e:
                _log.warning("tests_run.builder_unavailable", reason=getattr(e, "reason", ""))
                return 127, f"[builder sandbox unavailable: {str(e)[:200]}]", False
        return await asyncio.to_thread(go)
    return run


_HELPER = r'''#!/bin/bash
# Squad: run the given test files of one repo of this session (waits until its test environment is ready)
R="$1"; shift
J="$(dirname "$0")/$R.json"
[ -f "$J" ] || { echo "no runnable test setup for $R"; exit 2; }
READY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["env"])' "$J")/ready"
for i in $(seq 1 180); do [ -f "$READY" ] && break; sleep 5; done
[ -f "$READY" ] || { echo "the test environment of $R is still being prepared"; exit 3; }
grep -q "^ok" "$READY" || { echo "the test environment of $R could not be prepared:"; tail -20 "$READY"; exit 3; }
CMD=$(python3 - "$J" "$@" <<'PY'
import json, shlex, sys
spec = json.load(open(sys.argv[1]))
root = spec.get("root") or ""
files = [f[len(root) + 1:] if root and f.startswith(root + "/") else f for f in sys.argv[2:]]
print(spec["template"].replace("__FILES__", " ".join(shlex.quote(f) for f in files))
      .replace("__DOTTED__", " ".join(shlex.quote(f[:-3].replace("/", ".")) for f in files if f.endswith(".py")))
      .replace("__FILTER__", shlex.quote("|".join("FullyQualifiedName~" + f.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                                                  for f in files))))
PY
)
echo "+ $CMD"
eval "$CMD"
'''


class Session:
    """The test side of ONE single-agent session over its repos."""

    def __init__(self, root: str, repos: list, run: Runner):
        self.root, self.repos, self.run = root, repos, run
        # the venvs / node_modules live NEXT TO the session root, never inside it: the agent's Glob / Grep over its
        # cwd must not wade through site-packages
        base = root.rstrip(os.sep)
        self.env_root = os.path.join(os.path.dirname(base), f"{DIR}-{os.path.basename(base)}")
        self.stacks = {r.dir_name: detect(r.path) for r in repos}
        self.ready: dict = {}
        self._prov: Optional[asyncio.Future] = None

    def prompt_block(self) -> str:
        """The agent's test rule + one line per repo: how to run its tests here, or why they cannot run."""
        lines = ["## Tests (required)",
                 "For EVERY behaviour change, add or adjust a test in the repository's own test setup (same "
                 "framework, same folder and style as its existing tests) and RUN the relevant tests before you "
                 "finish; fix the code (or the test, if the test is wrong) until they pass. Run them with:",
                 f"    bash {DIR}/run <repo dir> <test file path relative to the repo> [...]",
                 "(it waits until the test environment of that repo is ready; the first call can take a minute)."]
        for d, st in self.stacks.items():
            if not st:
                lines.append(f"- ./{d}: no test setup was found — do not build one; in the squad-todos evidence write "
                             f"«{NOT_RUN}: لا يوجد إعداد اختبارات في المستودع».")
            for s in st:
                what = s["kind"] + (f" ({s.get('runner')})" if s.get("runner") else "")
                where = f"./{d}" + (f"/{s['root']}" if s.get("root") else "")
                if s.get("runnable"):
                    lines.append(f"- {where}: {what} — runnable here.")
                else:
                    lines.append(f"- {where}: {what} — cannot run here ({s.get('reason')}); still add the test, and "
                                 f"in the squad-todos evidence write «{NOT_RUN}: {s.get('reason')}».")
        lines.append("In the squad-todos block, put the test result of each step in its evidence (e.g. "
                     "\"tests: 7 passed (path/test_x.py)\", or the not-run line above).")
        return "\n".join(lines)

    def write_helper(self) -> None:
        """<root>/.sq-tests/run + one <repo>.json per runnable repo (the command template of its first stack)."""
        d = os.path.join(self.root, DIR)
        os.makedirs(d, exist_ok=True)
        for r in self.repos:
            s = next((x for x in self.stacks.get(r.dir_name) or [] if x.get("runnable")), None)
            if not s:
                continue
            env = env_dir(self.env_root, r.dir_name)
            if s["kind"] == "python" and s.get("runner") == "django":
                root = os.path.join(r.path, s.get("root") or "")
                tpl = (f"cd {shlex.quote(root)} && {shlex.quote(env)}/venv/bin/python manage.py test __DOTTED__ "
                       "--noinput -v 2")
            elif s["kind"] == "dotnet":
                tpl = " && ".join(f"dotnet test {shlex.quote(os.path.join(r.path, p))} -v q --filter __FILTER__"
                                  for p in s.get("projects") or [])
            else:
                tpl = test_command(s, r.path, env, ["__X__.spec.ts" if s["kind"] == "node" else "__X__.py"])
                tpl = tpl.replace(shlex.quote("__X__.spec.ts"), "__FILES__").replace("__X__.spec.ts", "__FILES__")
                tpl = tpl.replace(shlex.quote("__X__.py"), "__FILES__").replace("__X__.py", "__FILES__")
            with open(os.path.join(d, f"{r.dir_name}.json"), "w") as fh:
                json.dump({"template": tpl, "kind": s["kind"], "root": s.get("root") or "", "env": env}, fh)
        with open(os.path.join(d, "run"), "w") as fh:
            fh.write(_HELPER)
        os.chmod(os.path.join(d, "run"), 0o755)

    def stop(self) -> None:
        if self._prov is not None and not self._prov.done():
            self._prov.cancel()

    def paths(self) -> list:
        """What to remove when the session is over (the helper dir + the environments)."""
        return [os.path.join(self.root, DIR), self.env_root]

    def start(self) -> None:
        """Provision every runnable stack in the background (while the agent works)."""
        try:
            self.write_helper()
        except OSError as e:
            _log.warning("tests_run.helper_failed", error=str(e)[:160])
        self._prov = asyncio.ensure_future(self._provision_all())

    async def _provision_all(self) -> None:
        async def one(r):
            env = env_dir(self.env_root, r.dir_name)
            os.makedirs(env, exist_ok=True)
            cmds = [setup_command(s, r.path, env) for s in self.stacks.get(r.dir_name) or [] if s.get("runnable")]
            if not cmds:
                return
            t0 = time.monotonic()
            try:
                rc, out, to = await self.run(" && ".join(f"({c})" for c in cmds), r.path, PROVISION_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001
                _log.warning("tests_run.provision_failed", repo=r.dir_name[:20], error=type(e).__name__)
                rc, out, to = 1, f"{type(e).__name__}: {str(e)[:200]}", False
            ok = rc == 0 and not to
            self.ready[r.dir_name] = {"ok": ok, "secs": round(time.monotonic() - t0, 1),
                                      "tail": str(out or "")[-1500:]}
            try:
                with open(os.path.join(env, "ready"), "w") as fh:
                    fh.write(("ok\n" if ok else "fail\n") + str(out or "")[-3000:])
            except OSError as e:
                _log.warning("tests_run.marker_failed", error=str(e)[:160])
            _log.info("tests_run.provisioned", repo=r.dir_name[:20], ok=ok, secs=self.ready[r.dir_name]["secs"])
        await asyncio.gather(*(one(r) for r in self.repos))

    async def results(self, diffs: dict) -> dict:
        """Run the relevant tests of every changed repo → {dir_name: result}. Never raises."""
        out: dict = {}
        try:
            if self._prov is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._prov), PROVISION_TIMEOUT_S)
                except asyncio.TimeoutError:
                    _log.warning("tests_run.provision_timeout")
            for r in self.repos:
                ns = (diffs.get(r.dir_name) or ("", ""))[0] or ""
                if ns.strip():
                    out[r.dir_name] = await self._repo(r, ns)
        except Exception as e:  # noqa: BLE001
            _log.warning("tests_run.results_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return out

    async def _repo(self, r, ns: str) -> dict:
        st = self.stacks.get(r.dir_name) or []
        if not st:
            return {"status": "not_run", "reason": "لا يوجد إعداد اختبارات في المستودع", "behaviour_change": True}
        res: dict = {}
        for s in st:
            tests, code = relevant(s, ns, r.path)
            if not code and not tests:
                continue
            base = {"stack": s["kind"], "files": tests[:8], "behaviour_change": bool(code)}
            if not s.get("runnable"):
                res = {**base, "status": "not_run", "passed": 0, "failed": 0, "reason": s.get("reason") or ""}
                continue
            prov = self.ready.get(r.dir_name) or {}
            if prov and not prov.get("ok"):
                res = {**base, "status": "not_run", "passed": 0, "failed": 0,
                       "reason": "تعذّر تجهيز بيئة الاختبار: " + _first_err(prov.get("tail") or "")}
                continue
            cmd = test_command(s, r.path, env_dir(self.env_root, r.dir_name), tests) if tests else ""
            if not cmd:
                res = {**base, "status": "missing", "passed": 0, "failed": 0,
                       "reason": "لم يُضف اختبار لهذا التغيير"}
                continue
            rc, outp, to = await self.run(cmd, r.path, RUN_TIMEOUT_S)
            res = {**base, **parse(rc, outp, to), "tail": str(outp or "")[-2500:]}
            shim = sqlite_retry(s, r.path, env_dir(self.env_root, r.dir_name), cmd, res)
            if shim:          # the project's DB driver / server is not in the sandbox: the same tests on a temp SQLite
                rc, outp, to = await self.run(shim, r.path, RUN_TIMEOUT_S)
                again = {**base, **parse(rc, outp, to), "tail": str(outp or "")[-2500:]}
                if again["status"] != "not_run":
                    res = {**again, "db": "sqlite"}
            if res["status"] == "failed":
                break
        return res or {"status": "not_run", "reason": "لا يوجد ملف اختبار مرتبط بهذا التغيير", "behaviour_change": False}


_FRIENDLY = (
    (re.compile(r"pyodbc|odbc|libodbc|mssql", re.I),
     "تحتاج الاختبارات مشغّل قاعدة بيانات SQL Server (ODBC) غير متوفر في بيئة Squad"),
    (re.compile(r"OperationalError|could not connect|Connection refused|Login failed|network-related", re.I),
     "تحتاج الاختبارات قاعدة بيانات أو خدمة حيّة غير متوفرة في بيئة Squad"),
    (re.compile(r"dotnet: command not found|The SDK '", re.I), "أداة ‎.NET المطلوبة غير متوفرة في بيئة الاختبار"),
    (re.compile(r"ChromeHeadless|No browser", re.I), "تحتاج الاختبارات متصفحًا غير متوفر في بيئة Squad"),
    (re.compile(r"out of memory|OutOfMemory", re.I), "نفدت ذاكرة بيئة الاختبار"),
    (re.compile(r"builder sandbox unavailable", re.I), "بيئة الاختبار في Squad غير متاحة مؤقتًا"),
)


def friendly(raw: str) -> str:
    """PURE. The not-run reason in plain words (the raw cause kept short in brackets for the developer)."""
    r = str(raw or "").strip()
    m = re.search(r"No module named '?([\w.]+)", r)
    for rx, text in _FRIENDLY:
        if rx.search(r):
            return text
    if m:
        return f"مكتبة ناقصة في بيئة الاختبار: {m.group(1)}"
    return "بيئة Squad لا تستطيع تشغيلها: " + r[:120]


_SETTINGS_RX = re.compile(r"DJANGO_SETTINGS_MODULE['\"]\s*,\s*['\"]([\w.]+)['\"]")


def sqlite_retry(stack: dict, repo_path: str, env: str, cmd: str, res: dict) -> str:
    """The Django test command once more on an in-memory SQLite database ('' = not that case): only when the run could
    not start because the project's database driver / server is missing here (Acme v2: mssql → pyodbc →
    libodbc.so missing). Writes <env>/sq_test_settings.py (the project's settings + DATABASES override)."""
    try:
        if stack.get("runner") != "django" or res.get("status") != "not_run" or "قاعدة" not in str(res.get("reason")):
            return ""
        root = os.path.join(repo_path, stack.get("root") or "")
        m = _SETTINGS_RX.search(_read(os.path.join(root, "manage.py"), 20_000))
        if not m:
            return ""
        os.makedirs(env, exist_ok=True)
        with open(os.path.join(env, "sq_test_settings.py"), "w") as fh:
            fh.write(f"from {m.group(1)} import *  # noqa: F401,F403 — Squad test run on a temporary SQLite DB\n"
                     "DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}\n")
        return f"export PYTHONPATH={shlex.quote(env)}:$PYTHONPATH DJANGO_SETTINGS_MODULE=sq_test_settings && {cmd}"
    except OSError as e:
        _log.debug("tests_run.sqlite_shim_failed", error=type(e).__name__)
        return ""


def _first_err(tail: str) -> str:
    m = _ENV_RX.search(tail or "")
    if m:
        return friendly(m.group(0))
    lines = [ln.strip() for ln in str(tail or "").splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:160]


def failures(results: dict) -> list:
    """PURE. Repair-round lines: failing tests, and a behaviour change in a runnable stack without any test."""
    out = []
    for d, r in (results or {}).items():
        if r.get("status") == "failed":
            out.append(f"{d}: the tests FAILED ({r.get('failed')} failing; files: {', '.join(r.get('files') or [])}). "
                       f"Fix the code (or the test if it is wrong) and run them again with "
                       f"`bash {DIR}/run {d} <test files>`. Output (end):\n{str(r.get('tail') or '')[-2000:]}")
        elif r.get("status") == "missing" and r.get("behaviour_change"):
            out.append(f"{d}: the behaviour changed but no test was added or adjusted for it. Add a test in the "
                       f"repository's own test setup and run it with `bash {DIR}/run {d} <test file>`.")
    return out


def summary(results: dict, stacks: Optional[dict] = None) -> dict:
    """{dir_name: {status, stack, passed, failed, reason, files, line, redgreen_ok}} — no output tails."""
    out = {}
    for d, r in (results or {}).items():
        out[d] = {**{k: r.get(k) for k in ("status", "stack", "passed", "failed", "reason", "files")},
                  "line": evidence_line(r)}
    for d, st in (stacks or {}).items():
        out.setdefault(d, {"status": "unchanged"})["redgreen_ok"] = redgreen_ok(st)
    return out


def skip_redgreen(spec_id: str, project_id: str, *, get_spec: Optional[Callable] = None) -> bool:
    """The red/green harness is known not to run this project's stack (recorded by the single-agent session) →
    do not pay redgreen_testgen / reproduce-verify for a run that can only end harness_incapable. Never raises."""
    try:
        if not spec_id or not project_id:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        sp = get_spec(spec_id) or {}
        if not on(str(sp.get("tenant_id") or "")):
            return False
        an = sp.get("analysis") if isinstance(sp.get("analysis"), dict) else {}
        rec = (an.get(KEY) or {}).get(project_id) if isinstance(an.get(KEY), dict) else None
        return isinstance(rec, dict) and rec.get("redgreen_ok") is False
    except Exception as e:  # noqa: BLE001
        _log.debug("tests_run.skip_redgreen_failed", error=type(e).__name__)
        return False


__all__ = ["DIR", "KEY", "NOT_RUN", "Session", "builder_runner", "detect", "evidence_line", "failures", "on",
           "parse", "redgreen_ok", "relevant", "setup_command", "skip_redgreen", "summary", "test_command"]
