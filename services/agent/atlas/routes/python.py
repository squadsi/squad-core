"""Python route resolution: Django urlpatterns (+ include, re_path, CBV/FBV
methods), DRF routers (+ @action), FastAPI / Flask (+ include_router /
register_blueprint prefixes)."""
from __future__ import annotations

import ast
import logging
import posixpath
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

from ._common import Route, _join, _slash

_log = logging.getLogger("atlas.routes")

# ---------------------------------------------------------------------------
# Python: Django (+ include), DRF routers, FastAPI, Flask
# ---------------------------------------------------------------------------

_DRF_ACTIONS = {
    "list": ("GET", False), "create": ("POST", False), "retrieve": ("GET", True),
    "update": ("PUT", True), "partial_update": ("PATCH", True), "destroy": ("DELETE", True),
}
_DRF_BASE_ACTIONS = {
    "ModelViewSet": {"list", "create", "retrieve", "update", "partial_update", "destroy"},
    "ReadOnlyModelViewSet": {"list", "retrieve"},
    "ListModelMixin": {"list"}, "CreateModelMixin": {"create"}, "RetrieveModelMixin": {"retrieve"},
    "UpdateModelMixin": {"update", "partial_update"}, "DestroyModelMixin": {"destroy"},
}
_CBV_BASE_METHODS = {
    "ListCreateAPIView": {"GET", "POST"}, "RetrieveUpdateDestroyAPIView": {"GET", "PUT", "PATCH", "DELETE"},
    "ListAPIView": {"GET"}, "CreateAPIView": {"POST"}, "RetrieveAPIView": {"GET"},
    "UpdateAPIView": {"PUT", "PATCH"}, "DestroyAPIView": {"DELETE"},
    "RetrieveUpdateAPIView": {"GET", "PUT", "PATCH"}, "RetrieveDestroyAPIView": {"GET", "DELETE"},
    "TemplateView": {"GET"}, "ListView": {"GET"}, "DetailView": {"GET"}, "RedirectView": {"GET"},
    "FormView": {"GET", "POST"}, "CreateView": {"GET", "POST"}, "UpdateView": {"GET", "POST"},
    "DeleteView": {"GET", "POST"}, "LoginView": {"GET", "POST"}, "LogoutView": {"GET", "POST"},
}
_PY_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
_PY_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _py_modname(rel: str) -> str:
    m = rel[:-3] if rel.endswith(".py") else rel
    m = m.replace("\\", "/").replace("/", ".")
    if m.endswith(".__init__"):
        m = m[: -len(".__init__")]
    return m


@dataclass
class _PyMod:
    rel: str
    mod: str
    tree: ast.Module
    is_pkg: bool = False
    imports: dict = field(default_factory=dict)   # local name -> (module, attr|None)
    classes: dict = field(default_factory=dict)
    funcs: dict = field(default_factory=dict)
    assigns: dict = field(default_factory=dict)   # name -> value expr (last module-level)


