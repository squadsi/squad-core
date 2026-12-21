#!/usr/bin/env python3
"""settle_cleanup.py — the second half of retiring settled flags (after settle_flags.py).

  1. module constants FLAG = "SQ_X" for retired flags that nothing reads any more;
  2. functions / private module constants that the fold made unreachable: defined in
     a changed file, referenced in production code at HEAD, referenced nowhere now
     (repeated until nothing more dies — a legacy helper often only fed another);
  3. test statements that only set / clear a retired flag
     (monkeypatch.setenv / delenv, os.environ[...] = / .pop / setdefault);
  4. registry entries of retired flags no production code mentions any more.

    python scripts/flags/settle_cleanup.py --flags @file [--dry-run]

Unused imports are left to "ruff check --fix --select F401" on the changed files.
"""
from __future__ import annotations

import argparse
import collections
import json
import pathlib
import re
import subprocess
import sys

import libcst as cst

ROOT = pathlib.Path(__file__).resolve().parents[2]
AGENT = ROOT / "services" / "agent"
REGISTRY = AGENT / "flags" / "registry.json"
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_test(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return "tests/" in rel or name == "conftest.py"     # prod modules may be named test_*


def _prod_files() -> list[pathlib.Path]:
    out = []
    for p in sorted((ROOT / "services").rglob("*.py")):
        rel = str(p.relative_to(ROOT))
        if "__pycache__" in rel or "/." in rel or _is_test(rel) or p == REGISTRY:
            continue
        out.append(p)
    for p in sorted((ROOT / "scripts").rglob("*.py")):
        if "scripts/flags/" not in str(p):
            out.append(p)
    return out


def _test_files() -> list[pathlib.Path]:
    return [p for p in sorted((ROOT / "services").rglob("*.py"))
            if "__pycache__" not in str(p) and _is_test(str(p.relative_to(ROOT)))]


def _changed() -> list[pathlib.Path]:
    out = subprocess.run(["git", "diff", "--name-only", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout
    return [ROOT / p for p in out.split() if p.endswith(".py") and (ROOT / p).exists()]


def _head(path: pathlib.Path) -> str:
    rel = str(path.relative_to(ROOT))
    r = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=ROOT, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _counts(texts) -> collections.Counter:
    c: collections.Counter = collections.Counter()
    for t in texts:
        c.update(WORD.findall(t))
    return c


class _Remove(cst.CSTTransformer):
    """Drop module-level defs / simple assignments named in self.names."""

    def __init__(self, names: set[str]):
        self.names = names
        self.removed: list[str] = []
        self.depth = 0

    def visit_FunctionDef(self, node):
        self.depth += 1

    def visit_ClassDef(self, node):
        self.depth += 1

    def leave_ClassDef(self, orig, upd):
        self.depth -= 1
        return upd

    def leave_FunctionDef(self, orig, upd):
        self.depth -= 1
        if self.depth == 0 and upd.name.value in self.names:
            self.removed.append(upd.name.value)
            return cst.RemoveFromParent()
        return upd

    def leave_SimpleStatementLine(self, orig, upd):
        if self.depth == 0 and len(upd.body) == 1:
            s = upd.body[0]
            tgt = None
            if isinstance(s, cst.Assign) and len(s.targets) == 1:
                tgt = s.targets[0].target
            elif isinstance(s, cst.AnnAssign):
                tgt = s.target
            if isinstance(tgt, cst.Name) and tgt.value in self.names:
                self.removed.append(tgt.value)
                return cst.RemoveFromParent()
        return upd


def _module_names(tree: cst.Module, flags: set[str]) -> tuple[set[str], set[str]]:
    """(defs + private consts defined at module level, constants holding a retired flag name)."""
    names, flagconsts = set(), set()
    for stmt in tree.body:
        if isinstance(stmt, cst.FunctionDef):
            names.add(stmt.name.value)
        elif isinstance(stmt, cst.SimpleStatementLine) and len(stmt.body) == 1:
            s = stmt.body[0]
            tgt = val = None
            if isinstance(s, cst.Assign) and len(s.targets) == 1:
                tgt, val = s.targets[0].target, s.value
            elif isinstance(s, cst.AnnAssign):
                tgt, val = s.target, s.value
            if isinstance(tgt, cst.Name):
                if isinstance(val, cst.SimpleString) and val.evaluated_value in flags:
                    flagconsts.add(tgt.value)
                elif tgt.value.startswith("_") and not tgt.value.startswith("__"):
                    names.add(tgt.value)
    return names, flagconsts


_ENV_CALLS = {"setenv", "delenv", "pop", "setdefault", "set_flag"}


class _TestLines(cst.CSTTransformer):
    def __init__(self, flags):
        self.flags = flags
        self.n = 0

    def _mentions(self, node) -> bool:
        code = cst.Module(body=[]).code_for_node(node)
        return any(re.search(rf"[\"']{re.escape(f)}[\"']", code) for f in self.flags)

    def leave_SimpleStatementLine(self, orig, upd):
        if len(upd.body) != 1:
            return upd
        s = upd.body[0]
        target = None
        if isinstance(s, cst.Expr) and isinstance(s.value, cst.Call):
            f = s.value.func
            if isinstance(f, cst.Attribute) and f.attr.value in _ENV_CALLS and s.value.args:
                first = s.value.args[0].value
                if isinstance(first, cst.SimpleString) and first.evaluated_value in self.flags:
                    target = s
        elif isinstance(s, cst.Assign) and len(s.targets) == 1 and isinstance(s.targets[0].target, cst.Subscript):
            sub = s.targets[0].target
            if "environ" in cst.Module(body=[]).code_for_node(sub.value):
                el = sub.slice[0].slice if sub.slice else None
                if isinstance(el, cst.Index) and isinstance(el.value, cst.SimpleString) \
                        and el.value.evaluated_value in self.flags:
                    target = s
        if target is not None:
            self.n += 1
            return cst.RemoveFromParent()
        return upd

    def leave_IndentedBlock(self, orig, upd):
        if not upd.body:
            return upd.with_changes(body=[cst.SimpleStatementLine(body=[cst.Pass()])])
        return upd


def _registry_remove(flags: set[str], dry: bool) -> list[str]:
    reg = json.loads(REGISTRY.read_text())
    removed = sorted(f for f in flags if f in reg)
    if not dry and removed:
        for f in removed:
            reg.pop(f)
        REGISTRY.write_text(json.dumps(reg, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    return removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--flags", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    raw = pathlib.Path(args.flags[1:]).read_text() if args.flags.startswith("@") else args.flags
    flags = {f.strip() for f in re.split(r"[,\s]+", raw) if f.strip()}
    report: dict = {"removed_defs": {}, "test_lines_removed": 0, "registry_removed": [], "still_mentioned": {}}

    prod = _prod_files()
    changed = {p for p in _changed() if p in set(prod)}
    texts = {p: p.read_text() for p in prod}
    head_counts = _counts(_head(p) for p in changed) + _counts(t for p, t in texts.items() if p not in changed)

    for _round in range(6):
        cur = _counts(texts.values())
        any_removed = False
        for p in sorted(changed):
            tree = cst.parse_module(texts[p])
            names, flagconsts = _module_names(tree, flags)
            local = _counts([texts[p]])
            dead = set()
            for n in names | flagconsts:
                own = local[n]
                if cur[n] != own:          # referenced from another production file
                    continue
                if n in flagconsts and own == 1:
                    dead.add(n)
                elif own == 1 and head_counts[n] > cur[n]:
                    dead.add(n)
            if not dead:
                continue
            rm = _Remove(dead)
            new = tree.visit(rm).code
            if new != texts[p]:
                texts[p] = new
                report["removed_defs"].setdefault(str(p.relative_to(ROOT)), []).extend(rm.removed)
                any_removed = True
        if not any_removed:
            break
    if not args.dry_run:
        for p in changed:
            if texts[p] != p.read_text():
                p.write_text(texts[p])

    for p in _test_files():
        src = p.read_text()
        if not any(f in src for f in flags):
            continue
        t = _TestLines(flags)
        new = cst.parse_module(src).visit(t).code
        if t.n:
            report["test_lines_removed"] += t.n
            if not args.dry_run:
                p.write_text(new)

    final = "\n".join(texts.values())
    gone = {f for f in flags if not re.search(rf"\b{re.escape(f)}\b", final)}
    for f in sorted(flags - gone):
        hits = [str(p.relative_to(ROOT)) for p, t in texts.items() if re.search(rf"\b{re.escape(f)}\b", t)]
        report["still_mentioned"][f] = hits
    report["registry_removed"] = _registry_remove(gone, args.dry_run)
    json.dump(report, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
