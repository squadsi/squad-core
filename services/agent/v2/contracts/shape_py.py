"""Python response / request shape extraction (contract-engine P2).

Producer side (the route handler of a resolved producer fact):
  * FastAPI / Flask decorated handlers, Django `path(..., view)` → view function /
    class method / ViewSet action;
  * response: dict / list literals, Response / JsonResponse / JSONResponse /
    jsonify wrappers, api_response(success=, data=)-style helpers (resolved
    when defined in the repo, by name + kwargs otherwise), serializer
    `.data` with many=True, querysets, FastAPI response_model / return
    annotation (list[X] vs a Pydantic model);
  * request: Pydantic body models, DRF serializers (data=request.data),
    request.data["x"] reads.
Consumer side (the HTTP call of a resolved consumer fact):
  * what the code EXPECTS back: isinstance(payload, list|dict), payload["k"],
    payload.get("k"), iteration - followed one hop into a helper the payload
    is passed to and into the callers of a function that returns it;
  * what it SENDS: json= / data= dict literal (+ later item assignments);
  * which BASE URL it uses (settings attribute / env var / constructor arg).

Everything unresolvable returns None (UNKNOWN). Pure, never raises.
"""
from __future__ import annotations

import ast
import re

from observability.logging import get_logger

from .shape_model import RequestShape, ResponseShape, real

_log = get_logger("squadcode.contracts.shape_py")

_RESP_WRAPPERS = {"Response", "JsonResponse", "JSONResponse", "ORJSONResponse",
                  "UJSONResponse", "jsonify", "make_response"}
_HELPER_RE = re.compile(r"(response|envelope|respond|reply|success)", re.I)
_LISTY = {"list", "sorted", "tuple"}
_QS = {"all", "filter", "exclude", "values", "values_list", "order_by", "distinct",
       "select_related", "prefetch_related", "annotate"}
_VIEWSET = {"GET": ("list", "retrieve"), "POST": ("create",), "PUT": ("update",),
            "PATCH": ("partial_update",), "DELETE": ("destroy",)}
_PY_TYPES = {"str": "string", "int": "number", "float": "number", "Decimal": "number",
             "bool": "boolean", "list": "array", "List": "array", "dict": "object",
             "Dict": "object", "EmailStr": "string", "UUID": "string", "datetime": "string"}
_DRF_TYPES = {"CharField": "string", "EmailField": "string", "URLField": "string",
              "SlugField": "string", "UUIDField": "string", "DateTimeField": "string",
              "DateField": "string", "IntegerField": "number", "FloatField": "number",
              "DecimalField": "number", "BooleanField": "boolean", "ListField": "array",
              "DictField": "object", "JSONField": "object"}
_MAX = 6


class _Mod:
    __slots__ = ("path", "tree", "parents")

    def __init__(self, path: str, tree):
        self.path, self.tree = path, tree
        self.parents = {}
        for n in ast.walk(tree):
            for c in ast.iter_child_nodes(n):
                self.parents[c] = n


def parse_all(texts: dict) -> list:
    out = []
    for p, t in (texts or {}).items():
        if not real(p).endswith((".py", ".pyi")):
            continue
        try:
            out.append(_Mod(real(p), ast.parse(t or "")))
        except (SyntaxError, ValueError, RecursionError) as e:
            _log.debug("shape_py_parse_skipped", path=str(p)[-80:], error=str(e)[:80])
    return out


def _fname(f) -> str:
    return f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")


def _where(mod, node) -> str:
    return f"{mod.path}:{getattr(node, 'lineno', '?')}"


def _funcs(mods, name: str):
    for m in mods:
        for n in ast.walk(m.tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
                yield m, n


def _class(mods, name: str):
    for m in mods:
        for n in ast.walk(m.tree):
            if isinstance(n, ast.ClassDef) and n.name == name:
                return m, n
    return None, None


def _own_nodes(func):
    """Nodes of a function body, not descending into nested defs/classes."""
    stack = list(func.body)
    while stack:
        n = stack.pop()
        yield n
        for c in ast.iter_child_nodes(n):
            if not isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                stack.append(c)


def _local_value(func, name: str, line: int):
    best = None
    for st in _own_nodes(func):
        tgts = st.targets if isinstance(st, ast.Assign) else (
            [st.target] if isinstance(st, ast.AnnAssign) and st.value is not None else [])
        for t in tgts:
            if isinstance(t, ast.Name) and t.id == name and st.lineno <= line:
                if best is None or st.lineno > best.lineno:
                    best = st
    return best.value if best is not None else None


def _module_value(mod, name: str):
    for st in mod.tree.body:
        if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name
                                              for t in st.targets):
            return st.value
        if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) \
                and st.target.id == name and st.value is not None:
            return st.value
    return None