def _py_const_str(node) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _py_const_str(node.left), _py_const_str(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def _py_dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _py_dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _py_dotted(node.func)
    return ""


def _django_regex_to_path(rx: str) -> str:
    """'^api/(?P<pk>[0-9]+)/items/?$' -> 'api/{pk}/items/'."""
    s = rx.lstrip("^")
    s = re.sub(r"(\\Z|\$)$", "", s)
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "(":
            depth, j = 0, i
            while j < len(s):
                if s[j] == "\\":
                    j += 2
                    continue
                if s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            grp = s[i:j + 1]
            nm = re.match(r"\(\?P<(\w+)>", grp)
            if nm:
                out.append("{" + nm.group(1) + "}")
            elif grp.startswith("(?:"):
                inner = grp[3:-1]
                out.append(_django_regex_to_path(inner) if "|" not in inner else "{}")
            else:
                out.append("{}")
            i = j + 1
            if i < len(s) and s[i] in "?*+":
                i += 1
            continue
        if c == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if nxt in "dwsDWS":
                out.append("{}")
                i += 2
                while i < len(s) and s[i] in "+*?":
                    i += 1
                continue
            out.append(nxt)
            i += 2
            continue
        if c in "?*+":
            i += 1
            continue
        if c == "[":
            j = s.find("]", i)
            out.append("{}")
            i = (j + 1) if j > 0 else len(s)
            while i < len(s) and s[i] in "+*?":
                i += 1
            continue
        if c == "{":            # {1,3} quantifier
            j = s.find("}", i)
            i = (j + 1) if j > 0 else len(s)
            continue
        out.append(c)
        i += 1
    return re.sub(r"(\{\})+", "{}", "".join(out))


class _PyRepo:
    def __init__(self, files: Mapping[str, str]):
        self.mods: dict[str, _PyMod] = {}
        self.by_mod: dict[str, list[_PyMod]] = {}
        for rel, text in files.items():
            if not rel.endswith(".py"):
                continue
            try:
                tree = ast.parse(text, filename=rel)
            except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
                _log.debug("atlas.routes: unparseable %s: %s", rel, e)
                continue
            pm = _PyMod(rel=rel, mod=_py_modname(rel), tree=tree, is_pkg=rel.endswith("__init__.py"))
            self._index(pm)
            self.mods[rel] = pm
            parts = pm.mod.split(".")
            for k in range(len(parts)):
                self.by_mod.setdefault(".".join(parts[k:]), []).append(pm)

    @staticmethod
    def _index(pm: _PyMod) -> None:
        pkg = pm.mod if pm.is_pkg else pm.mod.rpartition(".")[0]
        for node in pm.tree.body:
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    up = pkg.split(".") if pkg else []
                    if node.level > 1:
                        up = up[: max(0, len(up) - (node.level - 1))]
                    base = ".".join([*up, base] if base else up)
                for a in node.names:
                    pm.imports[a.asname or a.name] = (base, a.name)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        pm.imports[a.asname] = (a.name, None)
                    else:
                        pm.imports[a.name.split(".")[0]] = (a.name.split(".")[0], None)
            elif isinstance(node, ast.ClassDef):
                pm.classes[node.name] = node
            elif isinstance(node, _PY_FUNCS):
                pm.funcs[node.name] = node
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        pm.assigns[t.id] = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                pm.assigns[node.target.id] = node.value

    def module(self, dotted: str, near: Optional[_PyMod] = None) -> Optional[_PyMod]:
        cands = self.by_mod.get(dotted) or []
        if not cands:
            return None
        if len(cands) == 1 or near is None:
            return sorted(cands, key=lambda c: len(c.mod))[0]
        return sorted(cands, key=lambda c: (-len(posixpath.commonprefix([c.rel, near.rel])), len(c.mod)))[0]

    def resolve_name(self, pm: _PyMod, name: str, depth: int = 0):
        """Module-level name -> (module, kind, node); kind in class/func/assign/module."""
        if depth > 6 or pm is None:
            return None
        if name in pm.classes:
            return (pm, "class", pm.classes[name])
        if name in pm.funcs:
            return (pm, "func", pm.funcs[name])
        if name in pm.assigns:
            return (pm, "assign", pm.assigns[name])
        if name in pm.imports:
            mod, attr = pm.imports[name]
            if attr is None:
                tm = self.module(mod, pm)
                return (tm, "module", None) if tm else None
            sub = self.module(f"{mod}.{attr}" if mod else attr, pm)
            tm = self.module(mod, pm) if mod else None
            if tm is not None and tm is not pm:
                r = self.resolve_name(tm, attr, depth + 1)
                if r:
                    return r
            if sub is not None:
                return (sub, "module", None)
        return None

    def resolve_expr(self, pm: _PyMod, expr):
        """Name or module.attr expression -> resolve_name result."""
        if isinstance(expr, ast.Name):
            return self.resolve_name(pm, expr.id)
        if isinstance(expr, ast.Attribute):
            r = self.resolve_expr(pm, expr.value)
            if r and r[1] == "module":
                sub = self.module(f"{r[0].mod}.{expr.attr}", r[0])
                got = self.resolve_name(r[0], expr.attr)
                if got:
                    return got
                if sub is not None:
                    return (sub, "module", None)
        return None

    def class_bases(self, pm: _PyMod, cls: ast.ClassDef, depth: int = 0) -> list[tuple]:
        """[(base_name, module|None, ClassDef|None)] transitively."""
        out = []
        if depth > 8:
            return out
        for b in cls.bases:
            bn = _py_dotted(b).rsplit(".", 1)[-1]
            r = self.resolve_expr(pm, b)
            if r and r[1] == "class" and r[2] is not cls:
                out.append((bn, r[0], r[2]))
                out.extend(self.class_bases(r[0], r[2], depth + 1))
            else:
                out.append((bn, None, None))
        return out


def _py_func_methods(fn) -> Optional[set]:
    for d in getattr(fn, "decorator_list", []):
        dn = _py_dotted(d).rsplit(".", 1)[-1]
        if dn in ("api_view", "require_http_methods") and isinstance(d, ast.Call) and d.args:
            a = d.args[0]
            if isinstance(a, (ast.List, ast.Tuple, ast.Set)):
                ms = {e.value.upper() for e in a.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
                if ms:
                    return ms
        if dn == "api_view":
            return {"GET"}
        if dn in ("require_GET", "require_safe"):
            return {"GET"}
        if dn == "require_POST":
            return {"POST"}
    return None


def _py_class_methods(repo: _PyRepo, cm: _PyMod, cdef: ast.ClassDef) -> set:
    ms = {n.name.upper() for n in cdef.body if isinstance(n, _PY_FUNCS) and n.name in _PY_HTTP_METHODS}
    for bn, _bm, bdef in repo.class_bases(cm, cdef):
        if bdef is not None:
            ms |= {n.name.upper() for n in bdef.body if isinstance(n, _PY_FUNCS) and n.name in _PY_HTTP_METHODS}
        ms |= _CBV_BASE_METHODS.get(bn, set())
    ms.discard("HEAD")
    ms.discard("OPTIONS")
    return ms


def _py_view_methods(repo: _PyRepo, pm: _PyMod, view) -> tuple[set, str]:
    """HTTP methods a Django view expression serves ({'ANY'} when unknown)."""
    if isinstance(view, ast.Call) and isinstance(view.func, ast.Attribute) and view.func.attr == "as_view":
        target = view.func.value
        cname = _py_dotted(target).rsplit(".", 1)[-1]
        if view.args and isinstance(view.args[0], ast.Dict):   # ViewSet.as_view({'get': 'list'})
            ms = {k.value.upper() for k in view.args[0].keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            return (ms or {"ANY"}), cname
        r = repo.resolve_expr(pm, target)
        if r and r[1] == "class":
            return (_py_class_methods(repo, r[0], r[2]) or {"ANY"}), cname
        return {"ANY"}, cname
    leaf = _py_dotted(view).rsplit(".", 1)[-1]
    r = repo.resolve_expr(pm, view) if isinstance(view, (ast.Name, ast.Attribute)) else None
    ms = _py_func_methods(r[2]) if (r and r[1] == "func") else None
    return (ms or {"ANY"}), leaf


def _router_owner(repo: _PyRepo, pm: _PyMod, expr) -> tuple[Optional[_PyMod], str]:
    """router expression (in pm) -> (module defining the router var, var name)."""
    if isinstance(expr, ast.Name):
        if expr.id in pm.assigns:
            return pm, expr.id
        r = repo.resolve_name(pm, expr.id)
        if r and r[1] == "assign":
            for k, v in r[0].assigns.items():
                if v is r[2]:
                    return r[0], k
        return None, ""
    if isinstance(expr, ast.Attribute):
        r = repo.resolve_expr(pm, expr.value)
        if r and r[1] == "module" and expr.attr in r[0].assigns:
            return r[0], expr.attr
    return None, ""


def _drf_router_routes(repo: _PyRepo, pm: _PyMod, router_var: str) -> list[tuple[str, str, int, str, str]]:
    """(method, path, line, handler, file) relative to the router mount point."""
    out = []
    for node in ast.walk(pm.tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "register" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == router_var and len(node.args) >= 2):
            continue
        prefix = _py_const_str(node.args[0])
        if prefix is None:
            continue
        r = repo.resolve_expr(pm, node.args[1])
        actions: set[str] = set()
        extra: list[tuple[str, bool, str, str]] = []
        lookup = "pk"
        file, line = pm.rel, node.lineno
        if r and r[1] == "class":
            cm, cdef = r[0], r[2]
            file, line = cm.rel, cdef.lineno
            bases = repo.class_bases(cm, cdef)
            chain = [cdef] + [bd for _, _, bd in bases if bd is not None]
            for bn, _bm, _bd in bases:
                actions |= _DRF_BASE_ACTIONS.get(bn, set())
            for cd in chain:
                for st in cd.body:
                    if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "lookup_field" for t in st.targets):
                        lookup = _py_const_str(st.value) or lookup
                    if not isinstance(st, _PY_FUNCS):
                        continue
                    if st.name in _DRF_ACTIONS:
                        actions.add(st.name)
                    for d in st.decorator_list:
                        dn = _py_dotted(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1]
                        if dn not in ("action", "detail_route", "list_route"):
                            continue
                        detail = dn == "detail_route"
                        methods = ["GET"]
                        url_path = st.name
                        for kw in (d.keywords if isinstance(d, ast.Call) else []):
                            if kw.arg == "detail" and isinstance(kw.value, ast.Constant):
                                detail = bool(kw.value.value)
                            elif kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                                methods = [e.value.upper() for e in kw.value.elts
                                           if isinstance(e, ast.Constant) and isinstance(e.value, str)] or ["GET"]
                            elif kw.arg == "url_path":
                                url_path = _py_const_str(kw.value) or url_path
                        for mth in methods:
                            extra.append((mth, detail, url_path, st.name))
        else:
            actions = set(_DRF_ACTIONS)   # viewset not resolvable -> assume the model set
        base = prefix.strip("/")
        detail_p = f"{base}/{{{lookup}}}" if base else f"{{{lookup}}}"
        for a in sorted(actions):
            mth, is_detail = _DRF_ACTIONS[a]
            out.append((mth, detail_p if is_detail else base, line, a, file))
        for mth, is_detail, url_path, fn in extra:
            out.append((mth, f"{detail_p if is_detail else base}/{url_path}".strip("/"), line, fn, file))
    return out


def _django_resolve(repo: _PyRepo) -> list[Route]:
    def has_patterns(pm: _PyMod) -> bool:
        return "urlpatterns" in pm.assigns or any(
            isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == "urlpatterns"
            for n in pm.tree.body)
    urlmods = [pm for pm in repo.mods.values() if has_patterns(pm)]
    if not urlmods:
        return []
    root_names: list[str] = []
    for pm in repo.mods.values():
        v = pm.assigns.get("ROOT_URLCONF")
        s = _py_const_str(v) if v is not None else None
        if s:
            root_names.append(s)
    included: set[str] = set()
    routes: list[Route] = []

    def entries_of(pm: _PyMod) -> list:
        out: list = []

        def expand(expr, depth=0):
            if depth > 6:
                return
            if isinstance(expr, (ast.List, ast.Tuple)):
                out.extend(expr.elts)
            elif isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                expand(expr.left, depth + 1)
                expand(expr.right, depth + 1)
            elif isinstance(expr, ast.Name) and expr.id in pm.assigns and expr.id != "urlpatterns":
                expand(pm.assigns[expr.id], depth + 1)
            elif isinstance(expr, ast.Attribute) and expr.attr == "urls":
                out.append(expr)
            elif isinstance(expr, ast.Call) and _py_dotted(expr.func).endswith("format_suffix_patterns") and expr.args:
                expand(expr.args[0], depth + 1)
        for node in pm.tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "urlpatterns" for t in node.targets):
                expand(node.value)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == "urlpatterns":
                expand(node.value)
            elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                  and isinstance(node.value.func, ast.Attribute)
                  and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == "urlpatterns"
                  and node.value.args):
                if node.value.func.attr == "append":
                    out.append(node.value.args[-1])
                elif node.value.func.attr in ("extend", "insert"):
                    expand(node.value.args[-1])
        return out

    def walk(pm: _PyMod, elts: list, prefix: str, stack: tuple, emit: bool):
        for e in elts:
            if isinstance(e, ast.Attribute) and e.attr == "urls":      # router.urls spliced in
                rm, rv = _router_owner(repo, pm, e.value)
                if rm is not None and emit:
                    for mth, p, line, h, f in _drf_router_routes(repo, rm, rv):
                        routes.append(Route(method=mth, path=_slash(prefix + p + "/"), file=f, line=line,
                                            handler=h, owner=rv, stack="python", style="drf"))
                continue
            if not isinstance(e, ast.Call):
                continue
            fname = _py_dotted(e.func).rsplit(".", 1)[-1]
            if fname not in ("path", "re_path", "url") or not e.args:
                continue
            pat = _py_const_str(e.args[0])
            if pat is None:
                continue
            seg = _django_regex_to_path(pat) if fname in ("re_path", "url") else pat
            view = e.args[1] if len(e.args) > 1 else next((k.value for k in e.keywords if k.arg == "view"), None)
            if view is None:
                continue
            newp = prefix + seg
            if isinstance(view, ast.Call) and _py_dotted(view.func).rsplit(".", 1)[-1] == "include" and view.args:
                tgt = view.args[0]
                if isinstance(tgt, ast.Tuple) and tgt.elts:
                    tgt = tgt.elts[0]
                if isinstance(tgt, (ast.List, ast.Tuple)):
                    walk(pm, list(tgt.elts), newp, stack, emit)
                    continue
                if isinstance(tgt, ast.Attribute) and tgt.attr == "urls":
                    walk(pm, [tgt], newp, stack, emit)
                    continue
                if isinstance(tgt, ast.Name) and tgt.id in pm.assigns:
                    v = pm.assigns[tgt.id]
                    if isinstance(v, (ast.List, ast.Tuple)):
                        walk(pm, list(v.elts), newp, stack, emit)
                        continue
                sub = None
                s = _py_const_str(tgt)
                if s:
                    sub = repo.module(s, pm)
                elif isinstance(tgt, (ast.Name, ast.Attribute)):
                    r = repo.resolve_expr(pm, tgt)
                    if r and r[1] == "module":
                        sub = r[0]
                if sub is not None and sub.rel not in stack:
                    included.add(sub.rel)
                    walk(sub, entries_of(sub), newp, stack + (sub.rel,), emit)
                continue
            if not emit:
                continue
            methods, handler = _py_view_methods(repo, pm, view)
            for mth in sorted(methods):
                routes.append(Route(method=mth, path=_slash(newp), file=pm.rel, line=e.lineno,
                                    handler=handler, owner=pm.mod, stack="python", style="django"))

    for pm in urlmods:                    # pass 1: inclusion edges (no emit) -> roots
        walk(pm, entries_of(pm), "", (pm.rel,), False)
    roots: list[_PyMod] = []
    for rn in root_names:
        r = repo.module(rn)
        if r is not None and r not in roots and has_patterns(r):
            roots.append(r)
    if not roots:
        roots = [pm for pm in urlmods if pm.rel not in included]
    for pm in roots:
        walk(pm, entries_of(pm), "", (pm.rel,), True)
    return routes


