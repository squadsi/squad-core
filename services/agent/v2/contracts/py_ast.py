"""AST-based Python HTTP-call extraction.

Parity with the TypeScript constant resolver. The old consumer extractor
(`python.py` regexes) only saw a quoted literal as the first argument, so the
style our own agents write — `client.get(self._base_url + LIST_SHORT_COURSES)`
with the path in a module constant — was `no_facts` → a false RED on 5 of 8
sampled prod specs (2026-10-21 audit). This module resolves, per call:

  * literals, module / class / instance constants, constants imported from
    another module (in the diff or an unchanged repo module passed with the
    `@ctx/` key prefix), one-hop local variables;
  * `base + CONST`, f-strings (a leading unknown = the base URL, dropped; an
    unknown after the path starts = a path param), `%` formatting,
    `.format()` / `.replace()` on a template, `urljoin`, `os.path.join`,
    `"/".join([...])`;
  * `requests` / `httpx` / `aiohttp` / sessions / `self._client` verbs, `.request(method, url)`,
    `urllib.request.Request`, and simple wrapper methods
    (`def _get(self, path): return self._client.get(self._base + path)`).

A call whose URL cannot be resolved emits NO fact (it is counted in
`unresolved_calls` so the treaty verifier can say UNKNOWN instead of judging a
different call). Producer side: Django `include()` mounts across urls modules and
FastAPI `include_router(prefix=)` across files (`mount_prefixes`).

Pure, never raises: any failure degrades to "no facts" for that file and is
logged.
"""
from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass, field

from observability.logging import get_logger

from .diff_walk import diff_lines, is_deleted_file

_log = get_logger("squadcode.contracts.py_ast")

CTX_PREFIX = "@ctx/"          # unchanged repo module: used for constants/mounts, never emits
_VERBS = ("get", "post", "put", "patch", "delete", "head", "options")
_CLIENT_NAME_RE = re.compile(
    r"(client|session|http|requests|httpx|aiohttp|transport|conn)", re.I)
_SHORT_CLIENT_NAMES = {"c", "s", "ac", "cli", "sess", "api", "rq", "req_session"}
_MAX_DEPTH = 14
_PARSE_FLAGS = ast.PyCF_ONLY_AST | getattr(ast, "PyCF_ALLOW_TOP_LEVEL_AWAIT", 0)


class _Unk:
    """An unresolved part of a URL (base URL or a path param)."""
    __slots__ = ("label", "default")

    def __init__(self, label: str = "p", default: str = ""):
        self.label = re.sub(r"[^A-Za-z0-9_]", "", (label or "p").split(".")[-1]) or "p"
        self.default = default or ""   # os.getenv("X", "<default>") — the configured default URL


def is_ctx(path: str) -> bool:
    return str(path or "").startswith(CTX_PREFIX)


def real_path(path: str) -> str:
    p = str(path or "")
    return p[len(CTX_PREFIX):] if p.startswith(CTX_PREFIX) else p


def _module_of(path: str) -> str:
    p = real_path(path).replace("\\", "/")
    if p.endswith(".py"):
        p = p[:-3]
    elif p.endswith(".pyi"):
        p = p[:-4]
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    return p.strip("/").replace("/", ".")


def _parse(src: str):
    try:
        return compile(src, "<diff>", "exec", _PARSE_FLAGS)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        _log.debug("py_ast_parse_window_failed", error=type(e).__name__)   # expected on partial hunks
        return None


def _parse_fragments(lines: list[str], first_no: int) -> list[tuple]:
    """Parse a hunk that is not a whole module: dedent and parse it whole, else
    greedily parse the smallest statement windows (≤25 lines) that compile."""
    out: list[tuple] = []
    whole = _parse(textwrap.dedent("\n".join(lines)))
    if whole is not None:
        return [(whole, first_no - 1)]
    i, n = 0, len(lines)
    while i < n:
        if not lines[i].strip() or lines[i].lstrip().startswith(("#", "@", ")", "]", "}")):
            i += 1
            continue
        ind = len(lines[i]) - len(lines[i].lstrip())
        done = False
        for j in range(i + 1, min(n, i + 25) + 1):
            chunk = []
            ok = True
            for ln in lines[i:j]:
                if ln.strip() and (len(ln) - len(ln.lstrip())) < ind:
                    ok = False
                    break
                chunk.append(ln[ind:] if ln.strip() else "")
            if not ok:
                break
            t = _parse("\n".join(chunk))
            if t is not None:
                out.append((t, first_no - 1 + i))
                i, done = j, True
                break
        if not done:
            i += 1
    return out