# -- producer: locate the handler -------------------------------------------------

def _enclosing_class(mod, node):
    p = mod.parents.get(node)
    while p is not None and not isinstance(p, ast.ClassDef):
        p = mod.parents.get(p)
    return p


def _view_ref(node):
    """(name, is_class) of a Django path() view argument."""
    if isinstance(node, ast.Call) and _fname(node.func) == "as_view":
        inner = node.func.value if isinstance(node.func, ast.Attribute) else None
        return (_fname(inner) if inner is not None else ""), True
    return _fname(node), False


def _method_in_class(cls, method: str):
    names = [method.lower()] + list(_VIEWSET.get(method.upper(), ()))
    for st in cls.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and st.name in names:
            return st
    return None


def find_handler(mods, fact):
    """(mod, func, decorator_call|None) for a producer fact, or None."""
    path, line = real(getattr(fact, "file_path", "") or ""), int(getattr(fact, "line_no", 0) or 0)
    method = str(getattr(fact, "method", "") or "GET")
    mod = next((m for m in mods if m.path == path), None)
    if mod is None or not line:
        return None
    for n in ast.walk(mod.tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines = [d.lineno for d in n.decorator_list] + [n.lineno]
            if line in lines or (n.decorator_list and min(lines) <= line <= n.lineno):
                deco = next((d for d in n.decorator_list if d.lineno <= line
                             <= (getattr(d, "end_lineno", None) or d.lineno)), None)
                return mod, n, (deco if isinstance(deco, ast.Call) else None)
    for n in ast.walk(mod.tree):
        if isinstance(n, ast.Call) and _fname(n.func) in ("path", "re_path", "url") \
                and len(n.args) >= 2 and n.lineno <= line <= (n.end_lineno or n.lineno):
            name, is_cls = _view_ref(n.args[1])
            if not name:
                return None
            cm, cls = _class(mods, name)
            if cls is not None:
                f = _method_in_class(cls, method)
                return (cm, f, None) if f is not None else None
            if not is_cls:
                hit = next(iter(_funcs(mods, name)), None)
                return (hit[0], hit[1], None) if hit else None
    return None


# -- producer: response shape -------------------------------------------------------

def _status_code(call) -> int:
    for k in getattr(call, "keywords", []) or []:
        if k.arg in ("status", "status_code"):
            v = k.value
            if isinstance(v, ast.Constant) and isinstance(v.value, int):
                return v.value
            m = re.search(r"HTTP_(\d{3})", ast.unparse(v)) if hasattr(ast, "unparse") else None
            if m:
                return int(m.group(1))
    return 200


def _is_error(node) -> bool:
    if isinstance(node, ast.Tuple) and len(node.elts) >= 2:
        s = node.elts[1]
        return isinstance(s, ast.Constant) and isinstance(s.value, int) and s.value >= 400
    return isinstance(node, ast.Call) and _status_code(node) >= 400


def _pyd_fields(mods, name: str):
    """(required, declared, types) of a Pydantic / dataclass model, or None."""
    _m, cls = _class(mods, name)
    if cls is None:
        return None
    req, decl, types = set(), set(), {}
    for st in cls.body:
        if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
            nm = st.target.id
            if nm.startswith("_") or nm == "model_config":
                continue
            decl.add(nm)
            types[nm] = _ann_type(st.annotation)
            v = st.value
            if v is None or (isinstance(v, ast.Call) and _fname(v.func) == "Field" and v.args
                             and isinstance(v.args[0], ast.Constant) and v.args[0].value is Ellipsis):
                req.add(nm)
    return (req, decl, types) if decl else None


def _ann_type(ann) -> str:
    if isinstance(ann, ast.Subscript):
        base = _fname(ann.value)
        if base in ("Optional",):
            return _ann_type(ann.slice)
        return _PY_TYPES.get(base, "")
    return _PY_TYPES.get(_fname(ann), "")


def _type_shape(ann, mods, where: str):
    if ann is None:
        return None
    if isinstance(ann, ast.Subscript) and _fname(ann.value) in ("list", "List", "Sequence",
                                                                 "Iterable", "tuple", "Tuple"):
        return ResponseShape("list", where=where)
    if isinstance(ann, ast.Name) and ann.id in ("list", "List"):
        return ResponseShape("list", where=where)
    nm = _fname(ann.value) if isinstance(ann, ast.Subscript) else _fname(ann)
    f = _pyd_fields(mods, nm) if nm else None
    if f:
        return ResponseShape("object", frozenset(f[1]), where=where)
    return None


def _shape(node, func, mod, mods, depth: int = 0):
    if node is None or depth > _MAX:
        return None
    w = _where(mod, node)
    if isinstance(node, ast.Tuple) and node.elts:
        return _shape(node.elts[0], func, mod, mods, depth + 1)
    if isinstance(node, ast.Dict):
        keys = {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        open_ = any(k is None or not (isinstance(k, ast.Constant) and isinstance(k.value, str))
                    for k in node.keys)
        return ResponseShape("object", frozenset(keys), open_, w)
    if isinstance(node, (ast.List, ast.ListComp, ast.GeneratorExp, ast.Set, ast.SetComp)):
        return ResponseShape("list", where=w)
    if isinstance(node, ast.Name) and func is not None:
        v = _local_value(func, node.id, node.lineno)
        return _shape(v, func, mod, mods, depth + 1) if v is not None else None
    if isinstance(node, ast.Attribute) and node.attr == "data" and isinstance(node.value, ast.Name) \
            and func is not None:
        ser = _local_value(func, node.value.id, node.lineno)
        if isinstance(ser, ast.Call):
            many = next((k.value for k in ser.keywords if k.arg == "many"), None)
            if isinstance(many, ast.Constant) and many.value is True:
                return ResponseShape("list", where=w)
            return ResponseShape("object", open_keys=True, where=w)
        return None
    if isinstance(node, ast.Call):
        return _shape_call(node, func, mod, mods, depth, w)
    return None


def _shape_call(node, func, mod, mods, depth, w):
    fn = _fname(node.func)
    if fn in _RESP_WRAPPERS:
        arg = node.args[0] if node.args else next(
            (k.value for k in node.keywords if k.arg in ("content", "data", "body")), None)
        return _shape(arg, func, mod, mods, depth + 1)
    if fn in _LISTY:
        return ResponseShape("list", where=w)
    if fn == "dict":
        return ResponseShape("object", frozenset(k.arg for k in node.keywords if k.arg),
                             any(k.arg is None for k in node.keywords) or bool(node.args), w)
    if fn in ("model_dump", "dict") and isinstance(node.func, ast.Attribute):
        return ResponseShape("object", open_keys=True, where=w)
    if fn == "get_paginated_response":
        return ResponseShape("object", frozenset({"count", "next", "previous", "results"}), where=w)
    if fn in _QS and "objects" in (ast.unparse(node.func) if hasattr(ast, "unparse") else ""):
        return ResponseShape("list", where=w)
    hit = next(iter(_funcs(mods, fn)), None) if fn else None
    if hit is not None and hit[1] is not func:
        hm, hf = hit
        rs = [_shape(r.value, hf, hm, mods, depth + 1) for r in _own_nodes(hf)
              if isinstance(r, ast.Return) and r.value is not None and not _is_error(r.value)]
        return _merge(rs, w)
    if fn and _HELPER_RE.search(fn) and node.keywords:
        keys = frozenset(k.arg for k in node.keywords if k.arg)
        if keys & {"data", "success", "items", "results", "result", "payload"}:
            return ResponseShape("object", keys, True, w)
    return None


def _merge(shapes: list, where: str):
    if not shapes or any(s is None for s in shapes):
        return None
    kinds = {s.kind for s in shapes}
    if len(kinds) != 1:
        return None
    if shapes[0].kind == "list":
        return ResponseShape("list", where=shapes[0].where or where)
    keys = frozenset().union(*[s.keys for s in shapes])
    return ResponseShape("object", keys, any(s.open_keys for s in shapes), shapes[0].where or where)


def producer_response(mods, fact):
    """The response shape the handler of a producer fact returns, or None."""
    try:
        h = find_handler(mods, fact)
        if h is None or h[1] is None:
            return None
        mod, func, deco = h
        rm = next((k.value for k in getattr(deco, "keywords", []) or []
                   if k.arg == "response_model"), None)
        if rm is not None:
            return _type_shape(rm, mods, _where(mod, deco))
        rs = [_shape(r.value, func, mod, mods) for r in _own_nodes(func)
              if isinstance(r, ast.Return) and r.value is not None and not _is_error(r.value)]
        got = _merge(rs, _where(mod, func))
        if got is None and not rs:
            got = _type_shape(func.returns, mods, _where(mod, func))
        return got
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_py_producer_response_failed", error=str(e)[:160])
        return None


# -- producer: request body -----------------------------------------------------------

def _drf_serializer(mods, name: str):
    _m, cls = _class(mods, name)
    if cls is None:
        return None
    req, decl, types, model = set(), set(), {}, False
    for st in cls.body:
        if isinstance(st, ast.ClassDef) and st.name == "Meta":
            model = True
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) \
                and isinstance(st.value, ast.Call) and _fname(st.value.func).endswith(("Field", "Serializer")):
            nm, call = st.targets[0].id, st.value
            kw = {k.arg: k.value for k in call.keywords if k.arg}
            ro = isinstance(kw.get("read_only"), ast.Constant) and kw["read_only"].value is True
            if ro:
                continue
            decl.add(nm)
            types[nm] = _DRF_TYPES.get(_fname(call.func), "")
            opt = (isinstance(kw.get("required"), ast.Constant) and kw["required"].value is False) \
                or "default" in kw
            if not opt:
                req.add(nm)
    if not decl and not model:
        return None
    return RequestShape(required=req, declared=None if model else decl, types=types,
                        where=f"{_m.path}:{cls.lineno}")


def producer_request(mods, fact):
    """What the handler of a producer fact REQUIRES in the request body."""
    try:
        h = find_handler(mods, fact)
        if h is None or h[1] is None:
            return None
        mod, func, _deco = h
        for a in func.args.args + func.args.kwonlyargs:
            nm = _fname(a.annotation.value) if isinstance(a.annotation, ast.Subscript) else (
                _fname(a.annotation) if a.annotation is not None else "")
            f = _pyd_fields(mods, nm) if nm and nm not in _PY_TYPES else None
            if f:
                return RequestShape(required=f[0], declared=f[1], types=f[2],
                                    where=f"{mod.path}:{a.lineno}")
        reads_req, reads_opt, whole = set(), set(), False
        for n in _own_nodes(func):
            if isinstance(n, ast.Call) and any(k.arg == "data" and _is_req_data(k.value)
                                               for k in n.keywords):
                s = _drf_serializer(mods, _fname(n.func))
                if s is not None:
                    return s
                whole = True
            if isinstance(n, ast.Subscript) and _is_req_data(n.value) \
                    and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
                reads_req.add(n.slice.value)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" \
                    and _is_req_data(n.func.value) and n.args and isinstance(n.args[0], ast.Constant):
                reads_opt.add(str(n.args[0].value))
        if reads_req:
            return RequestShape(required=reads_req, declared=None if whole else reads_req | reads_opt,
                                where=f"{mod.path}:{func.lineno}")
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_py_producer_request_failed", error=str(e)[:160])
        return None


def _is_req_data(node) -> bool:
    s = ast.unparse(node) if hasattr(ast, "unparse") else ""
    return s in ("request.data", "request.json", "request.get_json()", "request.POST")


# -- consumer: locate the call ----------------------------------------------------------

def _enclosing_func(mod, node):
    p = mod.parents.get(node)
    while p is not None and not isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
        p = mod.parents.get(p)
    return p


def find_call(mods, fact):
    """(mod, call, func) of a consumer fact's HTTP call, or None."""
    from .py_ast import _http_call  # noqa: PLC0415
    path, line = real(getattr(fact, "file_path", "") or ""), int(getattr(fact, "line_no", 0) or 0)
    mod = next((m for m in mods if m.path == path), None)
    if mod is None or not line:
        return None
    for n in ast.walk(mod.tree):
        if isinstance(n, ast.Call) and n.lineno == line:
            aw = isinstance(mod.parents.get(n), (ast.Await, ast.withitem))
            if _http_call(n, aw):
                return mod, n, _enclosing_func(mod, n)
    return None


# -- consumer: expected response ------------------------------------------------------------

class _Ev:
    """Evidence accumulator. `budget` + `seen` bound the variable-flow walk
    (x = y; y = x chains would otherwise recurse without end)."""

    def __init__(self):
        self.list, self.obj, self.keys, self.where = False, False, set(), ""
        self.budget, self.seen = 400, set()

    def shape(self):
        if self.list and (self.obj or self.keys):
            return None                       # tolerant code handles both shapes
        if self.list:
            return ResponseShape("list", where=self.where)
        if self.obj or self.keys:
            return ResponseShape("object", frozenset(self.keys), where=self.where)
        return None


def _note(ev: _Ev, mod, node, kind: str, key: str = ""):
    if kind == "list":
        ev.list = True
    elif kind == "obj":
        ev.obj = True
    if key:
        ev.keys.add(key)
    if not ev.where:
        ev.where = _where(mod, node)


def _usage_expr(expr, func, mod, mods, ev, hops):
    ev.budget -= 1
    if ev.budget <= 0:
        return
    p = mod.parents.get(expr)
    if isinstance(p, ast.Await):
        expr, p = p, mod.parents.get(p)
    if isinstance(p, ast.Subscript) and p.value is expr:
        if isinstance(p.slice, ast.Constant) and isinstance(p.slice.value, str):
            _note(ev, mod, p, "obj", p.slice.value)
        elif isinstance(p.slice, ast.Constant) and isinstance(p.slice.value, int):
            _note(ev, mod, p, "list")
    elif isinstance(p, ast.Attribute) and p.value is expr and p.attr == "get":
        c = mod.parents.get(p)
        if isinstance(c, ast.Call) and c.args and isinstance(c.args[0], ast.Constant):
            _note(ev, mod, c, "obj", str(c.args[0].value))
    elif isinstance(p, (ast.Assign, ast.AnnAssign)) and func is not None:
        tg = p.targets[0] if isinstance(p, ast.Assign) else p.target
        if isinstance(tg, ast.Name):
            _usage_name(tg.id, func, mod, mods, ev, hops, p.lineno)
    elif isinstance(p, ast.Return) and hops > 0 and func is not None:
        _usage_callers(func, mod, mods, ev, hops - 1)
    elif isinstance(p, (ast.For, ast.comprehension)) and p.iter is expr:
        _note(ev, mod, expr, "list")
    elif isinstance(p, ast.Call) and expr in p.args and hops > 0:
        _usage_callee(p, p.args.index(expr), mod, mods, ev, hops - 1)


def _usage_name(name, func, mod, mods, ev, hops, after: int):
    key = (id(func), name)
    if key in ev.seen or ev.budget <= 0:
        return
    ev.seen.add(key)
    for n in _own_nodes(func):
        ln = getattr(n, "lineno", 0)
        if ln < after:
            continue
        if isinstance(n, ast.Call) and _fname(n.func) == "isinstance" and len(n.args) == 2 \
                and isinstance(n.args[0], ast.Name) and n.args[0].id == name:
            t = ast.unparse(n.args[1]) if hasattr(ast, "unparse") else ""
            if re.search(r"\b(list|List|tuple|Sequence)\b", t):
                _note(ev, mod, n, "list")
            if re.search(r"\b(dict|Dict|Mapping)\b", t):
                _note(ev, mod, n, "obj")
        elif isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load):
            _usage_expr(n, func, mod, mods, ev, hops)