_PY_APP_CTORS = {"FastAPI": "fastapi", "APIRouter": "fastapi", "Flask": "flask", "Blueprint": "flask",
                 "Quart": "flask"}


def _pyweb_resolve(repo: _PyRepo) -> list[Route]:
    nodes: dict[tuple[str, str], dict] = {}   # (rel, var) -> {fw, ctor, prefix}
    for pm in repo.mods.values():
        for var, val in pm.assigns.items():
            if isinstance(val, ast.Call):
                ctor = _py_dotted(val.func).rsplit(".", 1)[-1]
                if ctor in _PY_APP_CTORS:
                    pref = ""
                    for kw in val.keywords:
                        if kw.arg in ("prefix", "url_prefix"):
                            pref = _py_const_str(kw.value) or ""
                    nodes[(pm.rel, var)] = {"fw": _PY_APP_CTORS[ctor], "ctor": ctor, "prefix": pref}
        # app factories: app = Flask(__name__) / FastAPI() assigned inside create_app()
        for fn in pm.funcs.values():
            for st in ast.walk(fn):
                if not (isinstance(st, ast.Assign) and isinstance(st.value, ast.Call)
                        and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)):
                    continue
                ctor = _py_dotted(st.value.func).rsplit(".", 1)[-1]
                if ctor in _PY_APP_CTORS and (pm.rel, st.targets[0].id) not in nodes:
                    pref = ""
                    for kw in st.value.keywords:
                        if kw.arg in ("prefix", "url_prefix"):
                            pref = _py_const_str(kw.value) or ""
                    nodes[(pm.rel, st.targets[0].id)] = {"fw": _PY_APP_CTORS[ctor], "ctor": ctor, "prefix": pref}
    if not nodes:
        return []

    def node_for(pm: _PyMod, expr) -> Optional[tuple[str, str]]:
        if isinstance(expr, ast.Name) and (pm.rel, expr.id) in nodes:
            return (pm.rel, expr.id)
        mod, var = _router_owner(repo, pm, expr)
        if mod is not None and (mod.rel, var) in nodes:
            return (mod.rel, var)
        return None

    parents: dict[tuple, list[tuple[tuple, Optional[str]]]] = {}
    for pm in repo.mods.values():
        for node in ast.walk(pm.tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            meth = node.func.attr
            if meth not in ("include_router", "register_blueprint", "mount"):
                continue
            parent = node_for(pm, node.func.value)
            if parent is None:
                continue
            pref: Optional[str] = None
            if meth == "mount":
                if len(node.args) < 2:
                    continue
                pref = _py_const_str(node.args[0]) or ""
                child = node_for(pm, node.args[1])
            else:
                if not node.args:
                    continue
                child = node_for(pm, node.args[0])
                for kw in node.keywords:
                    if kw.arg in ("prefix", "url_prefix"):
                        pref = _py_const_str(kw.value)
            if child is None or child == parent:
                continue
            parents.setdefault(child, []).append((parent, pref))

    memo: dict[tuple, list[str]] = {}

    def mounts(key: tuple, stack: tuple = ()) -> list[str]:
        """Absolute prefixes under which node key's OWN routes live."""
        if key in memo:
            return memo[key]
        info = nodes[key]
        own = info["prefix"] or ""
        res: list[str] = []
        for par, edge in parents.get(key, []):
            if par in stack or par == key:
                continue
            for pp in mounts(par, stack + (key,)):
                if info["ctor"] == "Blueprint" and edge is not None:
                    res.append(_join(pp, edge))           # flask: register url_prefix overrides
                else:
                    res.append(_join(_join(pp, edge or ""), own))
        res = sorted(set(res or [own]))[:16]
        if not stack:
            memo[key] = res
        return res

    routes: list[Route] = []
    for pm in repo.mods.values():
        funcs = []
        for node in pm.tree.body:
            if isinstance(node, _PY_FUNCS):
                funcs.append(node)
            elif isinstance(node, ast.ClassDef):
                funcs.extend(sub for sub in node.body if isinstance(sub, _PY_FUNCS))
        for fn in funcs:
            for d in fn.decorator_list:
                if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)):
                    continue
                verb = d.func.attr.lower()
                if verb not in _PY_HTTP_METHODS and verb not in ("route", "api_route"):
                    continue
                key = node_for(pm, d.func.value)
                if key is None:
                    continue
                path = _py_const_str(d.args[0]) if d.args else None
                if path is None:
                    for kw in d.keywords:
                        if kw.arg in ("path", "rule"):
                            path = _py_const_str(kw.value)
                if path is None:
                    continue
                if verb in _PY_HTTP_METHODS:
                    methods = [verb.upper()]
                else:
                    methods = []
                    for kw in d.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                            methods = [e.value.upper() for e in kw.value.elts
                                       if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    methods = methods or ["GET"]
                for pre in mounts(key):
                    for mth in methods:
                        routes.append(Route(method=mth, path=_slash(_join(pre, path)), file=pm.rel, line=fn.lineno,
                                            handler=fn.name, owner=key[1], stack="python", style=nodes[key]["fw"]))
        for node in ast.walk(pm.tree):      # imperative registrations
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("add_api_route", "add_url_rule") and node.args):
                continue
            key = node_for(pm, node.func.value)
            path = _py_const_str(node.args[0]) if key else None
            if path is None:
                continue
            methods, handler = [], ""
            for kw in node.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                    methods = [e.value.upper() for e in kw.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if kw.arg in ("endpoint", "view_func"):
                    handler = _py_dotted(kw.value)
            if len(node.args) > 1 and not handler:
                handler = _py_dotted(node.args[-1])
            for pre in mounts(key):
                for mth in methods or ["GET"]:
                    routes.append(Route(method=mth, path=_slash(_join(pre, path)), file=pm.rel, line=node.lineno,
                                        handler=handler.rsplit(".", 1)[-1], owner=key[1], stack="python",
                                        style=nodes[key]["fw"]))
    return routes
