"""agent/ci/static_check_runner.py — the repo's OWN static checks, run in the builder sandbox (stdlib only).

Copied by agent/ci/static_checks.py next to the workspace and run by the builder (never imported by the agent):

    python3 static_check_runner.py record  --plan PLAN.json --out STATE.json      (on the base checkout)
    python3 static_check_runner.py compare --plan PLAN.json --baseline STATE.json (on the PR head)
    python3 static_check_runner.py autofix --plan PLAN.json --files a.py,b.py     (the repo's own fixers, on the head)

PLAN = {"checks": [{"kind": "pre-commit", "all_files": ["mypy"]} | {"kind": "ruff"|"mypy"|"flake8"} |
        {"kind": "npm", "script": "lint"}], "files": [...changed paths...], "timeout": 900}

record  writes {not_run, errors: {key: count}, examples: {key: [line]}} (exit 0; 3 = could not run).
Every pre-commit hook runs on its own (fail_fast never hides later hooks); a hook that could not execute (missing
executable, crash before checking) on the head and base is «not run» — listed in hooks.json beside the baseline and in a
«SQUAD_STATIC_HOOKS: ran=… | not_run=…» line; static_checks.run never calls such a run clean.
compare runs the same checks, subtracts the baseline counts and prints ONLY the errors the change added, one
"path:line:col: message" line each (the build self-heal parses that shape): exit 1 = new errors, 0 = clean,
3 = could not run ("SQUAD_STATIC_NOT_RUN: why" — never reported as green). Output stays under ~1.9 kB (the builder
keeps the last 2 kB); the full list of new error lines is also written to new.json beside the baseline (the static-check
repair reads it — agent/ci/static_repair.py). autofix runs only the repo's OWN auto-fixers the plan lists (pre-commit
fixer hooks such as ruff --fix / ruff-format, or ruff check --fix with safe fixes only) on the given files. Tools are installed once into a venv in the builder cache ($HOME/.caches/sq-static);
pre-commit hook environments live in $HOME/.caches/pre-commit, so later runs are offline and fast.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

NOT_RUN, CLEAN, NEW = 3, 0, 1
def _cache_root() -> str:
    """The builder's persistent cache volume (/home/runner/.caches) when this user may write it, else $HOME/.caches
    (a /run child may get a private HOME)."""
    for d in ("/home/runner/.caches", os.path.join(os.path.expanduser("~"), ".caches")):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return d
    return os.path.join(os.path.expanduser("~"), ".caches")


_CACHE = _cache_root()
_VENV = os.path.join(_CACHE, "sq-static", "venv")
_ERR = re.compile(r"^(?P<path>[^\s:][^:\n]*?\.[A-Za-z0-9]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>\S.*)$")
_ARROW = re.compile(r"^\s*-->\s*(?P<path>[^\s:][^:\n]*):(?P<line>\d+):(?P<col>\d+)")
_RUFF_HEAD = re.compile(r"^(?:[A-Z]{1,4}\d{2,4}\b\S*\s|(?:error|warning)(?:\[[^\]]+\])?:)")
_HOOK = re.compile(r"^(?P<name>.+?)\.{3,}(?:\([^)]*\))?(?P<res>Passed|Failed|Skipped)\s*$")
_HOOK_ID = re.compile(r"^- hook id:\s*(\S+)")
_PY = (".py", ".pyi")


class NotRun(Exception):
    pass


TRACE: list = []


def log(msg: str) -> None:
    """A note kept in the run's state file (this script's stdout is the report the build self-heal reads)."""
    TRACE.append(str(msg)[:300])


def say(text: str) -> None:
    sys.stdout.write(str(text) + "\n")
    sys.stdout.flush()


def norm_msg(msg: str) -> str:
    """The identity of an error without its position: line/col numbers in the text and whitespace go."""
    m = re.sub(r"\s+", " ", str(msg or "")).strip()
    m = re.sub(r"\b(line|col|column) \d+\b", r"\1 N", m, flags=re.I)
    return m[:300]


def parse(output: str) -> list:
    """PURE. [(key, example_line)] for every error line (path:line[:col]: msg, or ruff's header + «--> path»).
    mypy «note:» lines are context, not errors."""
    out, pending = [], ""
    for raw in (output or "").splitlines():
        ln = raw.rstrip()
        a = _ARROW.match(ln)
        if a and pending:
            out.append((f"{a['path']}|{norm_msg(pending)}", f"{a['path']}:{a['line']}:{a['col']}: {pending}"))
            pending = ""
            continue
        m = _ERR.match(ln.strip())
        if m:
            msg = m["msg"]
            if re.match(r"^note\b", msg, re.I):
                continue
            col = f":{m['col']}" if m["col"] else ""
            out.append((f"{m['path']}|{norm_msg(msg)}", f"{m['path']}:{m['line']}{col}: {msg}"))
            continue
        if _RUFF_HEAD.match(ln):
            pending = ln.strip()
    return out


def _run(cmd: list, cwd: str, timeout: float, env: dict | None = None) -> tuple:
    if timeout <= 5:
        raise NotRun(f"time budget used up before: {' '.join(cmd)[:120]}")
    e = dict(os.environ)
    e.update(env or {})
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=e, check=False)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        raise NotRun(f"timed out: {' '.join(cmd)[:120]}") from None
    except OSError as ex:
        raise NotRun(f"{cmd[0]}: {type(ex).__name__}") from None


def _venv_bin(name: str) -> str:
    return os.path.join(_VENV, "bin", name)


_SYSTEM_OK = ("pre-commit",)    # pre-installed in the builder image (services/builder/requirements-test-tools.txt)


def _bin(name: str) -> str:
    """The tool from the cache venv, else the image's own copy (pre-commit ships in the builder image)."""
    import shutil  # noqa: PLC0415
    v = _venv_bin(name)
    if os.path.exists(v) or name not in _SYSTEM_OK:
        return v
    return shutil.which(name) or v


def ensure_tools(pkgs: list, deadline: float) -> None:
    """The venv in the builder cache holds these tools (installed once; offline afterwards)."""
    need = [p for p in pkgs if not os.path.exists(_bin(p))]
    if not need:
        return
    import shutil  # noqa: PLC0415
    if os.path.exists(_venv_bin("python")) and _run([_venv_bin("python"), "-m", "pip", "--version"], os.getcwd(),
                                                     deadline - time.time())[0] != 0:
        shutil.rmtree(_VENV, ignore_errors=True)          # a half-made venv (no pip) from an earlier failure
    if not os.path.exists(_venv_bin("python")):
        os.makedirs(os.path.dirname(_VENV), exist_ok=True)
        rc, out = _run([sys.executable, "-m", "venv", _VENV], os.getcwd(), deadline - time.time())
        if rc != 0:
            shutil.rmtree(_VENV, ignore_errors=True)
            raise NotRun("could not create the tool venv: " + " ".join(out.split())[-160:])
    rc, out = _run([_venv_bin("python"), "-m", "pip", "install", "-q", "--disable-pip-version-check", *need],
                   os.getcwd(), deadline - time.time())
    if rc != 0 or not all(os.path.exists(_venv_bin(p)) for p in need):
        raise NotRun(f"could not install {', '.join(need)}: " + out.strip()[-200:])


def hook_errors(out: str) -> list:
    """PURE. The errors of every FAILED hook in one «pre-commit run» output (a failing hook whose output has no
    file:line lines still counts once, keyed by its id)."""
    found, hook, failed, buf = [], "", False, []

    def flush():
        if hook and failed:
            errs = parse("\n".join(buf))
            text = " ".join(x.strip() for x in buf if x.strip() and not x.startswith("- "))[:200]
            found.extend(errs or [(f"hook:{hook}|failed", f"{hook}: failed — {text}")])

    for ln in (out or "").splitlines():
        h = _HOOK.match(ln.strip())
        if h:
            flush()
            hook, failed, buf = h["name"].strip(), h["res"] == "Failed", []
            continue
        hid = _HOOK_ID.match(ln.strip())
        if hid:
            hook = hid.group(1)
            continue
        buf.append(ln)
    flush()
    return found


# a hook that could not EXECUTE (missing executable, broken hook environment, crash before it checked anything) is
# «not run», never «clean» (MCP python-sdk #156: «Executable `uv` not found» failed identically on base and head, so 0
# new errors read as clean and pyright never ran)
_CRASH = re.compile(r"Executable `[^`]+` not found|An unexpected error has occurred|An error has occurred|"
                    r"InvalidConfigError|InvalidManifestError|Failed to spawn|: command not found|"
                    r"No such file or directory|Traceback \(most recent call last\)|ModuleNotFoundError|"
                    r"error: Failed to (?:download|fetch|build|resolve|install|prepare)|No solution found|"
                    r"Permission denied|error: (?:No `project` table|unrecognized|unexpected argument)", re.I)
_ENV_MISSING = re.compile(r"Executable `[^`]+` not found|: command not found|Failed to spawn", re.I)
_NO_HOOK = re.compile(r"No hook with id `[^`]+`", re.I)
HOOKS: dict = {}     # hook id -> {"status": passed|failed|skipped|crashed, "why": str} (this run)


def hook_ids_of(cwd: str) -> list:
    """The hook ids of the repo's .pre-commit-config.yaml (in order, unique)."""
    for name in (".pre-commit-config.yaml", ".pre-commit-config.yml"):
        try:
            with open(os.path.join(cwd, name), encoding="utf-8", errors="replace") as f:
                txt = f.read(400_000)
        except OSError as ex:
            log(f"{name} unreadable: {type(ex).__name__}")
            continue
        return list(dict.fromkeys(re.findall(r"^\s*-\s*id:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*$", txt, re.M)))
    return []


def hook_status(out: str, rc: int) -> tuple:
    """PURE. (status, why) of ONE «pre-commit run <hook>» output: passed | failed (it checked and found errors) |
    skipped (no files / not in this stage) | crashed (it could not execute: no file:line errors + a crash signature,
    or pre-commit itself failed)."""
    txt = out or ""
    if _NO_HOOK.search(txt):
        return "skipped", "not a hook of the pre-commit stage"
    res = [m.group("res") for m in (_HOOK.match(ln.strip()) for ln in txt.splitlines()) if m]
    if rc not in (0, 1) and not res:
        tail = (txt.strip().splitlines() or [f"exit {rc}"])[-1]
        return "crashed", tail[:160]
    if "Failed" in res:
        m = _CRASH.search(txt)
        if m and not parse(txt):
            line = next((ln.strip() for ln in txt.splitlines() if _CRASH.search(ln)), m.group(0))
            return "crashed", line[:160]
        return "failed", ""
    if res and all(r == "Skipped" for r in res):
        return "skipped", "no files to check"
    return "passed", ""


def _precommit(check: dict, files: list, cwd: str, deadline: float) -> list:
    """Every hook on its OWN (a fail_fast config never hides the hooks after a failing one); a hook that could not
    execute is recorded as crashed in HOOKS (compare: not run, never clean)."""
    ensure_tools(["pre-commit"], deadline)
    all_files = list(check.get("all_files") or [])
    uv_cache = os.path.join(_CACHE, "uv")
    env = {"PRE_COMMIT_HOME": os.path.join(_CACHE, "pre-commit"), "RUFF_OUTPUT_FORMAT": "concise",
           "PRE_COMMIT_COLOR": "never", "NO_COLOR": "1", "MYPY_FORCE_COLOR": "0",
           "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or uv_cache, "UV_NO_PROGRESS": "1",
           "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR") or os.path.join(uv_cache, "python")}
    hooks = [h for h in (check.get("hooks") or hook_ids_of(cwd)) if h not in all_files]

    def once(args: list) -> tuple:
        try:
            return _run([_bin("pre-commit"), "run", "--color", "never", *args], cwd, deadline - time.time(), env)
        except NotRun as ex:
            if "timed out" in str(ex) or "time budget" in str(ex):
                raise
            return 99, f"pre-commit could not run: {ex}"

    found = []

    def one(hook: str, args: list) -> None:
        rc, out = once([hook, *args])
        if rc == 1 and "files were modified by this hook" in out:     # auto-fix hooks (ruff --fix, formatters)
            rc, out = once([hook, *args])                             # what is left after the auto-fixes
        st, why = hook_status(out, rc)
        HOOKS[hook] = {"status": st, "why": why}
        if st == "failed":
            found.extend(hook_errors(out))
        elif st == "crashed":         # counted like a failure: crashing only on the head = the change broke it
            log(f"hook {hook} could not run: {why}")
            found.append((f"hook:{hook}|failed", f"{hook}: failed — could not run: {why}"))

    if files:
        if not hooks:
            rc, out = once(["--files", *files])
            if rc not in (0, 1):
                raise NotRun("pre-commit could not run: " + (out.strip().splitlines() or [f"exit {rc}"])[-1][:200])
            found += hook_errors(out)
        for hook in hooks:
            one(hook, ["--files", *files])
    for hook in all_files:
        one(hook, ["--all-files"])
    return found


