"""agent/ci/static_checks.py — Squad verifies a change with the repo's OWN linters / type checkers, and only the
errors the change ADDED count (pytest #14853 trial, run 2: «green_build» while pre-commit's mypy reported 6 new
errors and ruff failed TC004 / E501 — Squad never ran the repo's configured checks).

At the finalize build (agent/ci/preflight.run_preflight, after a green build), for a repo with configured checks:

  detect(cwd)       PURE-ish. The checks the repo configures, in this order of preference:
                    .pre-commit-config.yaml → «pre-commit run --files <changed>» (+ «pre-commit run mypy --all-files»
                    when the config has a mypy hook: mypy errors show up in files the change never touched);
                    else pyproject.toml / setup.cfg / tox.ini / mypy.ini / ruff.toml / .flake8 → ruff, mypy, flake8;
                    else package.json scripts «lint» / «typecheck» / «type-check».
  prepare(cwd, …)   The base commit (merge-base with the PR's base branch) is checked out next to the workspace
                    (git worktree «<project>.sqbase», reused while it is at the same commit), the changed files are
                    listed, the stdlib runner (static_check_runner.py) and its plan are written beside it.
  The BASELINE run happens once on the base checkout; the head run «compare» prints only NEW errors, so the build
  self-heal (preflight._verify_with_ratchet, same iteration budget) gets exactly what the change broke and the
  head is re-checked after every repair. Only «clean» (no new errors) is verified; a tool that cannot be installed
  or times out is «not_run» — never green.

Verdicts: none (the repo configures no static checks) | clean | red (new errors left after the repair budget) |
not_run (could not run: no base, install failed, timeout) | off (SQ_STATIC_CHECKS=off).
Tool installs + pre-commit environments are cached in the builder cache volume ($HOME/.caches). Never raises.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.static_checks")

NONE, CLEAN, RED, NOT_RUN, OFF = "none", "clean", "red", "not_run", "off"
_OFF = ("0", "off", "false", "no")
_RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static_check_runner.py")
_MYPY_HOOK = re.compile(r"^\s*-\s*id:\s*['\"]?mypy['\"]?\s*$", re.M)
_HOOK_IDS = re.compile(r"^\s*-\s*id:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*$", re.M)
# the repo's own auto-fixer hooks (static_check_runner autofix runs only those the repo configures)
_FIXER_HOOKS = ("ruff", "ruff-check", "ruff-format", "black", "isort", "pyupgrade", "autoflake", "add-trailing-comma",
                "trailing-whitespace", "end-of-file-fixer")
_CONFIGS = ("pyproject.toml", "setup.cfg", "tox.ini", "mypy.ini", ".mypy.ini", "ruff.toml", ".ruff.toml", ".flake8")


def enabled() -> bool:
    return (os.getenv("SQ_STATIC_CHECKS", "on") or "on").strip().lower() not in _OFF


def timeout_s() -> int:
    try:
        return max(120, int(os.getenv("SQ_STATIC_CHECKS_TIMEOUT_S", "1200") or 1200))
    except ValueError:
        _log.warning("static_checks.bad_timeout_env")
        return 1200


def _read(path: str, limit: int = 400_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError as e:
        _log.debug("static_checks.read_failed", error=type(e).__name__)
        return ""


def detect(cwd: str) -> list:
    """The repo's configured static checks as runner plan entries ([] = none configured)."""
    pc = _read(os.path.join(cwd, ".pre-commit-config.yaml")) or _read(os.path.join(cwd, ".pre-commit-config.yml"))
    if pc.strip():
        ids = list(dict.fromkeys(_HOOK_IDS.findall(pc)))
        return [{"kind": "pre-commit", "all_files": ["mypy"] if _MYPY_HOOK.search(pc) else [],
                 "fixers": [h for h in ids if h in _FIXER_HOOKS], "hooks": ids}]
    cfg = "\n".join(_read(os.path.join(cwd, n)) for n in _CONFIGS)
    out = []
    if re.search(r"^\[tool\.ruff\b", cfg, re.M) or os.path.exists(os.path.join(cwd, "ruff.toml")) \
            or os.path.exists(os.path.join(cwd, ".ruff.toml")):
        out.append({"kind": "ruff", "fixers": ["ruff"],
                    "format": bool(re.search(r"^\[tool\.ruff\.format\b", cfg, re.M))})
    if re.search(r"^\[(?:tool\.)?mypy\b", cfg, re.M):
        files_cfg = re.search(r"^\[(?:tool\.)?mypy\][^\[]*?^\s*files\s*=", cfg, re.M | re.S)
        out.append({"kind": "mypy", "configured_files": bool(files_cfg)})
    if re.search(r"^\[flake8\]", cfg, re.M):
        out.append({"kind": "flake8"})
    if out:
        return out
    try:
        scripts = (json.loads(_read(os.path.join(cwd, "package.json")) or "{}") or {}).get("scripts") or {}
    except ValueError as e:
        _log.debug("static_checks.package_json_unreadable", error=type(e).__name__)
        scripts = {}
    return [{"kind": "npm", "script": s} for s in ("lint", "typecheck", "type-check") if scripts.get(s)]