def _usage_callee(call, idx: int, mod, mods, ev, hops):
    fn = _fname(call.func)
    hit = next(iter(_funcs(mods, fn)), None) if fn else None
    if hit is None:
        return
    hm, hf = hit
    params = [a.arg for a in hf.args.args if a.arg not in ("self", "cls")]
    if idx < len(params):
        _usage_name(params[idx], hf, hm, mods, ev, hops, hf.lineno)


_GENERIC_FUNCS = {"get", "post", "put", "patch", "delete", "request", "fetch", "call", "run",
                  "send", "execute", "handle", "list", "load", "read", "main", "__call__"}


def _usage_callers(func, mod, mods, ev, hops):
    if func.name in _GENERIC_FUNCS or len(func.name) < 4:
        return                      # a generic name matches unrelated call sites
    for m in mods:
        for n in ast.walk(m.tree):
            if isinstance(n, ast.Call) and _fname(n.func) == func.name:
                f = _enclosing_func(m, n)
                if f is not None and f is not func:
                    _usage_expr(n, f, m, mods, ev, hops)


def consumer_expectation(mods, fact):
    """The response shape the consumer code relies on, or None."""
    try:
        hit = find_call(mods, fact)
        if hit is None:
            return None
        mod, call, func = hit
        ev = _Ev()
        node, p = call, mod.parents.get(call)
        if isinstance(p, ast.Await):
            node, p = p, mod.parents.get(p)
        if isinstance(p, ast.Attribute) and p.attr == "json":
            jc = mod.parents.get(p)
            if isinstance(jc, ast.Call):
                _usage_expr(jc, func, mod, mods, ev, 2)
        resp = None
        if isinstance(p, ast.Assign) and isinstance(p.targets[0], ast.Name):
            resp = p.targets[0].id
        elif isinstance(p, ast.withitem) and isinstance(p.optional_vars, ast.Name):
            resp = p.optional_vars.id
        if resp and func is not None:
            for n in _own_nodes(func):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                        and n.func.attr == "json" and isinstance(n.func.value, ast.Name) \
                        and n.func.value.id == resp and n.lineno >= call.lineno:
                    _usage_expr(n, func, mod, mods, ev, 2)
        return ev.shape()
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_py_consumer_expect_failed", error=str(e)[:160])
        return None