def _tool(check: dict, files: list, cwd: str, deadline: float) -> list:
    kind = check["kind"]
    if kind == "npm":
        script = str(check.get("script") or "lint")
        if not os.path.isdir(os.path.join(cwd, "node_modules")):
            raise NotRun(f"node_modules missing — npm run {script} could not run")
        rc, out = _run(["npm", "run", "-s", script], cwd, deadline - time.time(), {"CI": "true", "FORCE_COLOR": "0"})
        return (parse(out) or [(f"npm:{script}|failed", f"npm run {script}: failed — {out.strip()[-160:]}")]) \
            if rc else []
    py = [f for f in files if f.endswith(_PY)]
    if not py:
        return []
    ensure_tools([kind], deadline)
    if kind == "ruff":
        cmd = [_venv_bin("ruff"), "check", "--output-format=concise", "--no-fix", *py]
    elif kind == "flake8":
        cmd = [_venv_bin("flake8"), *py]
    else:
        cmd = [_venv_bin("mypy"), "--no-color-output", "--no-error-summary",
               *([] if check.get("configured_files") else py)]
    rc, out = _run(cmd, cwd, deadline - time.time(), {"NO_COLOR": "1"})
    return parse(out) if rc else []


def collect(plan: dict, cwd: str) -> dict:
    HOOKS.clear()
    deadline = time.time() + float(plan.get("timeout") or 900)
    files = [f for f in plan.get("files") or [] if os.path.exists(os.path.join(cwd, f))]
    counts: dict = {}
    examples: dict = {}
    for check in plan.get("checks") or []:
        fn = _precommit if check.get("kind") == "pre-commit" else _tool
        for key, line in fn(check, files, cwd, deadline):
            counts[key] = counts.get(key, 0) + 1
            examples.setdefault(key, []).append(line)
    return {"not_run": "", "errors": counts, "examples": examples, "hooks": dict(HOOKS)}