def _git(cwd: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def _merge_base_of(cwd: str, refs: list) -> str:
    for ref in refs:
        r = _git(cwd, "merge-base", "HEAD", ref)
        sha = (r.stdout or "").strip()
        if r.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,64}", sha):
            return sha
    return ""


def merge_base(cwd: str, base_branch: str = "") -> str:
    """The commit the change started from ('' = unknown → the checks are not_run, never green). A workspace cloned
    with only its working branch (pytest #14853 run 3: «the base commit is unknown») fetches the base branch first."""
    names = list(dict.fromkeys(b for b in (base_branch, "main", "master") if b))
    sha = _merge_base_of(cwd, [r for b in names for r in (f"origin/{b}", b)] + ["origin/HEAD"])
    if sha:
        return sha
    for b in names:
        try:
            f = _git(cwd, "fetch", "-q", "--no-tags", "origin", f"+refs/heads/{b}:refs/remotes/origin/{b}", timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            _log.warning("static_checks.base_fetch_failed", branch=b, error=type(e).__name__)
            continue
        if f.returncode == 0:
            sha = _merge_base_of(cwd, [f"origin/{b}"])
            if sha:
                return sha
    return ""


def changed_files(cwd: str, base_sha: str) -> list:
    """Files the change touched vs the base (committed + uncommitted + new), deleted files excluded."""
    tracked = (_git(cwd, "diff", "--name-only", "--diff-filter=d", base_sha).stdout or "").splitlines()
    new = (_git(cwd, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines()
    return sorted({p.strip() for p in tracked + new if p.strip()})


def base_dir_of(cwd: str) -> str:
    return cwd.rstrip(os.sep) + ".sqbase"


def ensure_base(cwd: str, base_sha: str) -> str:
    """A detached worktree of base_sha beside the workspace ('' = could not)."""
    d = base_dir_of(cwd)
    try:
        if os.path.isdir(d):
            cur = (_git(d, "rev-parse", "HEAD").stdout or "").strip()
            if cur == base_sha:
                return d
            _git(cwd, "worktree", "remove", "--force", d)
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
        _git(cwd, "worktree", "prune")
        r = _git(cwd, "worktree", "add", "--detach", d, base_sha, timeout=300)
        return d if r.returncode == 0 and os.path.isdir(d) else ""
    except (OSError, subprocess.SubprocessError) as e:
        _log.warning("static_checks.base_failed", error=type(e).__name__)
        return ""


def prepare(cwd: str, base_branch: str = "", *, checks: Optional[list] = None) -> dict:
    """{ok, why, base_sha, base_dir, plan, runner, state_dir, files, checks}. Never raises."""
    out: dict = {"ok": False, "why": "", "files": [], "checks": []}
    try:
        checks = detect(cwd) if checks is None else checks
        out["checks"] = checks
        if not checks:
            out["why"] = "no static checks configured"
            return out
        sha = merge_base(cwd, base_branch)
        if not sha:
            out["why"] = "the base commit is unknown"
            return out
        files = changed_files(cwd, sha)
        base = ensure_base(cwd, sha)
        if not base:
            out["why"] = "the base commit could not be checked out"
            return out
        state = os.path.join(os.path.dirname(cwd.rstrip(os.sep)), ".sq-static")
        os.makedirs(state, exist_ok=True)
        runner = os.path.join(state, "static_check_runner.py")
        shutil.copyfile(_RUNNER, runner)
        plan = os.path.join(state, "plan.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"checks": checks, "files": files, "timeout": timeout_s() - 60}, f)
        for p in (state, runner, plan):
            os.chmod(p, 0o777 if p == state else 0o666)   # the builder runs as the workspace owner or «runner»
        out.update(ok=True, base_sha=sha, base_dir=base, plan=plan, runner=runner, state_dir=state, files=files)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("static_checks.prepare_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        out["why"] = f"setup failed ({type(e).__name__})"
        return out


def record_command(prep: dict) -> str:
    return (f"python3 {prep['runner']} record --plan {prep['plan']} "
            f"--out {os.path.join(prep['state_dir'], 'baseline.json')} 2>&1")


def compare_command(prep: dict) -> str:
    return (f"python3 {prep['runner']} compare --plan {prep['plan']} "
            f"--baseline {os.path.join(prep['state_dir'], 'baseline.json')} 2>&1")


def autofix_command(prep: dict, files: list) -> str:
    import shlex  # noqa: PLC0415
    return (f"python3 {prep['runner']} autofix --plan {prep['plan']} "
            f"--files {shlex.quote(','.join(f for f in files if f and ',' not in f))} 2>&1")


def hooks_report(state_dir: str) -> dict:
    """{ran: [...], not_run: {hook: why}, skipped: [...]} of the last compare run ({} = none written)."""
    try:
        with open(os.path.join(state_dir or "", "hooks.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError) as e:
        _log.debug("static_checks.no_hooks_report", error=type(e).__name__)
        return {}


def ran_label(res: dict) -> str:
    """PURE. «ran: ruff, pyright; not run: ruff-format (Executable `uv` not found)» ('' = no per-hook report)."""
    ran = [str(h) for h in res.get("ran") or []]
    nr = res.get("hooks_not_run") or {}
    parts = []
    if ran:
        parts.append("ran: " + ", ".join(ran[:12]))
    if nr:
        parts.append("not run: " + "; ".join(f"{h} ({str(w)[:70]})" for h, w in list(nr.items())[:6]))
    return "; ".join(parts)


def not_run_reason(output: str) -> str:
    """PURE. The runner's «could not run» reason ('' = it ran)."""
    m = re.search(r"SQUAD_STATIC_NOT_RUN:\s*(.*)", output or "")
    return (m.group(1).strip() or "could not run")[:200] if m else ""


def new_error_lines(output: str) -> list:
    """PURE. The new-error lines of a compare report."""
    lines = (output or "").splitlines()
    return [ln for ln in lines if ln.strip() and not ln.startswith(("SQUAD_STATIC", "... and"))]


def tools_label(checks: list) -> str:
    """PURE. «pre-commit (incl. mypy --all-files)» / «ruff, mypy» / «npm run lint»."""
    names = []
    for c in checks or []:
        k = str((c or {}).get("kind") or "")
        if k == "pre-commit":
            names.append("pre-commit" + (" (incl. mypy --all-files)" if c.get("all_files") else ""))
        elif k == "npm":
            names.append(f"npm run {c.get('script')}")
        elif k:
            names.append(k)
    return ", ".join(names)


def rounds_text(rounds: Any) -> str:
    """PURE. «auto-fix 6→5, round 1 5→2, round 2 2→0» ('' = no repair round ran)."""
    parts = []
    for r in rounds or []:
        if not isinstance(r, dict):
            continue
        name = "auto-fix" if r.get("round") == "auto-fix" else f"round {r.get('round')}"
        tail = (" (reverted: it undid the requested change)" if r.get("undid") else
                " (reverted)" if r.get("reverted") else "")
        parts.append(f"{name} {int(r.get('before') or 0)}→{int(r.get('after') or 0)}{tail}")
    return ", ".join(parts)


def chat_line(result: Any) -> str:
    """PURE. «Static checks: round 1 6→2, round 2 2→0 ✅» for the chat ('' = no repair round ran)."""
    r = result if isinstance(result, dict) else {}
    rt = rounds_text(r.get("rounds"))
    if not rt:
        return ""
    st = str(r.get("static") or "")
    mark = " ✅" if st == CLEAN else (f" ❌ ({int(r.get('new_count') or 0)} new error(s) left)" if st == RED else "")
    return f"Static checks: {rt}{mark}"


def _ignores_text(r: dict) -> str:
    ig = [i for i in r.get("ignores") or [] if isinstance(i, dict)]
    if not ig:
        return ""
    return " Targeted ignores added: " + "; ".join(
        f"{i.get('file')}:{i.get('line')} [{i.get('code')}]" for i in ig[:4]) + "."


def summary(result: dict) -> str:
    """PURE. One honest line for the PR body / chat."""
    r = result if isinstance(result, dict) else {}
    st, tools = str(r.get("static") or ""), str(r.get("tools") or "the repo's checks")
    if ran_label(r):
        tools = f"{tools} — {ran_label(r)}"
    fixed = int(r.get("iterations") or 0)
    rt = rounds_text(r.get("rounds"))
    if st == CLEAN:
        if rt:
            return f"Static checks ({tools}): clean — no new errors vs the base branch ({rt}) ✅.{_ignores_text(r)}"
        tail = f" after {fixed} repair round(s)" if fixed else ""
        return f"Static checks ({tools}): clean — no new errors vs the base branch{tail}."
    if st == RED:
        n = int(r.get("new_count") or 0)
        if rt:
            stop = f"; stopped: {r.get('stopped')}" if r.get("stopped") else ""
            return (f"Static checks ({tools}): FAILED — {n or 'some'} new error(s) vs the base branch remain "
                    f"({rt}{stop}).{_ignores_text(r)}")
        return (f"Static checks ({tools}): FAILED — {n or 'some'} new error(s) vs the base branch remain"
                + (f" after {fixed} repair round(s)." if fixed else "."))
    if st == NOT_RUN:
        return f"Static checks ({tools}): not run — {str(r.get('why') or 'could not run')[:160]}."
    return ""


def finish(cwd: str) -> None:
    """Drop the base worktree (keeps the tool caches). Never raises."""
    try:
        d = base_dir_of(cwd)
        if os.path.isdir(d):
            _git(cwd, "worktree", "remove", "--force", d)
    except (OSError, subprocess.SubprocessError) as e:
        _log.debug("static_checks.finish_failed", error=type(e).__name__)


async def run(cwd: str, *, base_branch: str = "", run_cmd: Any = None, repair: Any = None,
              checks: Optional[list] = None, fixer: Any = None) -> dict:
    """Baseline on the base commit, then the head (with repair). → {static, tools, why, new, new_count, iterations,
    files_changed, rounds, ignores, stopped}. run_cmd(cwd, cmd, timeout) -> LocalTestResult (default: the builder).
    fixer(prep=, command=, output=, run_cmd=) -> awaitable dict {ok, output, rounds, files_changed, ignores, stopped,
    iterations} — the dedicated static-check repair (agent/ci/static_repair.py); legacy repair(command) -> awaitable
    (green, last_error, files_touched, iterations, missing_tool). Never raises."""
    import asyncio  # noqa: PLC0415
    res: dict = {"static": NONE, "tools": "", "why": "", "new": [], "new_count": 0, "iterations": 0,
                 "files_changed": [], "rounds": [], "ignores": [], "stopped": "", "ran": [], "hooks_not_run": {}}
    if not enabled():
        res["static"] = OFF
        return res
    try:
        prep = await asyncio.to_thread(prepare, cwd, base_branch, checks=checks)
        res["tools"] = tools_label(prep.get("checks") or [])
        if not prep.get("checks"):
            return res
        if not prep.get("ok"):
            res.update(static=NOT_RUN, why=prep.get("why") or "setup failed")
            return res
        if run_cmd is None:
            from agent.ci.ratchet import run_local_test as run_cmd  # noqa: PLC0415
        base = await asyncio.get_running_loop().run_in_executor(
            None, lambda: run_cmd(prep["base_dir"], record_command(prep), timeout_s()))
        why = not_run_reason(getattr(base, "error_output", "") or "")
        if why or not os.path.exists(os.path.join(prep["state_dir"], "baseline.json")):
            res.update(static=NOT_RUN, why=f"baseline: {why or 'no result'}")
            return res
        cmd = compare_command(prep)
        out = await asyncio.get_running_loop().run_in_executor(None, lambda: run_cmd(cwd, cmd, timeout_s()))
        ok, err, touched, iters = bool(getattr(out, "passed", False)), getattr(out, "error_output", "") or "", [], 0
        if not ok and not not_run_reason(err) and fixer is not None:    # new errors → the static-check repair
            fx = await fixer(prep=prep, command=cmd, output=err, run_cmd=run_cmd) or {}
            ok, err = bool(fx.get("ok")), str(fx.get("output") or err)
            touched, iters = list(fx.get("files_changed") or []), int(fx.get("iterations") or 0)
            res.update(rounds=list(fx.get("rounds") or []), ignores=list(fx.get("ignores") or []),
                       stopped=str(fx.get("stopped") or ""))
        elif not ok and not not_run_reason(err) and repair is not None:   # legacy: the build self-heal loop
            ok, err, touched, iters, _missing = await repair(cmd)
        res.update(iterations=int(iters or 0), files_changed=list(touched or []))
        hr = hooks_report(prep.get("state_dir") or "")
        res.update(ran=list(hr.get("ran") or []), hooks_not_run=dict(hr.get("not_run") or {}))
        if ok and res["hooks_not_run"]:      # clean among the hooks that ran — a hook that could not run is never clean
            res.update(static=NOT_RUN, why="hook(s) could not run: " + "; ".join(
                f"{h} ({str(w)[:80]})" for h, w in res["hooks_not_run"].items()))
            return res
        if ok:
            res["static"] = CLEAN
            return res
        why = not_run_reason(err or "")
        if why:
            res.update(static=NOT_RUN, why=why)
            return res
        new = new_error_lines(err or "")
        m = re.search(r"SQUAD_STATIC: (\d+) new error", err or "")
        res.update(static=RED, new=new[:20], new_count=int(m.group(1)) if m else len(new))
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("static_checks.run_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        res.update(static=NOT_RUN, why=f"internal error ({type(e).__name__})")
        return res
    finally:
        await asyncio.to_thread(finish, cwd)


__all__ = ["detect", "prepare", "run", "summary", "rounds_text", "chat_line", "autofix_command", "compare_command", "tools_label", "not_run_reason", "new_error_lines", "enabled",
           "merge_base", "changed_files", "NONE", "CLEAN", "RED", "NOT_RUN", "OFF"]