# -- consumer: request payload -------------------------------------------------------------

def _lit_type(v) -> str:
    if isinstance(v, ast.Constant):
        if isinstance(v.value, bool):
            return "boolean"
        if isinstance(v.value, (int, float)):
            return "number"
        if isinstance(v.value, str):
            return "string"
        return ""
    if isinstance(v, (ast.List, ast.ListComp, ast.Tuple)):
        return "array"
    if isinstance(v, (ast.Dict, ast.DictComp)):
        return "object"
    if isinstance(v, ast.JoinedStr):
        return "string"
    return ""


def consumer_payload(mods, fact):
    """The body a consumer call sends (fully resolved dict literal), or None."""
    try:
        hit = find_call(mods, fact)
        if hit is None:
            return None
        mod, call, func = hit
        body = next((k.value for k in call.keywords if k.arg in ("json", "data")), None)
        if body is None:
            return None
        name = None
        if isinstance(body, ast.Name) and func is not None:
            name = body.id
            body = _local_value(func, name, call.lineno)
        if not isinstance(body, ast.Dict):
            return None
        if any(k is None or not (isinstance(k, ast.Constant) and isinstance(k.value, str))
               for k in body.keys):
            return None
        keys = {k.value for k in body.keys}
        types = {k.value: t for k, v in zip(body.keys, body.values) if (t := _lit_type(v))}
        if name and func is not None:
            for n in _own_nodes(func):
                if isinstance(n, ast.Assign) and n.lineno < call.lineno:
                    for t in n.targets:
                        if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) \
                                and t.value.id == name and isinstance(t.slice, ast.Constant):
                            keys.add(str(t.slice.value))
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                        and n.func.attr in ("update", "setdefault") \
                        and isinstance(n.func.value, ast.Name) and n.func.value.id == name:
                    return None
        return RequestShape(keys=keys, types=types, where=_where(mod, call))
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_py_consumer_payload_failed", error=str(e)[:160])
        return None