def hooks_not_run(head: dict, base: dict) -> dict:
    """PURE. hook -> why for the hooks that could not execute: crashed on the head and failed / crashed on the base
    too (the environment, not the change), or a missing executable on either side."""
    hh, bh = head.get("hooks") or {}, base.get("hooks") or {}
    out = {}
    for hook, rec in hh.items():
        b = bh.get(hook) or {}
        why = str(rec.get("why") or b.get("why") or "could not run")
        if rec.get("status") == "crashed" and (b.get("status") in ("crashed", "failed", None) or _ENV_MISSING.search(why)):
            out[hook] = why
        elif b.get("status") == "crashed" and _ENV_MISSING.search(str(b.get("why") or "")) and rec.get("status") != "failed":
            out[hook] = str(b.get("why"))
    return out


def hooks_line(head: dict, not_run: dict) -> str:
    """PURE. «SQUAD_STATIC_HOOKS: ran=ruff,pyright | not_run=ruff-format (Executable `uv` not found)»."""
    hh = head.get("hooks") or {}
    if not hh:
        return ""
    ran = [h for h, r in hh.items() if r.get("status") in ("passed", "failed") and h not in not_run]
    nr = [f"{h} ({str(w)[:80]})" for h, w in not_run.items()]
    return "SQUAD_STATIC_HOOKS: ran=" + ",".join(ran) + " | not_run=" + "; ".join(nr)


