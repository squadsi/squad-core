"""v2/runtime_diag/plan.py — the diagnostic build plan (PURE, no I/O beyond reads).

A diagnostic build is the customer's front, unchanged except for edits that are
REQUIRED to observe it and are listed in the evidence:
  * the API base URL → the route-faithful mock (environment config keys),
  * framework dev mode (so the framework's debug probes exist),
  * the route guards ON THE REPORTED PATH ONLY → allow (auth is not what is
    being diagnosed; every other route keeps its guards).
Bisection variants add ONE more controlled change each (e.g. every ancestor on
the route chain switched to the framework-default rendering strategy).
"""
from __future__ import annotations

import json
import os
import re

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.plan")

GUARD_KEYS = ("canActivate", "canActivateChild", "canLoad", "canMatch", "beforeEnter")


def _read(p: str) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()
    except OSError:
        _log.debug("runtime_diag.swallowed", where="plan.py:25")
        return ""


def sha(p: str) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha1(_read(p).encode("utf-8", "replace")).hexdigest()


def angular_main(front: str) -> str:
    try:
        ng = json.loads(_read(os.path.join(front, "angular.json")) or "{}")
        proj = next(iter((ng.get("projects") or {}).values()), {})
        opts = (proj.get("architect") or {}).get("build", {}).get("options", {})
        m = opts.get("main") or opts.get("browser")
        if m:
            return m
    except (ValueError, AttributeError):
        _log.debug("runtime_diag.swallowed", where="plan.py:42")
        pass
    return "src/main.ts"


def base_edits(front: str, framework: str, routes: list) -> tuple:
    """(edits, notes) — the observation-only edits."""
    edits, notes = [], []
    if framework == "angular":
        rel = angular_main(front)
        t = _read(os.path.join(front, rel))
        m = re.search(r"enableProdMode\(\s*\)\s*;?", t)
        if m:
            edits.append({"file": rel, "start": m.start(), "end": m.end(), "sha": sha(os.path.join(front, rel)),
                          "text": "/* sq-diag: dev mode so framework probes exist */"})
            notes.append(f"{rel}: production mode off in the diagnostic build (framework probes)")
    for n in routes or []:
        for k, span in (getattr(n, "guards", None) or {}).items():
            if k in GUARD_KEYS:
                edits.append({"file": os.path.relpath(n.file, front), "start": span[0], "end": span[1],
                              "sha": sha(n.file), "text": "[]"})
                notes.append(f"{os.path.relpath(n.file, front)}:{n.line} route '{n.path}': {k} disabled "
                             "in the diagnostic build (auth is not under test)")
    return edits, notes


def strategy_variant(front: str, components: list) -> tuple:
    """Bisection variant: every ANCESTOR (not the leaf) whose rendering strategy is
    set to a non-default value → the framework default. (edits, notes) — empty
    when no ancestor sets one."""
    edits, notes = [], []
    for c in components[:-1]:
        m = c["meta"]
        cd = (m.change_detection or "").strip()
        if not cd or cd.endswith(".Default") or not m.change_detection_span:
            continue
        default = re.sub(r"\.\w+$", ".Default", cd) if "." in cd else "Default"
        edits.append({"file": os.path.relpath(m.file, front), "start": m.change_detection_span[0],
                      "end": m.change_detection_span[1], "sha": sha(m.file), "text": default})
        notes.append(f"{os.path.relpath(m.file, front)}:{m.change_detection_line} {m.name}: "
                     f"{cd} → {default}")
    return edits, notes


def build_plan(front: str, front_rel: str, framework: str, *, api_url: str, mock: dict, ports: dict,
               builds: list) -> dict:
    from v2.goal_run import stack  # noqa: PLC0415
    fp = stack.front_plan(front, "angular" if framework == "angular" else "vite", api_url)
    build = fp["build"]
    out_flag = "--output-path" if framework == "angular" else ""
    if framework != "angular":
        pkg = {}
        try:
            pkg = json.loads(_read(os.path.join(front, "package.json")) or "{}")
        except ValueError:
            _log.debug("runtime_diag.swallowed", where="plan.py:96")
            pkg = {}
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        if "vite" in deps:
            build, out_flag = "npx vite build --mode development --minify false", "--outDir"
    return {"front": {"dir": front_rel, "build": build, "env": fp.get("env") or {},
                      "patches": fp.get("patches") or [], "out_flag": out_flag},
            "builds": builds, "mock": {**mock, "cors": True}, "ports": ports, "hold_s": 1500}


__all__ = ["base_edits", "strategy_variant", "build_plan", "angular_main"]