@dataclass
class _Src:
    path: str                          # real repo path
    module: str
    trees: list                        # [(ast.Module, line_offset)]
    added: set | None                  # None → context-only (never emits)
    whole: bool = False                # one tree for the whole file (scopes exact)
    consts: dict = field(default_factory=dict)       # NAME -> expr node
    classes: dict = field(default_factory=dict)      # Class -> {attr: expr}
    inst: dict = field(default_factory=dict)         # Class -> {attr: expr}
    imports: dict = field(default_factory=dict)      # alias -> (module, name|None)


def _load(diff_files: dict) -> list[_Src]:
    out: list[_Src] = []
    for path, text in (diff_files or {}).items():
        p = str(path)
        if not real_path(p).endswith((".py", ".pyi")):
            continue
        try:
            if is_deleted_file(text or ""):
                continue
            rows = diff_lines(text or "")
            by_no = {no: t for k, t, no in rows if k in "+ " and no}
            if not by_no:
                continue
            added = None if is_ctx(p) else {no for k, _t, no in rows if k == "+"}
            maxno = max(by_no)
            full = [by_no.get(i, "") for i in range(1, maxno + 1)]
            t = _parse("\n".join(full))
            if t is not None:
                trees, whole = [(t, 0)], True
            else:
                trees, whole = [], False
                run: list[str] = []
                start = 0
                for no in range(1, maxno + 2):
                    if no in by_no:
                        if not run:
                            start = no
                        run.append(by_no[no])
                    elif run:
                        trees += _parse_fragments(run, start)
                        run = []
            src = _Src(path=real_path(p), module=_module_of(p), trees=trees, added=added,
                       whole=whole)
            _index(src)
            out.append(src)
        except Exception as e:  # noqa: BLE001
            _log.warning("py_ast_load_failed", path=p[:120], error=str(e)[:160])
    return out


def _index(src: _Src) -> None:
    """Module constants, class constants, instance attrs and imports."""
    for tree, _off in src.trees:
        body = tree.body if src.whole else list(ast.walk(tree))
        for node in body:
            _index_stmt(src, node, top=src.whole)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                cmap = src.classes.setdefault(node.name, {})
                imap = src.inst.setdefault(node.name, {})
                for st in node.body:
                    for tgt, val in _assigns(st):
                        if isinstance(tgt, ast.Name):
                            cmap.setdefault(tgt.id, val)
                for st in ast.walk(node):
                    for tgt, val in _assigns(st):
                        if (isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name)
                                and tgt.value.id == "self"):
                            imap.setdefault(tgt.attr, val)


def _index_stmt(src: _Src, node, top: bool) -> None:
    if isinstance(node, ast.ImportFrom):
        mod = _resolve_relative(src.module, node.module or "", node.level or 0)
        for a in node.names:
            src.imports[a.asname or a.name] = (mod, a.name)
    elif isinstance(node, ast.Import):
        for a in node.names:
            if a.asname:
                src.imports[a.asname] = (a.name, None)
            else:
                src.imports[a.name.split(".")[0]] = (a.name.split(".")[0], None)
    elif top or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for tgt, val in _assigns(node):
            if isinstance(tgt, ast.Name) and (top or tgt.id.isupper()):
                src.consts.setdefault(tgt.id, val)


def _assigns(node):
    if isinstance(node, ast.Assign) and node.value is not None:
        for t in node.targets:
            yield t, node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        yield node.target, node.value


def _resolve_relative(cur_module: str, mod: str, level: int) -> str:
    if not level:
        return mod
    parts = cur_module.split(".")
    base = parts[: max(0, len(parts) - level)]
    return ".".join([*base, mod] if mod else base)


class _World:
    """All loaded files + module lookup."""

    def __init__(self, srcs: list[_Src]):
        self.srcs = srcs

    def module(self, dotted: str):
        if not dotted:
            return None
        for s in self.srcs:
            if s.module == dotted or s.module.endswith("." + dotted):
                return s
        return None