def new_errors(head: dict, base: dict) -> list:
    """PURE. Example lines of the errors the head has MORE of than the base (same key = same file + message)."""
    out = []
    for key, n in sorted((head.get("errors") or {}).items()):
        extra = int(n) - int((base.get("errors") or {}).get(key, 0))
        if extra > 0:
            out += list((head.get("examples") or {}).get(key) or [key])[-extra:]
    return out


def render(new: list, base_total: int, limit: int = 1800) -> str:
    """PURE. The compare report: a header, then one error per line, cut to fit the builder's 2 kB tail."""
    head = f"SQUAD_STATIC: {len(new)} new error(s) from the repo's own checks (pre-existing on the base: {base_total})"
    lines, used = [head], len(head)
    for i, ln in enumerate(new):
        ln = ln[:300]
        if used + len(ln) + 1 > limit:
            lines.append(f"... and {len(new) - i} more")
            break
        lines.append(ln)
        used += len(ln) + 1
    return "\n".join(lines)


def autofix(plan: dict, files: list, cwd: str) -> list:
    """The repo's own auto-fixers on files (never a formatter the repo does not configure). → the fixers that ran."""
    deadline = time.time() + float(plan.get("timeout") or 900)
    files = [f for f in files if f and os.path.exists(os.path.join(cwd, f))]
    ran: list = []
    if not files:
        return ran
    for check in plan.get("checks") or []:
        fixers = [str(h) for h in check.get("fixers") or [] if str(h).strip()]
        if not fixers:
            continue
        if check.get("kind") == "pre-commit":
            ensure_tools(["pre-commit"], deadline)
            env = {"PRE_COMMIT_HOME": os.path.join(_CACHE, "pre-commit"), "PRE_COMMIT_COLOR": "never", "NO_COLOR": "1"}
            for hook in fixers:
                _run([_bin("pre-commit"), "run", "--color", "never", hook, "--files", *files], cwd,
                     deadline - time.time(), env)
                ran.append(hook)
        elif check.get("kind") == "ruff":
            py = [f for f in files if f.endswith(_PY)]
            if not py:
                continue
            ensure_tools(["ruff"], deadline)
            _run([_venv_bin("ruff"), "check", "--fix", "--exit-zero", "--output-format=concise", *py], cwd,
                 deadline - time.time(), {"NO_COLOR": "1"})       # safe fixes only (no --unsafe-fixes)
            ran.append("ruff --fix")
            if check.get("format"):
                _run([_venv_bin("ruff"), "format", *py], cwd, deadline - time.time(), {"NO_COLOR": "1"})
                ran.append("ruff format")
    return ran


