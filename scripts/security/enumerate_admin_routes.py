#!/usr/bin/env python3
"""Enumerate every FastAPI route gated by verify_admin_token (or helpers that
call it) and emit JSON with tenant-scoping markers. Read-only; AST only."""
import ast
import json
import os
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else "services/agent"
GATES = {"verify_admin_token", "_require_admin"}
SUPER = {"verify_super_admin"}
METHODS = {"get", "post", "put", "patch", "delete", "api_route", "websocket"}
TENANT_RE = re.compile(r"get_tenant_id_from_session|require_project_in_tenant|_tenant_for|tenant_id|_assert_.*tenant|require_.*tenant|_session_tenant|get_session\(|request\.cookies|_caller_tenant|owned_by|_scope", re.I)


def names_in(node):
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
    return out


def depends_targets(node):
    t = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) in ("Depends", "Security") and n.args:
            a = n.args[0]
            t.add(getattr(a, "id", getattr(a, "attr", "?")))
    return t


rows = []
for dp, dns, fns in os.walk(ROOT):
    if "tests" in dp.split(os.sep) or "__pycache__" in dp:
        continue
    for fn in fns:
        if not fn.endswith(".py"):
            continue
        p = os.path.join(dp, fn)
        src = open(p, encoding="utf-8").read()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        lines = src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in METHODS):
                    continue
                path = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else "?"
                if dec.func.attr == "api_route":
                    ms = [k for k in dec.keywords if k.arg == "methods"]
                    method = ",".join(e.value for e in ms[0].value.elts) if ms else "GET"
                else:
                    method = dec.func.attr.upper()
                deps = depends_targets(dec) | depends_targets(node.args)
                body_calls = set()
                for n in ast.walk(node):
                    if isinstance(n, ast.Call):
                        nm = getattr(n.func, "id", getattr(n.func, "attr", None))
                        if nm in GATES | SUPER | {"_verify_owner"}:
                            body_calls.add(nm)
                gate = None
                if deps & SUPER or body_calls & SUPER:
                    gate = "verify_super_admin"
                elif deps & GATES:
                    gate = "verify_admin_token"
                elif body_calls & GATES:
                    gate = "verify_admin_token(body)"
                elif "_verify_owner" in deps | body_calls:
                    gate = "_verify_owner"
                if not gate:
                    continue
                body_src = "\n".join(lines[node.lineno - 1: node.end_lineno])
                markers = sorted(set(m.group(0) for m in TENANT_RE.finditer(body_src)))
                doc = (ast.get_docstring(node) or "").strip().splitlines()
                rows.append({
                    "file": os.path.relpath(p, ROOT), "line": dec.lineno, "method": method,
                    "path": path, "func": node.name, "gate": gate,
                    "tenant_markers": markers, "doc": doc[0][:140] if doc else "",
                    "body_lines": node.end_lineno - node.lineno + 1,
                })
rows.sort(key=lambda r: (r["file"], r["line"]))
json.dump(rows, sys.stdout, indent=1)
