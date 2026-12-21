"""observability/code_health.py — the objective metrics behind the
code-excellence ratchets (CODE_EXCELLENCE_PLAN.md, burn B1).

One collector, two consumers:
  * tests/test_code_ratchets.py — compares against the FROZEN baseline
    (tests/ratchet_baseline.json); any regression fails CI.
  * `python -m observability.code_health` — prints the full metrics
    JSON (the CI artifact `code_health.json`).

Numbers are the source of truth for the excellence program; LLM audit
probes only interpret them. AST-based where structure matters so strings
and comments never count.
"""
from __future__ import annotations

import ast
import json
import pathlib
import re
from typing import Any

# Same production scope as the max_tokens lint — keep the two aligned.
EXCLUDE_DIRS = (
    "tests/", "scripts/", "eval/", "alembic/",
    "__pycache__/", ".venv/", "tools/",
    # CUSTOMER workspace checkouts + runtime artifacts — their code
    # health is their business; scanning them also breaks CI parity
    # (checkouts exist locally, not on runners).
    "data/", "workspaces/",
)

GOD_MODULE_CEILING = 1500  # LOC allowed for NEW files
# A function longer than this is a "god-function" — the file-LOC ratchet can't
# see it (2026-07-05 audit: handle_message=4050, run_claude_code=3287,
# _plan_milestone=2202 all sat under the file cap). Everything already over the
# line is frozen in the baseline (can only shrink); new ones fail CI.
FUNC_CEILING = 300

# Canonical state vocabulary lives in v2/states.py (P0.2). A module that
# declares its own collection containing these SENTINEL members is
# defining a competing terminal-state list — the drift that manufactures
# zombies. (Heuristic on purpose; the grandfather list absorbs today's
# offenders, the ratchet stops new ones.)
_STATE_SENTINELS = {"completed", "cancelled", "expired"}
_STATE_SOURCE = "v2/states.py"
_STATE_SCAN_EXEMPT = {_STATE_SOURCE, "observability/code_health.py"}

_FLAG_RE = re.compile(r"[\"']（?(SQ_[A-Z0-9_]+)[\"']")

# Method/function names that count as "this handler is NOT silent" — it logs,
# re-raises via a helper, or reports the error somewhere observable.
_LOG_CALL_NAMES = frozenset({
    "debug", "info", "warning", "warn", "error", "exception", "critical",
    "log", "print", "capture_exception", "capture_message", "emit",
    "log_error", "log_llm_decision", "record_error",
})


def _handler_is_silent(node: ast.ExceptHandler) -> bool:
    """True when an except body neither re-raises NOR logs/reports — the error
    vanishes with no trace. `except Exception: pass|return|continue` with no log
    is the archetype (2026-07-05 audit: spec_pipeline.py had 161 handlers, 1
    logged). A handler that raises, or calls anything log-ish, is NOT silent."""
    for n in ast.walk(node):
        if isinstance(n, ast.Raise):
            return False
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else (
                f.id if isinstance(f, ast.Name) else "")
            if name in _LOG_CALL_NAMES:
                return False
    return True


def _prod_files(root: pathlib.Path) -> list[pathlib.Path]:
    out = []
    for f in sorted(root.rglob("*.py")):
        rel = str(f.relative_to(root))
        if any(rel.startswith(d) or f"/{d}" in f"/{rel}" for d in EXCLUDE_DIRS):
            continue
        out.append(f)
    return out


def collect(root: pathlib.Path) -> dict[str, Any]:
    """Full metrics sweep. Never raises on a bad file — it just skips
    (a syntax-broken file fails CI elsewhere)."""
    file_loc: dict[str, int] = {}
    bare_excepts: dict[str, int] = {}
    prints: dict[str, int] = {}
    flags: set[str] = set()
    state_list_sites: dict[str, int] = {}
    big_functions: dict[str, int] = {}
    silent_excepts: dict[str, int] = {}

    for f in _prod_files(root):
        rel = str(f.relative_to(root))
        try:
            src = f.read_text()
        except UnicodeDecodeError:
            continue
        loc = src.count("\n") + 1
        file_loc[rel] = loc
        for m in _FLAG_RE.finditer(src):
            flags.add(m.group(1))
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue
        n_bare = n_print = n_state = n_silent = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    n_bare += 1
                if _handler_is_silent(node):
                    n_silent += 1
            elif (isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Name)
                  and node.func.id == "print"):
                n_print += 1
            elif (isinstance(node, (ast.Set, ast.Tuple, ast.List))
                  and rel not in _STATE_SCAN_EXEMPT):
                consts = {e.value for e in node.elts
                          if isinstance(e, ast.Constant)
                          and isinstance(e.value, str)}
                if _STATE_SENTINELS <= consts:
                    n_state += 1
            elif (isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Name)
                  and node.func.id == "frozenset"
                  and rel not in _STATE_SCAN_EXEMPT):
                for arg in node.args:
                    if isinstance(arg, (ast.Set, ast.Tuple, ast.List)):
                        consts = {e.value for e in arg.elts
                                  if isinstance(e, ast.Constant)
                                  and isinstance(e.value, str)}
                        if _STATE_SENTINELS <= consts:
                            n_state += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", None)
                if end:
                    flen = end - node.lineno + 1
                    if flen > FUNC_CEILING:
                        key = f"{rel}::{node.name}"
                        big_functions[key] = max(big_functions.get(key, 0), flen)
        if n_bare:
            bare_excepts[rel] = n_bare
        if n_print:
            prints[rel] = n_print
        if n_state:
            state_list_sites[rel] = n_state
        if n_silent:
            silent_excepts[rel] = n_silent

    return {
        "file_loc": file_loc,
        "bare_excepts": bare_excepts,
        "prints": prints,
        "flags": sorted(flags),
        "state_list_sites": state_list_sites,
        "big_functions": big_functions,
        "silent_excepts": silent_excepts,
        "totals": {
            "files": len(file_loc),
            "loc": sum(file_loc.values()),
            "bare_excepts": sum(bare_excepts.values()),
            "prints": sum(prints.values()),
            "flags": len(flags),
            "state_list_sites": sum(state_list_sites.values()),
            "god_modules": sum(1 for v in file_loc.values()
                               if v > GOD_MODULE_CEILING),
            "god_functions": len(big_functions),
            "silent_excepts": sum(silent_excepts.values()),
        },
    }


def agent_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1]


if __name__ == "__main__":
    print(json.dumps(collect(agent_root()), indent=2))