@dataclass
class _Ctx:
    src: _Src
    cls: str = ""
    func: object = None
    line: int = 0
    binds: dict = field(default_factory=dict)       # wrapper param -> parts
    depth: int = 0


def _local_assign(func, name: str, line: int):
    best = None
    if func is None:
        return None
    for st in ast.walk(func):
        for tgt, val in _assigns(st):
            if isinstance(tgt, ast.Name) and tgt.id == name and st.lineno < line:
                if best is None or st.lineno > best[0]:
                    best = (st.lineno, val)
    return best[1] if best else None


def _ev(node, ctx: _Ctx, w: _World) -> list:
    if ctx.depth > _MAX_DEPTH or node is None:
        return [_Unk()]
    sub = _Ctx(ctx.src, ctx.cls, ctx.func, ctx.line, ctx.binds, ctx.depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return [node.value]
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return [str(node.value)]
        return [_Unk()]
    if isinstance(node, ast.JoinedStr):
        out: list = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                out += _ev(v.value, sub, w)
            else:
                out += _ev(v, sub, w)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _ev(node.left, sub, w) + _ev(node.right, sub, w)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = _ev(node.left, sub, w)
        return [re.sub(r"%(?:\([^)]*\))?[sdifr]", "{p}", x) if isinstance(x, str) else x
                for x in left]
    if isinstance(node, ast.Name):
        return _ev_name(node.id, sub, w)
    if isinstance(node, ast.Attribute):
        return _ev_attr(node, sub, w)
    if isinstance(node, ast.Call):
        return _ev_call(node, sub, w)
    if isinstance(node, ast.Subscript) and _label(node.value) == "environ":   # os.environ["V1_BASE_URL"]
        key = getattr(node.slice, "value", None)
        if isinstance(key, str):
            return [_Unk(key)]
    return [_Unk(_label(node))]


def _label(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _label(node.value)
    if isinstance(node, ast.Call):
        return _label(node.func)
    return "p"


def _ev_name(name: str, ctx: _Ctx, w: _World) -> list:
    if name in ctx.binds:
        return list(ctx.binds[name])
    loc = _local_assign(ctx.func, name, ctx.line)
    if loc is not None:
        return _ev(loc, ctx, w)
    if ctx.cls and not ctx.func and name in ctx.src.classes.get(ctx.cls, {}):
        return _ev(ctx.src.classes[ctx.cls][name], ctx, w)
    if name in ctx.src.consts:
        return _ev(ctx.src.consts[name], _Ctx(ctx.src, depth=ctx.depth), w)
    imp = ctx.src.imports.get(name)
    if imp:
        mod, nm = imp
        target = w.module(mod)
        if target is not None and nm and nm in target.consts:
            return _ev(target.consts[nm], _Ctx(target, depth=ctx.depth), w)
    return [_Unk(name)]


def _ev_attr(node: ast.Attribute, ctx: _Ctx, w: _World) -> list:
    base = node.value
    if isinstance(base, ast.Name):
        if base.id in ("self", "cls") and ctx.cls:
            for table in (ctx.src.classes.get(ctx.cls, {}), ctx.src.inst.get(ctx.cls, {})):
                if node.attr in table:
                    return _ev(table[node.attr], _Ctx(ctx.src, ctx.cls, None, 0, {},
                                                      ctx.depth), w)
            return [_Unk(node.attr)]
        if base.id in ctx.src.classes and node.attr in ctx.src.classes[base.id]:
            return _ev(ctx.src.classes[base.id][node.attr],
                       _Ctx(ctx.src, base.id, None, 0, {}, ctx.depth), w)
        imp = ctx.src.imports.get(base.id)
        if imp:
            mod, nm = imp
            for cand in ([f"{mod}.{nm}"] if nm else []) + [mod]:
                target = w.module(cand)
                if target is None:
                    continue
                if cand == mod and nm and nm in target.classes:
                    tbl = target.classes[nm]
                    if node.attr in tbl:
                        return _ev(tbl[node.attr], _Ctx(target, nm, None, 0, {}, ctx.depth), w)
                    continue
                if node.attr in target.consts:
                    return _ev(target.consts[node.attr], _Ctx(target, depth=ctx.depth), w)
    return [_Unk(node.attr)]


def _fname(func) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _ev_call(node: ast.Call, ctx: _Ctx, w: _World) -> list:
    fn = _fname(node.func)
    recv = node.func.value if isinstance(node.func, ast.Attribute) else None
    if fn in ("format", "replace", "strip", "rstrip", "lstrip") and recv is not None:
        if isinstance(recv, ast.Constant) and fn != "format":
            return _ev(recv, ctx, w)
        return _ev(recv, ctx, w)
    if fn == "urljoin" and len(node.args) >= 2:
        rel = _ev(node.args[1], ctx, w)
        head = rel[0] if rel else ""
        if isinstance(head, str) and (head.startswith("/") or "://" in head):
            return rel
        return [_Unk("base"), "/"] + rel
    if fn == "join" and recv is not None:
        if isinstance(recv, ast.Constant) and isinstance(recv.value, str) and node.args:
            seq = node.args[0]
            if isinstance(seq, (ast.List, ast.Tuple)):
                out: list = []
                for i, e in enumerate(seq.elts):
                    if i:
                        out.append(recv.value)
                    out += _ev(e, ctx, w)
                return out
        if _label(recv) in ("path", "posixpath") or (isinstance(recv, ast.Attribute)
                                                     and recv.attr == "path"):
            out = []
            for i, a in enumerate(node.args):
                if i:
                    out.append("/")
                out += _ev(a, ctx, w)
            return out
    if fn == "str" and node.args:
        return _ev(node.args[0], ctx, w)
    env = _env_read(fn, recv, node)
    if env is not None:
        return [env]
    helper = _helper_route_arg(fn, node, ctx, w)
    if helper is not None:
        return helper
    return [_Unk(fn or "call")]


def _env_read(fn: str, recv, node: ast.Call):
    """os.getenv("V1_BASE_URL", "https://…") / os.environ.get(...) / getattr(settings, "X") -> a named base
    (its name and default URL bind the call to a service). None = not an env read."""
    i = 1 if fn == "getattr" and recv is None else 0     # getattr(settings, "V1_BASE_URL", default)
    if not (i or fn == "getenv" or (fn == "get" and recv is not None and _label(recv) == "environ")):
        return None
    if len(node.args) <= i or not isinstance(node.args[i], ast.Constant) or not isinstance(node.args[i].value, str):
        return None
    dflt = node.args[i + 1] if len(node.args) > i + 1 else next(
        (k.value for k in node.keywords if k.arg == "default"), None)
    d = dflt.value if isinstance(dflt, ast.Constant) and isinstance(dflt.value, str) else ""
    return _Unk(node.args[i].value, d if re.match(r"^[a-z][a-z0-9+.-]*://", d, re.I) else "")


def base_of(parts: list, call=None, ctx=None, w=None) -> dict:
    """PURE-ish. Which service a call's URL starts at: {"key": setting name, "default": url} for a leading
    unresolved part (settings.V1_BASE_URL, os.getenv("X")), {"url": ...} for a literal absolute URL, or the
    receiver's client base_url= (httpx.AsyncClient(base_url=settings.X)). {} = no base seen."""
    head = parts[0] if parts else None
    if isinstance(head, _Unk):
        if head.label in ("p", "call", "base"):
            return {}
        return {"key": head.label, **({"default": head.default} if head.default else {})}
    if isinstance(head, str) and re.match(r"^[a-z][a-z0-9+.-]*://", head, re.I):
        return {"url": head}
    if call is None or ctx is None or w is None:
        return {}
    try:
        return _recv_base(call, ctx, w)
    except Exception as e:  # noqa: BLE001
        _log.debug("py_ast_recv_base_failed", error=type(e).__name__)
        return {}


def _client_ctor_base(val, ctx, w) -> dict:
    if not isinstance(val, ast.Call):
        return {}
    kw = next((k.value for k in val.keywords if k.arg == "base_url"), None)
    if kw is None:
        return {}
    return base_of(_ev(kw, ctx, w) + ["/x"])


def _recv_base(call, ctx, w) -> dict:
    """The base_url= of the client the call is made on (a local / with-bound name or a self attribute)."""
    recv = call.func.value if isinstance(call.func, ast.Attribute) else None
    if isinstance(recv, ast.Name) and ctx.func is not None:
        for st in ast.walk(ctx.func):
            if isinstance(st, (ast.With, ast.AsyncWith)):
                for it in st.items:
                    if isinstance(it.optional_vars, ast.Name) and it.optional_vars.id == recv.id:
                        b = _client_ctor_base(it.context_expr, ctx, w)
                        if b:
                            return b
            for tgt, val in _assigns(st):
                if isinstance(tgt, ast.Name) and tgt.id == recv.id:
                    b = _client_ctor_base(val, ctx, w)
                    if b:
                        return b
    if (isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self"
            and ctx.cls):
        val = ctx.src.inst.get(ctx.cls, {}).get(recv.attr) or ctx.src.classes.get(ctx.cls, {}).get(recv.attr)
        return _client_ctor_base(val, _Ctx(ctx.src, ctx.cls, None, 0, {}, ctx.depth), w)
    return {}


_NOT_URL_HELPERS = frozenset({"quote", "quote_plus", "unquote", "len", "print", "open", "loads",
                              "dumps", "encode", "decode", "lower", "upper", "int", "float",
                              "bool", "dict", "list", "tuple", "set", "sorted", "reversed",
                              "getattr", "hasattr", "isinstance", "repr", "hash", "id"})


def _helper_route_arg(fn: str, node: ast.Call, ctx: _Ctx, w: _World):
    """`_v1_url(MCP_TOKEN_ISSUE)` - a URL helper whose
    FIRST argument is a route constant / path literal -> <base> + that route.
    None when the argument is not route-shaped (never a guessed path)."""
    if not fn or fn in _NOT_URL_HELPERS or not node.args:
        return None
    arg = node.args[0]
    if not isinstance(arg, (ast.Name, ast.Attribute, ast.Constant)):
        return None
    parts = _ev(arg, ctx, w)
    head = parts[0] if parts else None
    if not (isinstance(head, str) and head.startswith("/")) or _render(parts) is None:
        return None
    return [_Unk("base")] + parts


def _render(parts: list):
    """Parts → a route path, or None when nothing route-shaped is resolved."""
    out = ""
    started = False
    for p in parts:
        if isinstance(p, str):
            out += p
            if p.strip():
                started = True
        elif started:
            out += "{" + p.label + "}"
        else:
            out = ""             # leading unknown = base URL → dropped
    if not started:
        return None
    s = out.strip()
    if "://" in s:
        s = s.split("://", 1)[1]
        s = s[s.find("/"):] if "/" in s else "/"
    for sep in ("?", "#"):
        s = s.split(sep, 1)[0]
    if " " in s or "\n" in s:
        return None
    s = re.sub(r"/{2,}", "/", s)
    if not s.startswith("/"):
        if "/" not in s and not parts_has_base(parts):
            return None
        s = "/" + s
    if not re.search(r"/[A-Za-z0-9_.~-]*[A-Za-z][A-Za-z0-9_.~-]*", s):
        return None
    return s


def parts_has_base(parts: list) -> bool:
    return bool(parts) and isinstance(parts[0], _Unk)


def _clientish(recv) -> bool:
    if isinstance(recv, ast.Call):
        return _clientish(recv.func) or _CLIENT_NAME_RE.search(_fname(recv.func) or "") is not None
    name = ""
    if isinstance(recv, ast.Name):
        name = recv.id
    elif isinstance(recv, ast.Attribute):
        name = recv.attr
    name = name.strip("_").lower()
    return bool(name) and (_CLIENT_NAME_RE.search(name) is not None or name in _SHORT_CLIENT_NAMES)


@dataclass
class _Call:
    method: str
    url_node: object
    line: int
    end: int
    snippet: str
    method_node: object = None


def _http_call(node: ast.Call, awaited: bool):
    """(method, url_expr, method_expr) when the Call is an HTTP request."""
    func = node.func
    if not isinstance(func, ast.Attribute):
        if isinstance(func, ast.Name) and func.id == "Request" and node.args:
            return _urllib(node)
        return None
    attr = func.attr
    recv = func.value
    url = node.args[0] if node.args else next(
        (k.value for k in node.keywords if k.arg == "url"), None)
    if attr in _VERBS:
        if not (awaited or _clientish(recv)):
            return None
        return (attr.upper(), url, None) if url is not None else None
    if attr == "request" and (awaited or _clientish(recv)):
        m = node.args[0] if node.args else next(
            (k.value for k in node.keywords if k.arg == "method"), None)
        u = node.args[1] if len(node.args) > 1 else next(
            (k.value for k in node.keywords if k.arg == "url"), None)
        return ("", u, m) if u is not None and m is not None else None
    if attr == "Request" and node.args and "request" in ast.dump(recv).lower():
        return _urllib(node)
    return None


def _urllib(node: ast.Call):
    m = next((k.value for k in node.keywords if k.arg == "method"), None)
    data = len(node.args) > 1 or any(k.arg == "data" for k in node.keywords)
    if m is None:
        return ("POST" if data else "GET", node.args[0], None)
    return ("", node.args[0], m)


def _walk_calls(tree):
    """Yield (call, awaited, cls, func) with the enclosing class/function."""
    def rec(node, cls, func, awaited_ids):
        for child in ast.iter_child_nodes(node):
            c, f = cls, func
            if isinstance(child, ast.ClassDef):
                c, f = child.name, None
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f = child
            aw = set(awaited_ids)
            if isinstance(child, ast.Await) and isinstance(child.value, ast.Call):
                aw.add(id(child.value))
            if isinstance(child, (ast.AsyncWith, ast.With)):
                for it in child.items:
                    if isinstance(it.context_expr, ast.Call):
                        aw.add(id(it.context_expr))
            if isinstance(child, ast.Call):
                yield child, id(child) in aw, c, f
            yield from rec(child, c, f, aw)
    yield from rec(tree, "", None, set())


@dataclass
class _Wrapper:
    name: str
    cls: str
    params: list
    method: str
    method_node: object
    url_node: object
    func: object
    src: _Src


def _wrappers(srcs: list[_Src]) -> dict:
    """Functions whose HTTP call takes its PATH (or verb) from a parameter —
    `def _get(self, path): return self._client.get(self._base + path)`. A
    function whose own call already resolves (`def fetch(base): ...get(base +
    "/api/x")`) is a normal call site, not a wrapper."""
    out: dict = {}
    w = _World(srcs)
    for s in srcs:
        for tree, _off in s.trees:
            for call, aw, cls, func in _walk_calls(tree):
                if func is None or func.name in out:
                    continue
                hc = _http_call(call, aw)
                if not hc:
                    continue
                params = [a.arg for a in func.args.args if a.arg not in ("self", "cls")]
                names = {n.id for n in ast.walk(hc[1]) if isinstance(n, ast.Name)}
                mnames = ({n.id for n in ast.walk(hc[2]) if isinstance(n, ast.Name)}
                          if hc[2] is not None else set())
                if not (set(params) & (names | mnames)):
                    continue
                own = _Ctx(s, cls, func, call.lineno)
                if _render(_ev(hc[1], own, w)) and _method_of(hc[0], hc[2], own, w):
                    continue
                out[func.name] = _Wrapper(func.name, cls, params, hc[0], hc[2], hc[1], func, s)
    return out


def _method_of(method: str, method_node, ctx: _Ctx, w: _World) -> str:
    if method:
        return method
    parts = _ev(method_node, ctx, w)
    if len(parts) == 1 and isinstance(parts[0], str) and parts[0].lower() in _VERBS:
        return parts[0].upper()
    return ""


@dataclass
class Extraction:
    facts: list
    unresolved_calls: int = 0
    unresolved_snippets: list = field(default_factory=list)
    files_parsed: set = field(default_factory=set)
    bases: dict = field(default_factory=dict)       # (path, line, method, url) -> base_of(...)


_MEMO: dict = {}
_MEMO_MAX = 64


def _memo_key(kind: str, diff_files: dict, extra=None):
    try:
        return (kind, extra, tuple(sorted((str(k), hash(v or "")) for k, v in
                                          (diff_files or {}).items()
                                          if real_path(str(k)).endswith((".py", ".pyi")))))
    except TypeError as e:
        _log.debug("py_ast_memo_key_failed", error=str(e)[:80])
        return None


def _memo(key, compute):
    """The same party diff is extracted by several gates per finalize (treaty,
    demand, audits, unresolved probe) — parse it once."""
    if key is None:
        return compute()
    if key in _MEMO:
        return _MEMO[key]
    val = compute()
    if len(_MEMO) >= _MEMO_MAX:
        _MEMO.pop(next(iter(_MEMO)))
    _MEMO[key] = val
    return val


def extract_consumer(diff_files: dict, *, skip=None) -> Extraction:
    """Consumer HTTP calls on ADDED lines of the non-context files (memoized)."""
    key = _memo_key("consumer", diff_files, getattr(skip, "__name__", None))
    res = _memo(key, lambda: _extract_consumer(diff_files, skip=skip))
    return Extraction(facts=list(res.facts), unresolved_calls=res.unresolved_calls,
                      unresolved_snippets=list(res.unresolved_snippets),
                      files_parsed=set(res.files_parsed), bases=dict(res.bases))


def _extract_consumer(diff_files: dict, *, skip=None) -> Extraction:
    from .typescript import ExtractedHttpFact  # noqa: PLC0415  (avoid import cycle)
    res = Extraction(facts=[])
    try:
        srcs = _load(diff_files)
        w = _World(srcs)
        wraps = _wrappers(srcs)
        used: set = set()          # wrappers resolved at >=1 call site
        seen: set = set()
        for s in srcs:
            if s.added is None or (skip is not None and skip(s.path)):
                continue
            if s.trees:
                res.files_parsed.add(s.path)
            for tree, off in s.trees:
                for call, aw, cls, func in _walk_calls(tree):
                    line = call.lineno + off
                    end = (getattr(call, "end_lineno", None) or call.lineno) + off
                    if not any(n in s.added for n in range(line, end + 1)):
                        continue
                    ctx = _Ctx(s, cls, func, call.lineno)
                    hc = _http_call(call, aw)
                    method = url = None
                    if hc and func is not None and getattr(wraps.get(func.name), "func", None) is func:
                        continue          # the wrapper's own inner call (path is a param)
                    parts: list = []
                    if hc:
                        method = _method_of(hc[0], hc[2], ctx, w)
                        parts = _ev(hc[1], ctx, w)
                        url = _render(parts)
                    else:
                        wr = wraps.get(_fname(call.func))
                        if wr is None or func is wr.func:
                            continue
                        binds = {}
                        for i, p in enumerate(wr.params):
                            arg = call.args[i] if i < len(call.args) else next(
                                (k.value for k in call.keywords if k.arg == p), None)
                            if arg is not None:
                                binds[p] = _ev(arg, ctx, w)
                        wctx = _Ctx(wr.src, wr.cls, wr.func, 10 ** 9, binds)
                        method = _method_of(wr.method, wr.method_node, wctx, w)
                        parts = _ev(wr.url_node, wctx, w)
                        url = _render(parts)
                        if method and url:
                            used.add(wr.name)
                    if not (method and url):
                        if hc and not (isinstance(call.func, ast.Attribute)
                                       and _clientish(call.func.value)):
                            continue      # awaited non-client .get(key) — not HTTP evidence
                        res.unresolved_calls += 1
                        res.unresolved_snippets.append(f"{s.path}:{line}")
                        continue
                    key = (method, url, s.path, line)
                    if key in seen:
                        continue
                    seen.add(key)
                    b = base_of(parts, call if hc else None, ctx, w)
                    if b:
                        res.bases[key] = b
                    res.facts.append(ExtractedHttpFact(
                        role="consumer", method=method, url=url, file_path=s.path,
                        line_no=line, raw_snippet=(ast.unparse(call) if hasattr(ast, "unparse")
                                                   else "")[:200]))
        for wr in wraps.values():   # a dynamic-path helper never called with a resolvable path
            if wr.name not in used and wr.src.added and wr.func.lineno in wr.src.added:
                res.unresolved_calls += 1
                res.unresolved_snippets.append(f"{wr.src.path}:{wr.func.lineno}")
    except Exception as e:  # noqa: BLE001
        _log.warning("py_ast_consumer_extract_failed", error=str(e)[:200])
    return res


# ── producer side: include()/include_router() mount prefixes ─────────────────

def _django_include_target(call: ast.Call, src: _Src, w: _World):
    if not call.args:
        return None
    t = call.args[0]
    if isinstance(t, ast.Tuple) and t.elts:
        t = t.elts[0]
    if isinstance(t, ast.Constant) and isinstance(t.value, str):
        return w.module(t.value)
    if isinstance(t, ast.Name):
        imp = src.imports.get(t.id)
        if imp:
            mod, nm = imp
            return w.module(mod) if nm else w.module(mod)
    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
        imp = src.imports.get(t.value.id)
        if imp and t.attr == "urlpatterns":
            mod, nm = imp
            return w.module(f"{mod}.{nm}" if nm else mod) or w.module(mod)
    return None


def mount_prefixes(diff_files: dict) -> dict:
    """{(real_path, var|None): [prefix, ...]} — Django urls modules mounted via
    `include()` (var None) and FastAPI routers mounted via
    `include_router(router, prefix=...)` (var = the router variable)."""
    return dict(_memo(_memo_key("mounts", diff_files), lambda: _mount_prefixes(diff_files)))


def _mount_prefixes(diff_files: dict) -> dict:
    from .python import _django_path, _join_url  # noqa: PLC0415
    out: dict = {}
    try:
        srcs = _load(diff_files)
        w = _World(srcs)
        edges: dict = {}           # included path -> [(includer path, route)]
        for s in srcs:
            for tree, _off in s.trees:
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    fn = _fname(node.func)
                    if fn in ("path", "re_path", "url") and len(node.args) >= 2 \
                            and isinstance(node.args[1], ast.Call) \
                            and _fname(node.args[1].func) == "include":
                        tgt = _django_include_target(node.args[1], s, w)
                        route = _render_route(_ev(node.args[0], _Ctx(s), w))
                        if tgt is not None and route is not None and tgt.path != s.path:
                            raw = _django_path(fn, route).strip("/")
                            edges.setdefault((tgt.path, None), []).append((s.path, raw))
                    elif fn == "include_router" and node.args:
                        pref = next((k.value for k in node.keywords if k.arg == "prefix"), None)
                        r = node.args[0]
                        tgt, var = None, ""
                        if isinstance(r, ast.Attribute) and isinstance(r.value, ast.Name):
                            imp = s.imports.get(r.value.id)
                            if imp:
                                mod, nm = imp
                                tgt = w.module(f"{mod}.{nm}" if nm else mod) or w.module(mod)
                            var = r.attr
                        elif isinstance(r, ast.Name):
                            imp = s.imports.get(r.id)
                            if imp:
                                tgt, var = w.module(imp[0]), imp[1] or r.id
                        if tgt is not None and pref is not None and tgt.path != s.path:
                            route = _render_route(_ev(pref, _Ctx(s), w))
                            if route is not None:
                                edges.setdefault((tgt.path, var), []).append(
                                    (s.path, route.strip("/")))

        def prefixes(key, guard):
            if key in guard:
                return [""]
            got = edges.get(key)
            if not got:
                return [""]
            res: list = []
            for includer, route in got:
                for up in prefixes((includer, None), guard | {key}):
                    res.append(_join_url(up, route).strip("/"))
            return res

        for key in edges:
            pf = sorted({p for p in prefixes(key, frozenset()) if p})
            if pf:
                out[key] = pf
    except Exception as e:  # noqa: BLE001
        _log.warning("py_ast_mount_prefixes_failed", error=str(e)[:200])
    return out


def _render_route(parts: list):
    if any(isinstance(p, _Unk) for p in parts):
        return None
    return "".join(parts)


def apply_mounts(facts: list, diff_files: dict) -> list:
    """Prefix producer facts whose file is mounted under include()/include_router."""
    import dataclasses  # noqa: PLC0415
    mounts = mount_prefixes(diff_files)
    if not mounts:
        return facts
    out: list = []
    for f in facts:
        fp = getattr(f, "file_path", "") or ""
        snip = (getattr(f, "raw_snippet", "") or "").lstrip()
        pre = None
        m = re.match(r"@\s*(\w+)\.", snip)
        if m and (fp, m.group(1)) in mounts:
            pre = mounts[(fp, m.group(1))]
        elif re.match(r"(?:path|re_path|url)\s*\(|\w*[Rr]outer\w*\.register\(", snip) \
                and (fp, None) in mounts:
            pre = mounts[(fp, None)]
        if not pre:
            out.append(f)
            continue
        for p in pre:
            url = "/" + p.strip("/") + "/" + (f.url or "").lstrip("/")
            out.append(dataclasses.replace(f, url=re.sub(r"/{2,}", "/", url)))
    return out


__all__ = ["CTX_PREFIX", "Extraction", "apply_mounts", "extract_consumer", "is_ctx",
           "mount_prefixes", "real_path"]
