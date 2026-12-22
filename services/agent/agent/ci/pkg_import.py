"""agent/ci/pkg_import.py — a Python LIBRARY must import in a clean environment with only its declared dependencies
(pytest #14853 run 5: src/_pytest/fixtures.py imported typing_extensions at module level; typing_extensions is not a
pytest runtime dependency, so «import pytest» failed in a fresh venv — and every check passed, because the sandbox and
the test environment had it installed).

At the finalize build (agent/ci/preflight.run_preflight), for a repo that builds a Python distribution
(pyproject [project] / [build-system], setup.py, setup.cfg):

  1. the checkout is installed NON-editable into a fresh environment — only the dependencies it declares, no extras,
     no test tools — on the PR head and on the base commit (agent/ci/repo_test_runner.py «import»);
  2. every public top-level module of the distribution is imported, plus a smoke test (the first console script
     answers --version or --help);
  3. a check that passes on the base and fails on the head is a NEW failure = not ready (repair loop, then red).
Verdicts: green | red | not_run (could not set up — never green) | none (not a Python distribution) | off
(SQ_CLEAN_IMPORT=off). Never raises.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pkg_import")

GREEN, RED, NOT_RUN, NONE, OFF = "green", "red", "not_run", "none", "off"
_OFF = ("0", "off", "false", "no")


def enabled() -> bool:
    return (os.getenv("SQ_CLEAN_IMPORT", "on") or "on").strip().lower() not in _OFF


def detect(cwd: str) -> dict:
    """{dist, python, smoke, timeout} for a Python distribution ({} = not one)."""
    from agent.ci import repo_tests as rt  # noqa: PLC0415 — _toml / python_floor
    files = set(os.listdir(cwd)) if os.path.isdir(cwd) else set()
    pp = rt._toml(os.path.join(cwd, "pyproject.toml")) if "pyproject.toml" in files else {}
    proj = pp.get("project") or {}
    name = str(proj.get("name") or "")
    if not name and "setup.cfg" in files:
        m = re.search(r"^\s*name\s*=\s*([A-Za-z0-9_.-]+)", rt._read(os.path.join(cwd, "setup.cfg")), re.M)
        name = m.group(1) if m else ""
    if not name and "setup.py" in files:
        m = re.search(r"name\s*=\s*['\"]([A-Za-z0-9_.-]+)['\"]", rt._read(os.path.join(cwd, "setup.py")))
        name = m.group(1) if m else ""
    if not name or not (pp.get("build-system") or proj or files & {"setup.py", "setup.cfg"}):
        return {}
    scripts = list((proj.get("scripts") or {}).keys())
    return {"dist": name, "python": rt.python_floor(str(proj.get("requires-python") or "")),
            "scripts": scripts, "timeout": 900}


def state_dir_of(cwd: str) -> str:
    return os.path.join(os.path.dirname(cwd.rstrip(os.sep)), ".sq-import")


def compare(head: dict, base: dict) -> list:
    """PURE. [(check, error)] that pass on the base (or the base could not even install) but fail on the head.
    A check missing on the base (a new public module) that fails on the head is new as well."""
    out = []
    hc, bc = head.get("checks") or {}, base.get("checks") or {}
    if not (head.get("install") or {}).get("ok"):
        if (base.get("install") or {}).get("ok"):
            return [("install", str((head.get("install") or {}).get("error") or "install failed"))]
        return []
    for k, v in hc.items():
        if v.get("ok"):
            continue
        if (bc.get(k) or {}).get("ok", None) is False:
            continue                               # fails on the base too: not the change
        out.append((k, str(v.get("error") or "failed")))
    return out


def summary(r: Any) -> str:
    r = r if isinstance(r, dict) else {}
    st = str(r.get("import") or "")
    dist = str(r.get("dist") or "the package")
    checks = ", ".join(r.get("checks") or []) or "import"
    if st == GREEN:
        return f"Clean-environment install + import ({dist}, declared dependencies only): {checks} — OK."
    if st == RED:
        bad = "; ".join(f"{k}: {str(e)[-200:]}" for k, e in (r.get("failures") or [])[:3])
        return f"Clean-environment install + import ({dist}, declared dependencies only): FAILED — {bad}."
    if st == NOT_RUN:
        return f"Clean-environment import ({dist}): not run — {str(r.get('why') or 'could not run')[:160]}."
    return ""


async def _side(run_cmd, cwd: str, state: str, plan_path: str, label: str, timeout: int) -> dict:
    import asyncio  # noqa: PLC0415
    out_path = os.path.join(state, f"{label}.json")
    try:
        os.remove(out_path)
    except OSError as e:
        _log.debug("pkg_import.no_old_result", error=type(e).__name__)
    cmd = (f"python3 {os.path.join(state, 'repo_test_runner.py')} import --plan {plan_path} --out {out_path} "
           f"--label {label} 2>&1")
    out = await asyncio.get_running_loop().run_in_executor(None, lambda: run_cmd(cwd, cmd, timeout + 60))
    try:
        with open(out_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        _log.warning("pkg_import.no_result", error=type(e).__name__)
        tail = " ".join((getattr(out, "error_output", "") or "").split())[-200:]
        return {"not_run": "the import check left no result" + (f": {tail}" if tail else "")}


async def run(cwd: str, *, base_branch: str = "", run_cmd: Any = None, fixer: Any = None,
              plan: Optional[dict] = None) -> dict:
    """→ {import, dist, checks, failures, why, rounds, files_changed, summary}. fixer(failures=, recheck=) ->
    awaitable {ok, rounds, files_changed}. Never raises."""
    from agent.ci import static_checks as sc  # noqa: PLC0415
    res: dict = {"import": NONE, "dist": "", "checks": [], "failures": [], "why": "", "rounds": [],
                 "files_changed": [], "summary": ""}
    if not enabled():
        res["import"] = OFF
        return res
    base_dir = ""
    try:
        import asyncio  # noqa: PLC0415
        plan = detect(cwd) if plan is None else plan
        if not plan:
            return res
        res["dist"] = plan.get("dist") or ""
        if run_cmd is None:
            from agent.ci.ratchet import run_local_test as run_cmd  # noqa: PLC0415
        state = state_dir_of(cwd)
        os.makedirs(state, exist_ok=True)
        shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "repo_test_runner.py"),
                        os.path.join(state, "repo_test_runner.py"))
        os.chmod(state, 0o777)
        os.chmod(os.path.join(state, "repo_test_runner.py"), 0o666)

        def write_plan(p: dict) -> str:
            path = os.path.join(state, "plan.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(p, f)
            os.chmod(path, 0o666)
            return path
        t = int(plan.get("timeout") or 900)
        sha = await asyncio.to_thread(sc.merge_base, cwd, base_branch)
        base_dir = await asyncio.to_thread(sc.ensure_base, cwd, sha) if sha else ""
        # the base first: the public modules it exposes are imported on the head too (one vanishing = a failure)
        base = await _side(run_cmd, base_dir, state, write_plan(plan), "base", t) if base_dir else {}
        meta = dict((base.get("meta") or {}) if isinstance(base, dict) else {})
        full = {**plan, "modules": [m for m in meta.get("tops") or [] if not str(m).startswith("_")]}
        head = await _side(run_cmd, cwd, state, write_plan(full), "head", t)
        if head.get("not_run"):
            res.update(**{"import": NOT_RUN, "why": str(head["not_run"])})
            return res
        if not base_dir or (isinstance(base, dict) and base.get("not_run")):
            res["why"] = "no baseline on the base commit — every failing check counts"
            base = {}
        fails = compare(head, base)
        if fails and fixer is not None:
            async def recheck() -> tuple:
                h = await _side(run_cmd, cwd, state, write_plan(full), "head", t)
                f = compare(h, base) if not h.get("not_run") else [("import check", str(h.get("not_run")))]
                return not f, [k for k, _e in f], {k: e for k, e in f}
            fx = await fixer(failures=fails, recheck=recheck) or {}
            res.update(rounds=list(fx.get("rounds") or []), files_changed=list(fx.get("files_changed") or []))
            if fx.get("files_changed"):
                head = await _side(run_cmd, cwd, state, write_plan(full), "head", t)
                fails = compare(head, base) if not head.get("not_run") else [("import check", str(head["not_run"]))]
        res.update(checks=list((head.get("checks") or {}).keys()), failures=fails,
                   **{"import": RED if fails else GREEN})
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("pkg_import.run_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        res.update(**{"import": NOT_RUN, "why": f"internal error ({type(e).__name__})"})
        return res
    finally:
        res["summary"] = summary(res)
        if base_dir:
            import asyncio  # noqa: PLC0415
            await asyncio.to_thread(sc.finish, cwd)
        _log.info("pkg_import.done", result=res.get("import"), failures=len(res.get("failures") or []))


__all__ = ["detect", "run", "compare", "summary", "enabled", "GREEN", "RED", "NOT_RUN", "NONE", "OFF"]
