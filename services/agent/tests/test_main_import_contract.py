"""test_main_import_contract.py — every `from main import X` must resolve.

The 2026-07-03 incident: P0.3 (#72) deleted main._get_session_orchestrator
but spec_orchestrator still lazily imported it → every spec-gen died with
ImportError at runtime ("Could not generate the spec" for ALL roles) while
CI stayed green, because lazy imports only fire on the live path.

This test is static (AST) — main.py can't be imported in unit CI (it
requires env/config at import time), so we parse it instead: collect every
module-level binding (defs, classes, assignments — including inside
try/except at module level — and imported names), then assert every
`from main import X` anywhere in the codebase names one of them.
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

EXCLUDE_DIRS = {"tests", "__pycache__", "data", "workspaces", "node_modules",
                "admin"}


def _module_level_names(tree: ast.Module) -> set[str]:
    """Every name bound at main.py module level, including inside
    module-level try/except/if blocks (where the lang caches live)."""
    names: set[str] = set()

    def visit_block(body):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        names.add(t.id)
                    elif isinstance(t, ast.Tuple):
                        names.update(e.id for e in t.elts if isinstance(e, ast.Name))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    names.add((a.asname or a.name).split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == "*":
                        continue
                    names.add(a.asname or a.name)
            elif isinstance(node, ast.Try):
                visit_block(node.body)
                for h in node.handlers:
                    visit_block(h.body)
                visit_block(node.orelse)
                visit_block(node.finalbody)
            elif isinstance(node, (ast.If, ast.With)):
                visit_block(node.body)
                if hasattr(node, "orelse"):
                    visit_block(node.orelse)
    visit_block(tree.body)
    return names


def _main_imports_in(path: pathlib.Path) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text())
    except (SyntaxError, UnicodeDecodeError):
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "main" and node.level == 0:
            for a in node.names:
                out.append((node.lineno, a.name))
    return out


def test_every_from_main_import_resolves():
    main_names = _module_level_names(ast.parse((ROOT / "main.py").read_text()))
    missing = []
    for f in ROOT.rglob("*.py"):
        rel = f.relative_to(ROOT)
        if rel.parts[0] in EXCLUDE_DIRS or f.name == "main.py":
            continue
        for lineno, sym in _main_imports_in(f):
            if sym not in main_names:
                missing.append(f"{rel}:{lineno} imports main.{sym} — not defined in main.py")
    assert not missing, (
        "ORPHANED `from main import` (deleting from main.py requires fixing "
        "every lazy import site — they fail at RUNTIME, not in CI):\n  "
        + "\n  ".join(missing)
    )