# -- consumer: base URL ------------------------------------------------------------------------

def _leftmost(node):
    while True:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            node = node.left
        elif isinstance(node, ast.JoinedStr) and node.values:
            v = node.values[0]
            node = v.value if isinstance(v, ast.FormattedValue) else v
            if isinstance(v, ast.Constant):
                return v
        elif isinstance(node, ast.Call) and _fname(node.func) == "urljoin" and node.args:
            node = node.args[0]
        elif isinstance(node, ast.Call) and _fname(node.func) in ("rstrip", "strip", "format") \
                and isinstance(node.func, ast.Attribute):
            node = node.func.value
        else:
            return node


def _env_name(node) -> str:
    if isinstance(node, ast.Subscript) and "environ" in (ast.unparse(node.value) if hasattr(ast, "unparse") else "") \
            and isinstance(node.slice, ast.Constant):
        return str(node.slice.value)
    if isinstance(node, ast.Call) and _fname(node.func) in ("getenv", "get", "config", "env") \
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        u = ast.unparse(node.func) if hasattr(ast, "unparse") else ""
        if _fname(node.func) != "get" or "environ" in u:
            return node.args[0].value
    return ""


def _resolve_base(node, func, cls, mod, mods, depth: int = 0):
    if node is None or depth > _MAX:
        return None
    env = _env_name(node)
    if env:
        return env
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and node.func.attr in ("strip", "rstrip", "lstrip", "lower", "format", "replace"):
        return _resolve_base(node.func.value, func, cls, mod, mods, depth + 1)   # base_url.rstrip("/")
    if isinstance(node, ast.Call) and _fname(node.func) == "str" and node.args:
        return _resolve_base(node.args[0], func, cls, mod, mods, depth + 1)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if "://" in node.value else None
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls") and cls is not None:
            for st in ast.walk(cls):
                for t, v in _pairs(st):
                    if isinstance(t, ast.Attribute) and t.attr == node.attr \
                            and isinstance(t.value, ast.Name) and t.value.id == "self":
                        f = _enclosing_func(mod, st)
                        return _resolve_base(v, f, cls, mod, mods, depth + 1)
                    if isinstance(t, ast.Name) and t.id == node.attr and st in cls.body:
                        return _resolve_base(v, None, cls, mod, mods, depth + 1)
            return None
        return node.attr
    if isinstance(node, ast.Name):
        if func is not None:
            v = _local_value(func, node.id, 10 ** 9)
            if v is not None:
                return _resolve_base(v, func, cls, mod, mods, depth + 1)
            params = [a.arg for a in func.args.args]
            if node.id in params:
                return _ctor_arg(node.id, func, cls, mod, mods, depth)
        v = _module_value(mod, node.id)
        if v is not None:
            return _resolve_base(v, None, None, mod, mods, depth + 1)
    return None


