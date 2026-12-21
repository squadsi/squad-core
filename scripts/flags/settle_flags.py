#!/usr/bin/env python3
"""settle_flags.py — retire rollout flags whose rollout is finished (squad-core flag cleanup).

A SETTLED flag is a kill switch / rollout toggle whose default branch is the only
one squad-core runs. This codemod removes the flag READ and keeps the winning
branch, so the code behaves exactly as it does today with the flag unset:

  1. fold    every read of a settled flag (os.getenv / os.environ.get /
             env_or_flag / a one-line helper(F)) becomes the read's own code
             default; the enclosing pure expression (.strip().lower(), "x in _OFF",
             "or ''", comparisons, not/and/or, one-assignment locals) is folded;
  2. inline  a module-level predicate whose body folded to "return <const>" is
             replaced by that constant at every call site (same module,
             from-import incl. aliases and function-local imports, module.attr);
  3. prune   "if <const>:" / ternaries / and-or with a constant are simplified,
             dead branches and statements after return/raise are removed.

Formatting and comments outside the touched nodes are preserved (libcst). Left for
the caller (scripts/flags/settle_cleanup.py + ruff): deleting predicate defs, flag
constants and imports that became unused.

    python scripts/flags/settle_flags.py --flags SQ_A,SQ_B [--dry-run]

Prints a JSON report: changed files, inlined predicates, and every read it could
NOT fold (needs a manual edit — the flag then stays until that is done).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

import libcst as cst
import libcst.matchers as m

_MISSING = object()
_SENT_PREFIX = "__SQFOLD_"     # folded constant = Name("__SQFOLD_<hex(json(value))>")
_STR_METHODS = {"strip", "lower", "upper", "lstrip", "rstrip", "casefold", "split", "startswith", "endswith"}
_BUILTINS = {"str": str, "int": int, "float": float, "bool": bool, "frozenset": frozenset,
             "set": frozenset, "tuple": tuple, "max": max, "min": min}


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    # prod modules may be named test_* (v2/test_policy.py, initiatives/test_guard.py): tests live under tests/
    return "tests/" in path or name == "conftest.py"


def _sent(val: Any) -> cst.Name:
    return cst.Name(_SENT_PREFIX + json.dumps(val).encode().hex())


def _is_sent(node) -> bool:
    return isinstance(node, cst.Name) and node.value.startswith(_SENT_PREFIX)


def _sent_val(node) -> Any:
    return json.loads(bytes.fromhex(node.value[len(_SENT_PREFIX):]).decode())


def _has_sent(node) -> bool:
    if _is_sent(node):
        return True
    if isinstance(node, (cst.Arg, cst.Element, cst.ComparisonTarget, cst.Attribute, cst.Call,
                         cst.BooleanOperation, cst.Comparison, cst.UnaryOperation, cst.Tuple, cst.Set, cst.List)):
        return any(_has_sent(c) for c in node.children)
    return False


class Unknown(Exception):
    pass


def _lit(node, consts: dict[str, Any]) -> Any:
    """Evaluate a pure literal expression; raise Unknown otherwise."""
    if _is_sent(node):
        return _sent_val(node)
    if isinstance(node, cst.SimpleString):
        return node.evaluated_value
    if isinstance(node, cst.ConcatenatedString):
        return _lit(node.left, consts) + _lit(node.right, consts)
    if isinstance(node, cst.Integer):
        return int(node.value.replace("_", ""), 0)
    if isinstance(node, cst.Float):
        return float(node.value.replace("_", ""))
    if isinstance(node, cst.Name):
        if node.value in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.value]
        if node.value in consts:
            return consts[node.value]
        raise Unknown(node.value)
    if isinstance(node, (cst.Tuple, cst.List, cst.Set)):
        vals = []
        for el in node.elements:
            if isinstance(el, cst.StarredElement):
                raise Unknown("star")
            vals.append(_lit(el.value, consts))
        return frozenset(vals) if isinstance(node, cst.Set) else tuple(vals)
    if isinstance(node, cst.UnaryOperation):
        if isinstance(node.operator, cst.Not):
            return not _lit(node.expression, consts)
        if isinstance(node.operator, cst.Minus):
            return -_lit(node.expression, consts)
        raise Unknown("unary")
    if isinstance(node, cst.BooleanOperation):
        left = _lit(node.left, consts)
        if isinstance(node.operator, cst.And):
            return left and _lit(node.right, consts)
        return left or _lit(node.right, consts)
    if isinstance(node, cst.Comparison):
        left = _lit(node.left, consts)
        for comp in node.comparisons:
            right = _lit(comp.comparator, consts)
            op = type(comp.operator).__name__
            fn = {"In": lambda a, b: a in b, "NotIn": lambda a, b: a not in b,
                  "Equal": lambda a, b: a == b, "NotEqual": lambda a, b: a != b,
                  "LessThan": lambda a, b: a < b, "GreaterThan": lambda a, b: a > b,
                  "LessThanEqual": lambda a, b: a <= b, "GreaterThanEqual": lambda a, b: a >= b,
                  "Is": lambda a, b: a is b, "IsNot": lambda a, b: a is not b}.get(op)
            if fn is None:
                raise Unknown("cmp")
            if not fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, cst.Call):
        f = node.func
        if any(a.keyword is not None or a.star for a in node.args):
            raise Unknown("kwargs")
        if isinstance(f, cst.Attribute) and f.attr.value in _STR_METHODS:
            base = _lit(f.value, consts)
            if not isinstance(base, str):
                raise Unknown("method on non-str")
            return getattr(base, f.attr.value)(*[_lit(a.value, consts) for a in node.args])
        if isinstance(f, cst.Name) and f.value in _BUILTINS and f.value not in consts:
            return _BUILTINS[f.value](*[_lit(a.value, consts) for a in node.args])
        raise Unknown("call")
    raise Unknown(type(node).__name__)


def _try(node, consts):
    try:
        val = _lit(node, consts)
    except (Unknown, TypeError, ValueError, AttributeError, IndexError):
        return _MISSING
    if isinstance(val, (bool, str, int, float)) or val is None:
        return val
    return _MISSING


def _real_node(val: Any) -> cst.BaseExpression:
    if isinstance(val, bool) or val is None:
        return cst.Name(repr(val))
    if isinstance(val, str):
        return cst.SimpleString(json.dumps(val, ensure_ascii=False))
    if isinstance(val, int):
        return cst.Integer(str(val)) if val >= 0 else cst.UnaryOperation(cst.Minus(), cst.Integer(str(-val)))
    return cst.Float(repr(val)) if val >= 0 else cst.UnaryOperation(cst.Minus(), cst.Float(repr(-val)))


def _module_consts(mod: cst.Module) -> dict[str, Any]:
    consts: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for stmt in mod.body:
        if isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                tgt = val = None
                if isinstance(small, cst.Assign) and len(small.targets) == 1:
                    tgt, val = small.targets[0].target, small.value
                elif isinstance(small, cst.AnnAssign) and small.value is not None:
                    tgt, val = small.target, small.value
                if isinstance(tgt, cst.Name):
                    counts[tgt.value] = counts.get(tgt.value, 0) + 1
                    try:
                        consts[tgt.value] = _lit(val, consts)
                    except (Unknown, TypeError, ValueError):
                        consts.pop(tgt.value, None)
    return {k: v for k, v in consts.items() if counts.get(k) == 1}


def _body_wo_doc(fn: cst.FunctionDef) -> list:
    body = list(fn.body.body) if isinstance(fn.body, cst.IndentedBlock) else []
    if body and m.matches(body[0], m.SimpleStatementLine(body=[m.Expr(value=m.SimpleString() | m.ConcatenatedString())])):
        body = body[1:]
    return body


def _helpers(mod: cst.Module) -> dict[str, tuple[str, cst.BaseExpression]]:
    """Module-level def h(p[, default=...]): [docstring] return <expr>."""
    out = {}
    for stmt in mod.body:
        if isinstance(stmt, cst.FunctionDef) and not stmt.decorators:
            ps = stmt.params
            if not ps.params or ps.kwonly_params or not isinstance(ps.star_arg, cst.MaybeSentinel):
                continue
            if any(p.default is None for p in ps.params[1:]):
                continue
            body = _body_wo_doc(stmt)
            if len(body) == 1 and m.matches(body[0], m.SimpleStatementLine(body=[m.Return()])):
                ret = body[0].body[0].value
                if ret is not None:
                    out[stmt.name.value] = ([p.name.value for p in ps.params], [p.default for p in ps.params], ret)
    return out


class _LoadOnly:
    """Name rewrites apply to loads only: keep attribute names, keywords, params."""

    def leave_Attribute(self, orig, upd):
        return upd.with_changes(attr=orig.attr)

    def leave_Arg(self, orig, upd):
        return upd.with_changes(keyword=orig.keyword) if orig.keyword is not None else upd

    def leave_Param(self, orig, upd):
        return upd.with_changes(name=orig.name)

    def leave_FunctionDef(self, orig, upd):
        return upd.with_changes(name=orig.name)

    def leave_ClassDef(self, orig, upd):
        return upd.with_changes(name=orig.name)

    def leave_ImportAlias(self, orig, upd):
        return orig


HELPERS: dict[tuple[str, str], tuple] = {}
# round 2 (helper patterns the first pass could not fold):
FLAGCONSTS: dict[tuple[str, str], str] = {}     # (module, NAME) -> flag, for mod.NAME / imported NAME
HELPER_KINDS: dict[tuple[str, str], str] = {}   # flag-keyed helper h(FLAG, ...) -> "bool" | "raw"
FORCED_PREDS: dict[tuple[str, str], Any] = {}   # predicate (module, fn) -> its settled return value
_OFF_VALUES = {"off", "0", "false", "no", "", "none", "disabled"}


def _returned(stmts) -> Any:
    """Value of "[imports...] return <const>" (optionally inside try:), else _MISSING."""
    for st in stmts:
        if isinstance(st, cst.SimpleStatementLine):
            for small in st.body:
                if isinstance(small, (cst.Import, cst.ImportFrom, cst.Pass)):
                    continue
                if isinstance(small, cst.Expr) and isinstance(small.value, (cst.SimpleString, cst.ConcatenatedString)):
                    continue
                if isinstance(small, cst.Return) and small.value is not None and _is_sent(small.value):
                    return _sent_val(small.value)
                return _MISSING
        elif isinstance(st, cst.Try):
            return _returned(st.body.body)
        else:
            return _MISSING
    return _MISSING


def _aliases(tree) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    names: dict[str, tuple[str, str]] = {}
    mods: dict[str, str] = {}

    class V(cst.CSTVisitor):
        def visit_ImportFrom(self, node):
            if node.module is None or node.relative or isinstance(node.names, cst.ImportStar):
                return
            src = _dotted(node.module)
            for al in node.names:
                nm = _dotted(al.name)
                local = al.asname.name.value if al.asname else nm
                names[local] = (src, nm)
                mods.setdefault(local, f"{src}.{nm}")

        def visit_Import(self, node):
            for al in node.names:
                full = _dotted(al.name)
                if al.asname:
                    mods[al.asname.name.value] = full
                elif "." not in full:
                    mods[full] = full

    tree.visit(V())
    # "from pkg import mod as m": m.f resolves through mods; names entry would shadow it
    return names, mods


def _collect_helpers(prod, root) -> dict[tuple[str, str], tuple]:
    """Functions whose FIRST parameter is used as a flag key in a read."""
    out = {}
    pat = re.compile(r"def\s+(\w+)\(\s*(\w+)")
    for p in prod:
        src = p.read_text()
        cands = [(fn, prm) for fn, prm in pat.findall(src)
                 if re.search(rf"(getenv|env_or_flag|_eof|\.get|is_on|_flag\w*|_on|enabled)\(\s*{prm}\b", src)]
        if not cands:
            continue
        try:
            mod = cst.parse_module(src)
        except cst.ParserSyntaxError:
            continue
        consts = _module_consts(mod)
        al, mods = _aliases(mod)
        modname = _modname(p, root)
        wanted = {fn for fn, _ in cands}
        for stmt in mod.body:
            if isinstance(stmt, cst.FunctionDef) and stmt.name.value in wanted and stmt.params.params                     and not stmt.decorators:
                out[(modname, stmt.name.value)] = (mod.code_for_node(stmt), consts, al, mods)
    return out


def _init_worker(helpers, flagconsts=None, kinds=None, preds=None):
    HELPERS.update(helpers)
    FLAGCONSTS.update(flagconsts or {})
    HELPER_KINDS.update(kinds or {})
    FORCED_PREDS.update(preds or {})


class _Subst(_LoadOnly, cst.CSTTransformer):
    def __init__(self, mapping: dict[str, cst.BaseExpression]):
        self.mapping = mapping

    def leave_Name(self, orig, upd):
        return self.mapping.get(upd.value, upd)


class _FoldMixin:
    consts: dict[str, Any]

    def _fold(self, upd):
        if not any(_has_sent(c) for c in upd.children if isinstance(c, cst.CSTNode)):
            return upd
        val = _try(upd, self.consts)
        return upd if val is _MISSING else _sent(val)

    def leave_UnaryOperation(self, orig, upd):
        return self._fold(upd)

    def leave_Comparison(self, orig, upd):
        return self._fold(upd)


# ── pass 1: fold reads ────────────────────────────────────────────────────

class Folder(_FoldMixin, cst.CSTTransformer):
    def __init__(self, flags, path, consts, flagconsts, helpers, report, forced=None,
                 modname="", aliases=None, modaliases=None, hdepth=0):
        self.flags, self.path = flags, path
        self.forced = forced or {}
        self.modname = modname
        self.aliases = aliases or {}          # local name -> (module, attr)
        self.modaliases = modaliases or {}    # local name -> module
        self.hdepth = hdepth
        self.consts, self.flagconsts, self.helpers = consts, flagconsts, helpers
        self.report = report
        self.depth = 0
        self.folded_returns: dict[str, Any] = {}

    def _flag_of(self, node) -> str | None:
        if isinstance(node, cst.SimpleString):
            v = node.evaluated_value
            return v if v in self.flags else None
        if isinstance(node, cst.Name) and node.value in self.flagconsts:
            return self.flagconsts[node.value]
        # cross-module constants: "from m import FLAG_X" / "m.FLAG_X" / "import a.b as m; m.FLAG_X"
        if isinstance(node, cst.Name) and node.value in self.aliases:
            src, nm = self.aliases[node.value]
            return FLAGCONSTS.get((src, nm))
        if isinstance(node, cst.Attribute) and isinstance(node.value, cst.Name):
            base = node.value.value
            mod = self.modaliases.get(base)
            if mod is None and base in self.aliases:
                mod = ".".join(x for x in self.aliases[base] if x)
            if mod is not None:
                return FLAGCONSTS.get((mod, node.attr.value))
        return None

    def _resolve(self, f) -> tuple[str, str] | None:
        """(module, function) a call target refers to, via local defs / imports / module aliases."""
        if isinstance(f, cst.Name):
            if f.value in self.aliases:
                return self.aliases[f.value]
            return (self.modname, f.value)
        if isinstance(f, cst.Attribute) and isinstance(f.value, cst.Name):
            base = self.aliases.get(f.value.value)
            if base is not None:
                return (".".join(x for x in base if x), f.attr.value)
            if f.value.value in self.modaliases:
                return (self.modaliases[f.value.value], f.attr.value)
        return None

    def _read(self, call: cst.Call):
        f = call.func
        fname = f.attr.value if isinstance(f, cst.Attribute) else (f.value if isinstance(f, cst.Name) else None)
        if not call.args or call.args[0].keyword is not None:
            return None, _MISSING
        flag = self._flag_of(call.args[0].value)
        if flag is None:
            return None, _MISSING
        pos = [a for a in call.args[1:] if a.keyword is None]
        kw = [a for a in call.args[1:] if a.keyword is not None and a.keyword.value == "default"]
        target = self._resolve(f)
        tmod, tfn = target if target else ("", "")
        flagsmod = tmod in ("flags", "flags.service")
        is_env = fname == "getenv" or (
            fname == "get" and isinstance(f, cst.Attribute) and isinstance(f.value, cst.Attribute)
            and f.value.attr.value == "environ") or (tmod == "os" and tfn == "getenv")
        is_eof = fname == "env_or_flag" or (flagsmod and tfn == "env_or_flag")
        is_db = (flagsmod and tfn in ("get", "is_on")) or (
            isinstance(f, cst.Attribute) and fname in ("get", "is_on") and isinstance(f.value, cst.Name)
            and "flag" in f.value.value.lower()) or (isinstance(f, cst.Name) and fname == "is_on")
        if flag in self.forced and self.forced[flag] is None:
            pass        # forced "None" = the variable is unset: fall through to the read's own default
        elif flag in self.forced and (is_env or is_eof or is_db):
            v = self.forced[flag]
            if is_db and (tfn == "is_on" or fname == "is_on"):
                return flag, str(v).strip().lower() in ("true", "1", "yes", "on")
            return flag, (v.lower() if is_eof and isinstance(v, str) else v)
        if is_env:
            if not pos and not kw:
                return flag, None
            return flag, _try((pos or kw)[0].value, self.consts)
        if is_eof:
            if not (pos or kw):
                return flag, _MISSING
            return flag, _try((pos or kw)[0].value, self.consts)
        if is_db:
            if kw:
                return flag, _try(kw[0].value, self.consts)
            return flag, (False if (tfn == "is_on" or fname == "is_on") else None)
        if target is not None and target in HELPER_KINDS:
            if HELPER_KINDS[target] == "arg1":       # h(FLAG, <default>, ...) with the variable unset -> <default>
                if flag in self.forced and self.forced[flag] is None and len(call.args) > 1 \
                        and call.args[1].keyword is None:
                    return flag, _try(call.args[1].value, self.consts)
                return flag, _MISSING
            if flag not in self.forced or self.forced[flag] is None:
                return flag, _MISSING
            v = self.forced[flag]
            if HELPER_KINDS[target] == "bool":
                return flag, str(v).strip().lower() not in _OFF_VALUES
            return flag, v
        if target is not None and target in HELPERS and self.hdepth < 4:
            return flag, self._specialize(target, call)
        return flag, _MISSING

    def _specialize(self, target, call: cst.Call):
        code, consts, aliases, modaliases = HELPERS[target]
        fn = cst.parse_module(code).body[0]
        params = list(fn.params.params)
        mapping: dict[str, cst.BaseExpression] = {}
        pos = [a for a in call.args if a.keyword is None]
        kws = {a.keyword.value: a.value for a in call.args if a.keyword is not None}
        if len(pos) > len(params) or any(a.star for a in call.args):
            return _MISSING
        flagname = self._flag_of(call.args[0].value)
        for i, prm in enumerate(params):
            val = pos[i].value if i < len(pos) else kws.get(prm.name.value, prm.default)
            if i == 0:
                mapping[prm.name.value] = cst.SimpleString(json.dumps(flagname))
            elif val is not None and _try(val, self.consts) is not _MISSING:
                mapping[prm.name.value] = _real_node(_try(val, self.consts))
        body = fn.body.visit(_Subst(mapping))
        sub = Folder(self.flags, self.path, dict(consts), {}, {}, None, self.forced,
                     modname=target[0], aliases=aliases, modaliases=modaliases, hdepth=self.hdepth + 1)
        wrapped = fn.with_changes(body=body, params=fn.params.with_changes(params=[]))
        out = cst.Module(body=[wrapped]).visit(sub).visit(Inliner({}, {}, set()))
        return _returned(out.body[0].body.body if out.body else [])

    def visit_FunctionDef(self, node):
        self.depth += 1

    def leave_Call(self, orig, upd):
        flag, val = self._read(upd)
        if flag is None:
            return self._fold(upd)
        if val is _MISSING:
            if self.report is not None:
                self.report["unfolded"].setdefault(flag, []).append(
                    f"{self.path}: {cst.Module(body=[]).code_for_node(upd)[:140]}")
            return upd
        if self.report is not None:
            self.report["folded"].setdefault(flag, []).append(self.path)
        return _sent(val)

    def leave_BooleanOperation(self, orig, upd):
        return self._fold(upd)

    def leave_FunctionDef(self, orig, upd):
        self.depth -= 1
        upd = _propagate_locals(upd, self)
        if self.depth == 0 and (self.modname, upd.name.value) in FORCED_PREDS:
            self.folded_returns[upd.name.value] = FORCED_PREDS[(self.modname, upd.name.value)]
            return upd
        body = _body_wo_doc(upd)
        if (self.depth == 0 and len(body) == 1 and m.matches(body[0], m.SimpleStatementLine(body=[m.Return()]))
                and body[0].body[0].value is not None and _is_sent(body[0].body[0].value)):
            self.folded_returns[upd.name.value] = _sent_val(body[0].body[0].value)
        return upd


def _propagate_locals(fn: cst.FunctionDef, folder: Folder) -> cst.FunctionDef:
    """v = <folded const> → substitute uses when every binding of v in the function is a
    plain assignment of that same constant (e.g. try: v = <read>  except: v = "")."""
    binds: dict[str, list] = {}

    class _Count(cst.CSTVisitor):
        def visit_Assign(self, node):
            simple = len(node.targets) == 1 and isinstance(node.targets[0].target, cst.Name)
            for t in node.targets:
                for n in _names(t.target):
                    binds.setdefault(n, []).append(node.value if simple else None)

        def _other(self, target):
            for n in _names(target):
                binds.setdefault(n, []).append(None)

        def visit_AugAssign(self, node):
            self._other(node.target)

        def visit_AnnAssign(self, node):
            self._other(node.target)

        def visit_For(self, node):
            self._other(node.target)

        def visit_CompFor(self, node):
            self._other(node.target)

        def visit_NamedExpr(self, node):
            self._other(node.target)

        def visit_Global(self, node):
            for n in node.names:
                binds.setdefault(n.name.value, []).append(None)

        def visit_Nonlocal(self, node):
            for n in node.names:
                binds.setdefault(n.name.value, []).append(None)

        def visit_Param(self, node):
            binds.setdefault(node.name.value, []).append(None)

        def visit_AsName(self, node):
            self._other(node.name)

        def visit_ExceptHandler(self, node):
            if node.name is not None:
                self._other(node.name.name)

    fn.visit(_Count())
    cands: dict[str, Any] = {}
    for name, vals in binds.items():
        if not vals or any(v is None for v in vals) or not any(_is_sent(v) for v in vals):
            continue
        evals = [_try(v, folder.consts) for v in vals]
        if any(e is _MISSING for e in evals) or any(e != evals[0] or type(e) is not type(evals[0]) for e in evals):
            continue
        cands[name] = evals[0]
    if not cands or not isinstance(fn.body, cst.IndentedBlock):
        return fn

    class _Repl(_LoadOnly, _FoldMixin, cst.CSTTransformer):
        consts = folder.consts

        def leave_SimpleStatementLine(self, orig, upd):
            if len(upd.body) == 1 and isinstance(upd.body[0], cst.Assign) and len(upd.body[0].targets) == 1:
                t = upd.body[0].targets[0].target
                if isinstance(t, cst.Name) and (t.value in cands or t.value.startswith(_SENT_PREFIX)):
                    return cst.RemoveFromParent()
            return upd

        def leave_Name(self, orig, upd):
            return _sent(cands[upd.value]) if upd.value in cands else upd

        def leave_Call(self, orig, upd):
            return self._fold(upd)

        def leave_BooleanOperation(self, orig, upd):
            return self._fold(upd)

        def leave_IndentedBlock(self, orig, upd):
            if not upd.body:
                return upd.with_changes(body=[cst.SimpleStatementLine(body=[cst.Pass()])])
            return upd

    return fn.with_changes(body=fn.body.visit(_Repl()))


def _names(node) -> list[str]:
    if isinstance(node, cst.Name):
        return [node.value]
    if isinstance(node, (cst.Tuple, cst.List)):
        out = []
        for el in node.elements:
            out += _names(el.value)
        return out
    return []


# ── pass 2/3: inline predicates + prune ───────────────────────────────────

class Inliner(_FoldMixin, cst.CSTTransformer):
    def __init__(self, local: dict[str, Any], attr: dict[tuple[str, str], Any], defs_here: set[str]):
        self.local, self.attr = local, attr
        self.defs_here = defs_here
        self.consts = {}

    @staticmethod
    def _simple_args(call: cst.Call) -> bool:
        def ok(e):
            return isinstance(e, (cst.Name, cst.SimpleString, cst.Integer, cst.Float)) or (
                isinstance(e, cst.Attribute) and ok(e.value))
        return all(ok(a.value) and not a.star for a in call.args)

    def leave_Call(self, orig, upd):
        f = upd.func
        val = _MISSING
        if isinstance(f, cst.Name) and f.value in self.local:
            val = self.local[f.value]
        elif (isinstance(f, cst.Attribute) and isinstance(f.value, cst.Name)
              and (f.value.value, f.attr.value) in self.attr):
            val = self.attr[(f.value.value, f.attr.value)]
        forced = _MISSING
        if isinstance(f, cst.Name):
            forced = f.value
        elif isinstance(f, cst.Attribute):
            forced = f.attr.value
        if val is not _MISSING and (self._simple_args(upd) or forced in _FORCED_NAMES()):
            return _sent(val)
        return self._fold(upd)

    def leave_BooleanOperation(self, orig, upd):
        folded = self._fold(upd)
        if folded is not upd:
            return folded
        # (X and <truthy>) and Y  ≡  X and Y ;  (X or <falsy>) or Y  ≡  X or Y
        lft = upd.left
        if (isinstance(lft, cst.BooleanOperation) and type(lft.operator) is type(upd.operator)
                and not lft.lpar and _is_sent(lft.right)):
            rv = _sent_val(lft.right)
            if (isinstance(upd.operator, cst.And) and rv) or (isinstance(upd.operator, cst.Or) and not rv):
                upd = upd.with_changes(left=lft.left)
        if _is_sent(upd.left):          # constant on the LEFT: semantics-preserving
            lv = _sent_val(upd.left)
            if isinstance(upd.operator, cst.And):
                return _strip(upd.right) if lv else upd.left
            return upd.left if lv else _strip(upd.right)
        return upd

    def _bool_ctx(self, test):
        """Simplify a test evaluated only for truthiness."""
        while isinstance(test, cst.BooleanOperation) and _is_sent(test.right):
            rv = _sent_val(test.right)
            if (isinstance(test.operator, cst.And) and rv) or (isinstance(test.operator, cst.Or) and not rv):
                test = _strip(test.left)
            elif isinstance(test.operator, cst.And) and not rv and _pure(test.left):
                test = _sent(False)
            elif isinstance(test.operator, cst.Or) and rv and _pure(test.left):
                test = _sent(True)
            else:
                break
        if isinstance(test, cst.UnaryOperation) and isinstance(test.operator, cst.Not):
            inner = self._bool_ctx(test.expression)
            if _is_sent(inner):
                return _sent(not _sent_val(inner))
            if inner is not test.expression:
                needs = isinstance(inner, (cst.BooleanOperation, cst.Comparison))
                inner = inner.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()]) if needs and not getattr(inner, "lpar", None) else inner
                test = test.with_changes(expression=inner)
        return test

    def leave_UnaryOperation(self, orig, upd):
        folded = self._fold(upd)
        if folded is not upd:
            return folded
        if isinstance(upd.operator, cst.Not):
            new = self._bool_ctx(upd)
            return new
        return upd

    def leave_IfExp(self, orig, upd):
        test = self._bool_ctx(upd.test)
        if _is_sent(test):
            return _strip(upd.body if _sent_val(test) else upd.orelse)
        return upd.with_changes(test=test) if test is not upd.test else upd

    def leave_While(self, orig, upd):
        test = self._bool_ctx(upd.test)
        return upd.with_changes(test=test) if test is not upd.test and not _is_sent(test) else upd

    def leave_Assert(self, orig, upd):
        test = self._bool_ctx(upd.test)
        if _is_sent(test) and _sent_val(test):
            return cst.RemoveFromParent()
        return upd.with_changes(test=test) if test is not upd.test and not _is_sent(test) else upd

    def visit_If(self, node):
        if isinstance(node.orelse, cst.If):      # an elif: its parent only accepts If / Else / None
            if not hasattr(self, "_elifs"):
                self._elifs = set()
            self._elifs.add(id(node.orelse))

    def leave_If(self, orig, upd):
        if isinstance(upd.orelse, cst.Else) and isinstance(upd.orelse.body, cst.IndentedBlock) and all(
                isinstance(st, cst.SimpleStatementLine) and all(isinstance(x, cst.Pass) for x in st.body)
                for st in upd.orelse.body.body):
            upd = upd.with_changes(orelse=None)          # "else: pass" left by a folded elif
        is_elif = id(orig) in getattr(self, "_elifs", set())
        test = self._bool_ctx(upd.test)
        if test is not upd.test:
            upd = upd.with_changes(test=test)
        if not _is_sent(test):
            return upd
        if _sent_val(test):
            if is_elif:
                return cst.Else(body=upd.body)
            return cst.FlattenSentinel(list(upd.body.body)) if isinstance(upd.body, cst.IndentedBlock) else upd
        if upd.orelse is None:
            if is_elif:
                return cst.Else(body=cst.IndentedBlock(body=[cst.SimpleStatementLine(body=[cst.Pass()])]))
            return cst.RemoveFromParent()
        if isinstance(upd.orelse, cst.Else):
            if is_elif:
                return upd.orelse
            return cst.FlattenSentinel(list(upd.orelse.body.body))
        return upd.orelse

    def leave_Try(self, orig, upd):
        body = list(upd.body.body)
        if (len(body) == 1 and isinstance(body[0], cst.SimpleStatementLine) and len(body[0].body) == 1
                and isinstance(body[0].body[0], cst.Return) and body[0].body[0].value is not None
                and (isinstance(body[0].body[0].value, (cst.SimpleString, cst.Integer, cst.Float))
                     or _is_sent(body[0].body[0].value)
                     or (isinstance(body[0].body[0].value, cst.Name) and body[0].body[0].value.value in ("True", "False", "None")))
                and upd.orelse is None and upd.finalbody is None):
            return cst.FlattenSentinel(body)      # "try: return 400 / except ...: return 400" -> "return 400"
        only_pass = all(isinstance(st, cst.SimpleStatementLine) and all(isinstance(x, cst.Pass) for x in st.body)
                        for st in upd.body.body)
        if not only_pass:
            return upd
        keep = []
        if upd.orelse is not None:
            keep += list(upd.orelse.body.body)
        if upd.finalbody is not None:
            keep += list(upd.finalbody.body.body)
        return cst.FlattenSentinel(keep) if keep else cst.RemoveFromParent()

    def leave_IndentedBlock(self, orig, upd):
        body = _truncate(list(upd.body))
        return upd.with_changes(body=body or [cst.SimpleStatementLine(body=[cst.Pass()])])

    def leave_Module(self, orig, upd):
        return upd.with_changes(body=_truncate(list(upd.body)))


def _FORCED_NAMES() -> set[str]:
    return {fn for _m, fn in FORCED_PREDS}


def _pure(node) -> bool:
    """No calls / awaits inside — safe to drop its evaluation."""
    found = []

    class V(cst.CSTVisitor):
        def visit_Call(self, n):
            found.append(n)

        def visit_Await(self, n):
            found.append(n)

        def visit_NamedExpr(self, n):
            found.append(n)

    node.visit(V())
    return not found


def _strip(node):
    # implicit concatenation across lines needs its parentheses
    if isinstance(node, cst.ConcatenatedString):
        return node if node.lpar else node.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
    if hasattr(node, "lpar") and "\n" in cst.Module(body=[]).code_for_node(node):
        # a multi-line expression needs its parentheses (an "if a\n and b:" is a SyntaxError)
        return node if node.lpar else node.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
    return node.with_changes(lpar=[], rpar=[]) if getattr(node, "lpar", None) else node


def _terminal(stmt) -> bool:
    return isinstance(stmt, cst.SimpleStatementLine) and any(
        isinstance(s, (cst.Return, cst.Raise, cst.Continue, cst.Break)) for s in stmt.body)


def _truncate(body: list) -> list:
    for i, s in enumerate(body):
        if _terminal(s):
            return body[: i + 1]
    return body


class Finalize(cst.CSTTransformer):
    """Sentinels → literals. Inside an f-string replacement field a str literal uses the
    other quote style (a same-quote literal there is a SyntaxError before Python 3.12)."""

    def __init__(self):
        self.in_fstring = 0

    def visit_FormattedStringExpression(self, node):
        self.in_fstring += 1

    def leave_FormattedStringExpression(self, orig, upd):
        self.in_fstring -= 1
        return upd

    def leave_Name(self, orig, upd):
        if not _is_sent(upd):
            return upd
        val = _sent_val(upd)
        if self.in_fstring and isinstance(val, str) and "'" not in val:
            return cst.SimpleString(repr(val) if not repr(val).startswith('"') else "'" + val + "'")
        return _real_node(val)


# ── driver ────────────────────────────────────────────────────────────────

def _flag_consts(mod: cst.Module, flags: set[str]) -> dict[str, str]:
    out = {}
    for stmt in mod.body:
        if isinstance(stmt, cst.SimpleStatementLine) and len(stmt.body) == 1:
            s = stmt.body[0]
            tgt = val = None
            if isinstance(s, cst.Assign) and len(s.targets) == 1:
                tgt, val = s.targets[0].target, s.value
            elif isinstance(s, cst.AnnAssign):
                tgt, val = s.target, s.value
            if isinstance(tgt, cst.Name) and isinstance(val, cst.SimpleString) and val.evaluated_value in flags:
                out[tgt.value] = val.evaluated_value
    return out


def _modname(path: pathlib.Path, root: pathlib.Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(tree):
    out = []

    class V(cst.CSTVisitor):
        def visit_Import(self, node):
            out.append(node)

        def visit_ImportFrom(self, node):
            out.append(node)

    tree.visit(V())
    return out


def _dotted(node) -> str:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return f"{_dotted(node.value)}.{node.attr.value}"
    return ""


def _pass1(args):
    p, root, flags, forced = args
    src = p.read_text()
    flag_re = re.compile(r"\b(" + "|".join(re.escape(f) for f in sorted(flags)) + r")\b")
    if not flag_re.search(src) and not any(m == _modname(p, root) for m, _fn in FORCED_PREDS) \
            and not any(fn in src for _m, fn in HELPER_KINDS) and not any(n in src for _m, n in FLAGCONSTS):
        return None
    report: dict[str, Any] = {"folded": {}, "unfolded": {}}
    mod = cst.parse_module(src)
    consts = _module_consts(mod)
    fc = _flag_consts(mod, flags)
    for k in fc:
        consts.pop(k, None)
    al, mods = _aliases(mod)
    folder = Folder(flags, str(p.relative_to(root)), consts, fc, _helpers(mod), report, forced,
                    modname=_modname(p, root), aliases=al, modaliases=mods)
    new = mod.visit(folder)
    return p, src, new.code, folder.folded_returns, report


def _pass2(args):
    p, root, src, code, preds = args
    modname = _modname(p, root)
    tree = cst.parse_module(code)
    local: dict[str, Any] = dict(preds.get(modname, {}))
    attr: dict[tuple[str, str], Any] = {}
    for node in _imports(tree):
        if isinstance(node, cst.ImportFrom) and node.module is not None and not node.relative \
                and not isinstance(node.names, cst.ImportStar):
            src_mod = _dotted(node.module)
            for alias in node.names:
                nm = alias.name.value if isinstance(alias.name, cst.Name) else None
                if nm is None:
                    continue
                asname = alias.asname.name.value if alias.asname else nm
                if nm in preds.get(src_mod, {}):
                    local[asname] = preds[src_mod][nm]
                for fn, v in preds.get(f"{src_mod}.{nm}", {}).items():
                    attr[(asname, fn)] = v
        elif isinstance(node, cst.Import):
            for alias in node.names:
                full = _dotted(alias.name)
                if full in preds:
                    key = alias.asname.name.value if alias.asname else full
                    if "." not in key:
                        for fn, v in preds[full].items():
                            attr[(key, fn)] = v
    if local or attr or _SENT_PREFIX in code:
        tree = tree.visit(Inliner(local, attr, set(preds.get(modname, {}))))
    out = tree.visit(Finalize()).code
    return p, src, out


def _global_flagconsts(prod, root, flags) -> dict[tuple[str, str], str]:
    out = {}
    for p in prod:
        src = p.read_text()
        if not any(f in src for f in flags):
            continue
        try:
            mod = cst.parse_module(src)
        except cst.ParserSyntaxError:
            continue
        for name, flag in _flag_consts(mod, flags).items():
            out[(_modname(p, root), name)] = flag
    return out


def run(flags: set[str], root: pathlib.Path, dry_run: bool = False, jobs: int = 3,
        forced: dict[str, str] | None = None, kinds: dict | None = None, preds_forced: dict | None = None) -> dict:
    from multiprocessing import Pool
    files = [p for p in sorted(root.rglob("*.py")) if "/." not in str(p) and "__pycache__" not in str(p)]
    prod = [p for p in files if not _is_test(str(p.relative_to(root)))]
    report: dict[str, Any] = {"folded": {}, "unfolded": {}}
    stage: dict[pathlib.Path, tuple[str, str]] = {}
    preds: dict[str, dict[str, Any]] = {}
    helpers = _collect_helpers(prod, root)
    flagconsts = _global_flagconsts(prod, root, flags)
    _init_worker({}, flagconsts, kinds, preds_forced)
    with Pool(jobs, initializer=_init_worker, initargs=(helpers, flagconsts, kinds or {}, preds_forced or {})) as pool:
        for res in pool.imap_unordered(_pass1, [(p, root, flags, forced or {}) for p in prod], chunksize=8):
            if res is None:
                continue
            p, src, code, fr, rep = res
            stage[p] = (src, code)
            if fr:
                preds[_modname(p, root)] = fr
            for k in ("folded", "unfolded"):
                for f, v in rep[k].items():
                    report[k].setdefault(f, []).extend(v)
        # files that may call an inlined predicate: they mention its module's last name
        mod_tails = {mn.rsplit(".", 1)[-1] for mn in preds}
        tail_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(mod_tails)) + r")\b") if mod_tails else None
        work = []
        for p in prod:
            if p in stage:
                work.append((p, root, stage[p][0], stage[p][1], preds))
            elif tail_re is not None:
                src = p.read_text()
                if tail_re.search(src):
                    work.append((p, root, src, src, preds))
        changed = []
        for p, src, out in pool.imap_unordered(_pass2, work, chunksize=4):
            if out != src:
                changed.append(str(p.relative_to(root)))
                if not dry_run:
                    p.write_text(out)
    return {
        "changed_files": sorted(changed),
        "predicates": {k: {fn: repr(v) for fn, v in d.items()} for k, d in preds.items()},
        "unfolded": report["unfolded"],
        "folded_count": {f: len(v) for f, v in report["folded"].items()},
    }


class _LitToSent(cst.CSTTransformer):
    def leave_Name(self, orig, upd):
        return _sent(upd.value == "True") if upd.value in ("True", "False") else upd


def polish(paths: list[pathlib.Path]) -> list[str]:
    """Re-run the constant pruning over files with literal True/False (after an inline pass)."""
    changed = []
    for p in paths:
        src = p.read_text()
        if "True" not in src and "False" not in src:
            continue
        tree = cst.parse_module(src).visit(_LitToSent()).visit(Inliner({}, {}, set())).visit(Finalize())
        if tree.code != src:
            p.write_text(tree.code)
            changed.append(str(p))
    return changed


def _added_lines(path: pathlib.Path) -> set[str]:
    import subprocess
    out = subprocess.run(["git", "diff", "-U0", "HEAD", "--", str(path)], capture_output=True, text=True,
                         cwd=path.parent).stdout
    return {ln[1:].strip() for ln in out.splitlines() if ln.startswith("+") and not ln.startswith("+++")}


class _LitLocalsToSent(cst.CSTTransformer):
    """x = <literal> (a line the fold itself produced) -> x = <sentinel>, so _propagate_locals can fold it."""

    def __init__(self, module: cst.Module, added: set[str]):
        self.module, self.added = module, added

    def leave_Assign(self, orig, upd):
        if (len(upd.targets) == 1 and isinstance(upd.targets[0].target, cst.Name)
                and isinstance(upd.value, (cst.SimpleString, cst.Name, cst.Integer))
                and self.module.code_for_node(orig).strip() in self.added):
            val = _try(upd.value, {})
            if val is not _MISSING and not isinstance(val, frozenset):
                return upd.with_changes(value=_sent(val))
        return upd


def polish_locals(paths: list[pathlib.Path]) -> list[str]:
    """After a settle pass: a local the fold set to a constant (m = "shadow"; if m == "off": ...)
    is propagated into its uses and the dead branches are pruned (only lines the diff added)."""
    changed = []
    for p in paths:
        src = p.read_text()
        added = {a for a in _added_lines(p) if re.match(r"^[a-z_][a-z0-9_]* = ", a)}
        if not added:
            continue
        mod = cst.parse_module(src)
        tree = mod.visit(_LitLocalsToSent(mod, added))
        folder = Folder(set(), str(p), {}, {}, {}, None)

        class _Fns(cst.CSTTransformer):
            def leave_FunctionDef(self, orig, upd):
                return _propagate_locals(upd, folder)
        tree = tree.visit(_Fns()).visit(Inliner({}, {}, set())).visit(Finalize())
        if tree.code != src:
            p.write_text(tree.code)
            changed.append(str(p))
    return changed


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--polish-locals":
        print("\n".join(polish_locals([pathlib.Path(x).resolve() for x in sys.argv[2:]])))
        return 0
    if len(sys.argv) > 1 and sys.argv[1] == "--polish":
        print("\n".join(polish([pathlib.Path(x) for x in sys.argv[2:]])))
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument("--flags", required=True, help="comma-separated, or @file with one flag per line")
    ap.add_argument("--root", default="services/agent")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--helpers", default="", help="@file: lines 'module:function=bool|raw' — flag-keyed helpers "
                    "h(FLAG, ...) folded to the flag's settled value (bool = not an off value)")
    ap.add_argument("--preds", default="", help="@file: lines 'module:function=<json>' — predicates whose body "
                    "cannot be folded (try/except, tenant lookups, mode tables) settled to that return value")
    args = ap.parse_args()

    def _spec_file(arg):
        if not arg:
            return []
        txt = pathlib.Path(arg[1:]).read_text() if arg.startswith("@") else arg.replace(",", "\n")
        return [ln.split("#", 1)[0].strip() for ln in txt.splitlines() if ln.split("#", 1)[0].strip()]
    kinds = {}
    for ln in _spec_file(args.helpers):
        key, kind = ln.split("=", 1)
        mod, fn = key.split(":", 1)
        kinds[(mod, fn)] = kind.strip()
    preds_forced = {}
    for ln in _spec_file(args.preds):
        key, val = ln.split("=", 1)
        mod, fn = key.split(":", 1)
        preds_forced[(mod, fn)] = json.loads(val)
    raw = pathlib.Path(args.flags[1:]).read_text() if args.flags.startswith("@") else args.flags
    specs = [f.strip() for f in re.split(r"[,\s]+", raw) if f.strip()]
    # "SQ_X" = settle on the code default; "SQ_X=off" = settle on that value (hosted-only
    # branches: the core never runs them, whatever the default says).
    forced = {s.split("=", 1)[0]: (None if s.split("=", 1)[1] == "None" else s.split("=", 1)[1])
              for s in specs if "=" in s}
    flags = {s.split("=", 1)[0] for s in specs}
    json.dump(run(flags, pathlib.Path(args.root).resolve(), args.dry_run, args.jobs, forced, kinds, preds_forced),
              sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