def main(argv: list) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    args = dict(zip(argv[2::2], argv[3::2]))
    try:
        with open(args["--plan"], encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, KeyError, ValueError) as ex:
        log(f"no plan: {type(ex).__name__}")
        say(f"SQUAD_STATIC_NOT_RUN: no plan ({type(ex).__name__})")
        return NOT_RUN
    if mode == "autofix":
        try:
            ran = autofix(plan, [f for f in str(args.get("--files") or "").split(",") if f], os.getcwd())
        except NotRun as ex:
            log(f"autofix not run: {ex}")
            say(f"SQUAD_STATIC_NOT_RUN: autofix: {ex}")
            return NOT_RUN
        say("SQUAD_STATIC_AUTOFIX: " + (", ".join(ran) or "none"))
        return CLEAN
    try:
        state = collect(plan, os.getcwd())
    except NotRun as ex:
        log(f"not run: {ex}")
        state = {"not_run": str(ex)[:300], "errors": {}, "examples": {}}
    state["trace"] = TRACE[-20:]
    if mode == "record":
        with open(args["--out"], "w", encoding="utf-8") as f:
            json.dump(state, f)
        say("SQUAD_STATIC_NOT_RUN: " + state["not_run"] if state["not_run"] else
              f"SQUAD_STATIC: baseline {sum(state['errors'].values())} error(s)")
        return NOT_RUN if state["not_run"] else CLEAN
    try:
        with open(args["--baseline"], encoding="utf-8") as f:
            base = json.load(f)
    except (OSError, KeyError, ValueError) as ex:
        log(f"baseline unreadable: {type(ex).__name__}")
        base = {"not_run": "no baseline"}
    if state["not_run"] or base.get("not_run"):
        say("SQUAD_STATIC_NOT_RUN: " + (state["not_run"] or "baseline: " + str(base.get("not_run"))))
        return NOT_RUN
    nr = hooks_not_run(state, base)
    for h in nr:     # a hook that could not run has no errors to compare
        for side in (state, base):
            for k in [k for k in (side.get("errors") or {}) if k == f"hook:{h}|failed"]:
                side["errors"].pop(k, None)
    new = new_errors(state, base)
    base_total = sum((base.get("errors") or {}).values())
    hl = hooks_line(state, nr)
    if hl:
        say(hl)
    try:
        hh = state.get("hooks") or {}
        with open(os.path.join(os.path.dirname(os.path.abspath(args["--baseline"])), "hooks.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"ran": [h for h, r in hh.items() if r.get("status") in ("passed", "failed") and h not in nr],
                       "not_run": nr, "skipped": [h for h, r in hh.items() if r.get("status") == "skipped"]}, f)
    except OSError as ex:
        log(f"hooks.json not written: {type(ex).__name__}")
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(args["--baseline"])), "new.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"new": new[:300], "base_total": base_total}, f)
    except OSError as ex:
        log(f"new.json not written: {type(ex).__name__}")
    if not new:     # clean among the hooks that ran; static_checks.run reads hooks.json — a hook not run is never clean
        say(f"SQUAD_STATIC: clean — no new errors (pre-existing on the base: {base_total})")
        return CLEAN
    say(render(new, base_total))
    return NEW


if __name__ == "__main__":
    sys.exit(main(sys.argv))