def _pairs(st):
    if isinstance(st, ast.Assign):
        for t in st.targets:
            yield t, st.value
    elif isinstance(st, ast.AnnAssign) and st.value is not None:
        yield st.target, st.value


def _ctor_arg(param, func, cls, mod, mods, depth):
    """A constructor parameter -> the expression callers pass (one hop) or its default."""
    if cls is None or func.name != "__init__":
        return None
    names = [a.arg for a in func.args.args]
    idx = names.index(param) - 1 if param in names else -1
    defaults = dict(zip(names[len(names) - len(func.args.defaults):], func.args.defaults))
    for m in mods:
        for n in ast.walk(m.tree):
            if isinstance(n, ast.Call) and _fname(n.func) == cls.name:
                arg = next((k.value for k in n.keywords if k.arg == param), None)
                if arg is None and 0 <= idx < len(n.args):
                    arg = n.args[idx]
                if arg is not None:
                    return _resolve_base(arg, _enclosing_func(m, n), _enclosing_class(m, n), m,
                                         mods, depth + 1)
    if param in defaults:
        return _resolve_base(defaults[param], None, cls, mod, mods, depth + 1)
    return None


def consumer_base(mods, fact):
    """The setting / env var / literal URL a consumer call's base comes from."""
    try:
        from .py_ast import _http_call  # noqa: PLC0415
        hit = find_call(mods, fact)
        if hit is None:
            return None
        mod, call, func = hit
        hc = _http_call(call, True)
        if not hc or hc[1] is None:
            return None
        left = _leftmost(hc[1])
        if isinstance(left, ast.Name) and func is not None:
            v = _local_value(func, left.id, call.lineno)
            if v is not None:
                left = _leftmost(v)
        if isinstance(left, ast.Constant) and isinstance(left.value, str) and "://" not in left.value:
            return None                          # a relative path: no base to bind
        return _resolve_base(left, func, _enclosing_class(mod, call), mod, mods)
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_py_consumer_base_failed", error=str(e)[:160])
        return None


__all__ = ["consumer_base", "consumer_expectation", "consumer_payload", "find_call",
           "find_handler", "parse_all", "producer_request", "producer_response"]
