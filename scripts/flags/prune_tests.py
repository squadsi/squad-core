#!/usr/bin/env python3
"""prune_tests.py — delete test functions by pytest node id (legacy-branch tests of retired flags).

    python scripts/flags/prune_tests.py services/agent  < nodeids.txt

Each line: tests/test_x.py::test_name[param] or tests/test_x.py::TestCls::test_name.
The whole function is removed (all its parametrizations); an emptied class gets "pass".
"""
from __future__ import annotations

import collections
import pathlib
import sys

import libcst as cst


class _Drop(cst.CSTTransformer):
    def __init__(self, targets: set[tuple[str, ...]]):
        self.targets = targets
        self.stack: list[str] = []
        self.removed: list[str] = []

    def visit_ClassDef(self, node):
        self.stack.append(node.name.value)

    def leave_ClassDef(self, orig, upd):
        self.stack.pop()
        if (upd.name.value,) in self.targets and not self.stack:
            self.removed.append(upd.name.value)
            return cst.RemoveFromParent()
        body = [s for s in upd.body.body]
        if not body:
            return upd.with_changes(body=upd.body.with_changes(body=[cst.SimpleStatementLine([cst.Pass()])]))
        return upd

    def visit_FunctionDef(self, node):
        self.stack.append(node.name.value)
        return False

    def leave_FunctionDef(self, orig, upd):
        key = tuple(self.stack)
        self.stack.pop()
        if key in self.targets:
            self.removed.append("::".join(key))
            return cst.RemoveFromParent()
        return upd


class _DropNames(cst.CSTTransformer):
    """Remove retired names from imports and every test function that uses them."""

    def __init__(self, names: set[str]):
        self.names = names
        self.removed: list[str] = []

    def leave_ImportFrom(self, orig, upd):
        if isinstance(upd.names, cst.ImportStar):
            return upd
        keep = [a for a in upd.names if not (isinstance(a.name, cst.Name) and
                                             (a.asname.name.value if a.asname else a.name.value) in self.names
                                             or (isinstance(a.name, cst.Name) and a.name.value in self.names))]
        if not keep:
            return cst.RemoveFromParent()
        if len(keep) != len(upd.names):
            keep[-1] = keep[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
            return upd.with_changes(names=keep)
        return upd

    def leave_SimpleStatementLine(self, orig, upd):
        if not upd.body:
            return cst.RemoveFromParent()
        return upd

    def leave_FunctionDef(self, orig, upd):
        code = cst.Module(body=[]).code_for_node(upd)
        import re
        if any(re.search(rf"\b{re.escape(n)}\b", code) for n in self.names):
            self.removed.append(upd.name.value)
            return cst.RemoveFromParent()
        return upd


def drop_names(path: pathlib.Path, names: set[str]) -> list[str]:
    tree = cst.parse_module(path.read_text())
    d = _DropNames(names)
    path.write_text(tree.visit(d).code)
    return d.removed


def main() -> int:
    if sys.argv[1] == "--names":       # --names FILE name1,name2
        print(drop_names(pathlib.Path(sys.argv[2]), set(sys.argv[3].split(","))))
        return 0
    root = pathlib.Path(sys.argv[1])
    by_file: dict[str, set[tuple[str, ...]]] = collections.defaultdict(set)
    for line in sys.stdin:
        line = line.strip()
        if "::" not in line:
            continue
        path, *parts = line.split("::")
        parts[-1] = parts[-1].split("[", 1)[0]
        by_file[path].add(tuple(parts))
    total = 0
    for path, targets in sorted(by_file.items()):
        p = root / path
        tree = cst.parse_module(p.read_text())
        d = _Drop(targets)
        new = tree.visit(d)
        p.write_text(new.code)
        total += len(d.removed)
        missing = {"::".join(t) for t in targets} - set(d.removed)
        print(f"{path}: removed {len(d.removed)}" + (f"  NOT FOUND: {sorted(missing)}" if missing else ""))
    print(f"total removed: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
