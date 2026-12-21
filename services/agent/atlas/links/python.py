"""Python endpoint -> table linkage.

Django function views / CBVs / DRF APIViews + ViewSets (incl. inherited mixin
actions, get_queryset / perform_* hooks, serializers + ModelForms .save()),
FastAPI + Flask handlers -> helper functions / service classes / model methods
(bounded depth) -> data access:
  * Django ORM: Model.objects / custom managers / querysets, related managers
    (related_name / <model>_set), select_related / prefetch_related, instance
    save()/delete(), get_object_or_404, Model.objects.raw / cursor.execute
  * SQLAlchemy: session.query(M), select/insert/update/delete(M), session.add /
    delete / merge, session.get(M, ...), Flask-SQLAlchemy M.query
  * raw SQL string literals anywhere on the path
Model -> table: Meta.db_table / __tablename__ > framework convention
(<app_label>_<model> for Django, snake_case for Flask-SQLAlchemy).
Reuses the route resolver's module index (atlas.routes.python._PyRepo).
"""
from __future__ import annotations

import ast
import logging
from dataclasses import dataclass, field
from typing import Optional

from ..routes.python import _DRF_BASE_ACTIONS, _PY_FUNCS, _py_const_str, _py_dotted, _PyMod, _PyRepo
from ._common import MAX_DEPTH, MAX_VISITS, READ, WRITE, Access, EndpointLinks, snake, sql_tables

_log = logging.getLogger("atlas.links.python")

_QS_WRITE = {"create", "update", "delete", "bulk_create", "bulk_update", "get_or_create", "update_or_create",
             "acreate", "aupdate", "adelete", "abulk_create", "abulk_update", "aget_or_create", "aupdate_or_create"}
_QS_RW = {"get_or_create", "update_or_create", "aget_or_create", "aupdate_or_create"}
_QS_ONE = {"get", "first", "last", "latest", "earliest", "aget", "afirst", "alast", "alatest", "aearliest",
           "create", "acreate", "one", "one_or_none", "scalar_one", "scalar_one_or_none", "first_or_404",
           "get_or_404", "scalar"}
_QS_READ = {"all", "filter", "exclude", "get", "first", "last", "latest", "earliest", "count", "exists",
            "values", "values_list", "order_by", "annotate", "aggregate", "distinct", "only", "defer",
            "select_related", "prefetch_related", "in_bulk", "iterator", "none", "using", "reverse",
            "filter_by", "one", "one_or_none", "limit", "offset", "join", "outerjoin", "options", "paginate",
            "first_or_404", "get_or_404", "scalar", "scalars", "aget", "afirst", "alast", "acount", "aexists",
            "aiterator", "aaggregate", "dates", "datetimes", "union", "intersection", "difference",
            "group_by", "having", "where", "with_entities", "all_or_404", "raw"}
_DJ_MODEL_BASES = {"Model", "AbstractUser", "AbstractBaseUser", "PermissionsMixin", "TimeStampedModel",
                   "PolymorphicModel", "MPTTModel", "SoftDeletableModel", "TimeFramedModel", "StatusModel"}
_SA_BASES = {"DeclarativeBase", "DeclarativeBaseNoMeta", "SQLModel"}
_DRF_DEFAULT_OPS = {
    "list": [READ], "retrieve": [READ], "create": [WRITE], "update": [READ, WRITE],
    "partial_update": [READ, WRITE], "destroy": [READ, WRITE],
}
_GENERIC_VIEW_ACTIONS = {
    "ListAPIView": {"GET": "list"}, "RetrieveAPIView": {"GET": "retrieve"}, "CreateAPIView": {"POST": "create"},
    "ListCreateAPIView": {"GET": "list", "POST": "create"},
    "RetrieveUpdateAPIView": {"GET": "retrieve", "PUT": "update", "PATCH": "partial_update"},
    "RetrieveDestroyAPIView": {"GET": "retrieve", "DELETE": "destroy"},
    "RetrieveUpdateDestroyAPIView": {"GET": "retrieve", "PUT": "update", "PATCH": "partial_update", "DELETE": "destroy"},
    "UpdateAPIView": {"PUT": "update", "PATCH": "partial_update"}, "DestroyAPIView": {"DELETE": "destroy"},
    "ListView": {"GET": "list"}, "DetailView": {"GET": "retrieve"}, "CreateView": {"POST": "create"},
    "UpdateView": {"GET": "retrieve", "POST": "update"}, "DeleteView": {"GET": "retrieve", "POST": "destroy", "DELETE": "destroy"},
}
_MIXIN_ACTIONS = {"ListModelMixin": "list", "RetrieveModelMixin": "retrieve", "CreateModelMixin": "create",
                  "UpdateModelMixin": "update", "DestroyModelMixin": "destroy"}
_HOOKS = {"list": ["get_queryset"], "retrieve": ["get_object", "get_queryset"], "create": ["perform_create"],
          "update": ["get_object", "get_queryset", "perform_update"],
          "partial_update": ["get_object", "get_queryset", "perform_update"],
          "destroy": ["get_object", "get_queryset", "perform_destroy"]}
_WRITE_HOOK = {"create": "perform_create", "update": "perform_update", "partial_update": "perform_update",
               "destroy": "perform_destroy"}
_SESSIONISH = ("session", "db", "sess", "dbsession", "db_session", "conn", "connection", "cursor", "engine", "tx",
               "transaction", "s", "uow", "async_session")


@dataclass
class _Model:
    name: str
    pm: _PyMod
    node: ast.ClassDef
    orm: str
    table: str
    rels: dict = field(default_factory=dict)        # attr -> model key (forward + reverse)


def _meta_attr(cls: ast.ClassDef, name: str):
    for st in cls.body:
        if isinstance(st, ast.ClassDef) and st.name == "Meta":
            for s2 in st.body:
                if isinstance(s2, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in s2.targets):
                    return s2.value
    return None


def _class_assign(cls: ast.ClassDef, name: str):
    for st in cls.body:
        if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in st.targets):
            return st.value
        if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == name and st.value is not None:
            return st.value
    return None


class PyIndex:
    def __init__(self, repo: _PyRepo):
        self.repo = repo
        self.models: dict[tuple, _Model] = {}
        self.by_name: dict[str, list[_Model]] = {}
        self.meta_model: dict[tuple, tuple] = {}     # serializer/form class key -> model key
        self._decl_bases: set = set()
        for pm in repo.mods.values():
            for name, v in pm.assigns.items():
                if isinstance(v, ast.Call) and _py_dotted(v.func).rsplit(".", 1)[-1] in ("declarative_base", "as_declarative"):
                    self._decl_bases.add(name)
        for pm in repo.mods.values():
            for cname, cdef in pm.classes.items():
                try:
                    self._classify(pm, cdef)
                except (RecursionError, ValueError) as e:
                    _log.debug("atlas.links py classify skipped %s.%s: %s", pm.rel, cname, e)
                    continue
        for m in list(self.models.values()):
            self._relations(m)
        for pm in repo.mods.values():
            for cname, cdef in pm.classes.items():
                mv = _meta_attr(cdef, "model")
                if mv is not None:
                    mk = self.model_key(pm, mv)
                    if mk:
                        self.meta_model[(pm.rel, cname)] = mk

    def _classify(self, pm: _PyMod, cdef: ast.ClassDef) -> None:
        orm = None
        tablename = _class_assign(cdef, "__tablename__")
        bases = self.repo.class_bases(pm, cdef)
        names = [bn for bn, _m, _d in bases]
        direct = [_py_dotted(b) for b in cdef.bases]
        if any(d in ("models.Model", "db.models.Model") or d.endswith("models.Model") for d in direct) or \
                any(bn in _DJ_MODEL_BASES and bd is None for bn, _m, bd in bases):
            orm = "django"
        if any(bn in self._decl_bases or bn in _SA_BASES or bn == "Base" and bd is not None and
               any(bb in _SA_BASES for bb, _x, _y in self.repo.class_bases(bm, bd)) for bn, bm, bd in bases):
            orm = "sqlalchemy"
        if any(d in ("db.Model",) or d.endswith(".Model") and d.split(".")[0] in ("db", "sa", "database") for d in direct):
            orm = "sqlalchemy"
        if orm is None and tablename is not None:
            orm = "sqlalchemy"
        if orm is None:
            for bn, bm, bd in bases:
                if bd is not None and (bm.rel, bn) in self.models:
                    orm = self.models[(bm.rel, bn)].orm
                    break
        if orm is None:
            return
        if orm == "django":
            ab = _meta_attr(cdef, "abstract")
            if isinstance(ab, ast.Constant) and ab.value is True:
                orm = "django-abstract"
        if orm == "sqlalchemy" and "SQLModel" in names:
            kw = {k.arg: k.value for k in cdef.keywords}
            if not (isinstance(kw.get("table"), ast.Constant) and kw["table"].value is True) and tablename is None:
                return
        table = self._table(pm, cdef, orm, tablename, names)
        if orm == "django-abstract":
            # abstract models carry fields/relations for subclasses but no table
            self.models[(pm.rel, cdef.name)] = _Model(cdef.name, pm, cdef, orm, "")
            return
        m = _Model(cdef.name, pm, cdef, orm, table)
        self.models[(pm.rel, cdef.name)] = m
        self.by_name.setdefault(cdef.name, []).append(m)

    def _table(self, pm: _PyMod, cdef: ast.ClassDef, orm: str, tablename, base_names: list) -> str:
        if orm.startswith("django"):
            dt = _py_const_str(_meta_attr(cdef, "db_table")) if _meta_attr(cdef, "db_table") is not None else None
            if dt:
                return dt
            al = _meta_attr(cdef, "app_label")
            app = _py_const_str(al) if al is not None else None
            if not app:
                parts = pm.rel.split("/")
                if len(parts) >= 2 and parts[-2] == "models":
                    app = parts[-3] if len(parts) >= 3 else "app"
                else:
                    app = parts[-2] if len(parts) >= 2 else "app"
            return f"{app.lower()}_{cdef.name.lower()}"
        if tablename is not None:
            s = _py_const_str(tablename)
            if s:
                return s
        if "SQLModel" in base_names:
            return cdef.name.lower()
        return snake(cdef.name)

    def model_key(self, pm: _PyMod, expr) -> Optional[tuple]:
        if expr is None:
            return None
        s = _py_const_str(expr)
        if s is not None:
            nm = s.rsplit(".", 1)[-1]
            ms = self.by_name.get(nm) or []
            if len(ms) >= 1:
                near = [m for m in ms if m.pm is pm]
                m = (near or ms)[0]
                return (m.pm.rel, m.name)
            return None
        if isinstance(expr, (ast.Name, ast.Attribute)):
            r = self.repo.resolve_expr(pm, expr)
            if r and r[1] == "class" and (r[0].rel, r[2].name) in self.models:
                return (r[0].rel, r[2].name)
            nm = _py_dotted(expr).rsplit(".", 1)[-1]
            if pm.rel and (pm.rel, nm) in self.models:
                return (pm.rel, nm)
            ms = self.by_name.get(nm) or []
            if len(ms) == 1:
                return (ms[0].pm.rel, ms[0].name)
        return None

    def _relations(self, m: _Model) -> None:
        for st in m.node.body:
            if not isinstance(st, (ast.Assign, ast.AnnAssign)):
                continue
            tgt = st.targets[0] if isinstance(st, ast.Assign) else st.target
            val = st.value
            if not isinstance(tgt, ast.Name) or not isinstance(val, ast.Call):
                continue
            fn = _py_dotted(val.func).rsplit(".", 1)[-1]
            if fn in ("ForeignKey", "OneToOneField", "ManyToManyField", "ParentalKey", "TreeForeignKey"):
                target = val.args[0] if val.args else next((k.value for k in val.keywords if k.arg == "to"), None)
                if isinstance(target, ast.Constant) and target.value == "self":
                    tk = (m.pm.rel, m.name)
                else:
                    tk = self.model_key(m.pm, target)
                if not tk:
                    continue
                m.rels[tgt.id] = tk
                rn = next((_py_const_str(k.value) for k in val.keywords if k.arg == "related_name"), None)
                if rn != "+" and tk in self.models:
                    self.models[tk].rels.setdefault(rn or f"{m.name.lower()}_set", (m.pm.rel, m.name))
            elif fn in ("relationship", "relation"):
                target = val.args[0] if val.args else None
                tk = self.model_key(m.pm, target)
                if tk:
                    m.rels[tgt.id] = tk

    def model(self, key) -> Optional[_Model]:
        m = self.models.get(key)
        if m is None or m.orm == "django-abstract":
            return None
        return m

    def view_model(self, pm: _PyMod, cdef: ast.ClassDef) -> Optional[tuple]:
        chain = [(pm, cdef)] + [(bm, bd) for _bn, bm, bd in self.repo.class_bases(pm, cdef) if bd is not None]
        for cm, cd in chain:
            q = _class_assign(cd, "queryset")
            if q is not None:
                k = self._qs_model(cm, q)
                if k:
                    return k
            mv = _class_assign(cd, "model")
            if mv is not None:
                k = self.model_key(cm, mv)
                if k:
                    return k
            sc = _class_assign(cd, "serializer_class") or _class_assign(cd, "form_class")
            if sc is not None:
                r = self.repo.resolve_expr(cm, sc)
                if r and r[1] == "class" and (r[0].rel, r[2].name) in self.meta_model:
                    return self.meta_model[(r[0].rel, r[2].name)]
        return None

    def _qs_model(self, pm: _PyMod, expr) -> Optional[tuple]:
        node = expr
        while isinstance(node, (ast.Call, ast.Attribute)):
            node = node.func if isinstance(node, ast.Call) else node.value
        if isinstance(node, ast.Name):
            return self.model_key(pm, node)
        return None


# ---------------------------------------------------------------------------
# abstract values
# ---------------------------------------------------------------------------
# ("model", key) model class | ("mgr", key) manager/queryset | ("inst", key) instance
# ("ser", key|None) serializer/form instance | ("serc", key|None, (pm, cdef)) serializer/form class
# ("obj", pm, cdef) instance of an in-repo class | ("cls", pm, cdef) in-repo class
# ("func", pm, def) | ("module", pm) | ("stmt", key, op) | ("session",)


class _Ctx:
    def __init__(self, pm: _PyMod, fn, selfv, depth: int, via: tuple, view_key=None, view_cls=None):
        self.pm = pm
        self.fn = fn
        self.selfv = selfv
        self.depth = depth
        self.via = via
        self.env: dict = {}
        self.ret = None
        self.view_key = view_key
        self.view_cls = view_cls


class _Analyzer:
    def __init__(self, idx: PyIndex):
        self.idx = idx
        self.repo = idx.repo

    def run(self, res: EndpointLinks, starts: list) -> None:
        self.res = res
        self.visits = 0
        self.memo: dict = {}
        self.suppress: set = set()
        for pm, fn, selfv, view_key, view_cls in starts:
            self.call_func(pm, fn, selfv, 0, (), [], {}, view_key, view_cls)

    # -- recording --------------------------------------------------------
    def rec(self, key, op: str, ctx: _Ctx, node, conf: float = 1.0, source: str = "") -> None:
        m = self.idx.model(key) if key else None
        if m is None:
            return
        self.res.add(Access(table=m.table, op=op, file=ctx.pm.rel, line=getattr(node, "lineno", 0) or 0,
                            confidence=conf, entity=m.name, source=source or ("django" if m.orm.startswith("django") else "sqlalchemy"),
                            via=ctx.via))

    def rec_sql(self, sql: str, ctx: _Ctx, line: int) -> None:
        for table, op in sql_tables(sql):
            ent = ""
            for m in self.idx.models.values():
                if m.table and m.table.lower() == table.lower():
                    ent = m.name
                    break
            self.res.add(Access(table=table, op=op, file=ctx.pm.rel, line=line, confidence=0.95, entity=ent,
                                source="sql", via=ctx.via))

    # -- functions --------------------------------------------------------
    def call_func(self, pm: _PyMod, fn, selfv, depth: int, via: tuple, args: list, kwargs: dict,
                  view_key=None, view_cls=None):
        if depth > MAX_DEPTH:
            self.res.note_unresolved(f"depth>{MAX_DEPTH}:{fn.name}")
            return None
        mkey = (pm.rel, fn.lineno, fn.name, selfv[0] if selfv else None,
                selfv[1] if selfv and selfv[0] in ("inst", "mgr") else None)
        if mkey in self.memo:
            return self.memo[mkey]
        if self.visits >= MAX_VISITS:
            return None
        self.visits += 1
        self.memo[mkey] = None
        owner = ""
        if selfv and selfv[0] in ("obj", "cls"):
            owner = selfv[2].name + "."
        elif selfv and selfv[0] == "inst":
            owner = selfv[1][1] + "."
        ctx = _Ctx(pm, fn, selfv, depth, via + (owner + fn.name,), view_key, view_cls)
        a = fn.args
        params = [p.arg for p in a.posonlyargs + a.args]
        if params and selfv is not None and params[0] in ("self", "cls"):
            ctx.env[params[0]] = selfv
            params = params[1:]
        for p, v in zip(params, args):
            if v is not None:
                ctx.env[p] = v
        for k, v in kwargs.items():
            if v is not None:
                ctx.env[k] = v
        for p in a.posonlyargs + a.args + a.kwonlyargs:
            if p.arg not in ctx.env and p.annotation is not None:
                v = self.annot(pm, p.annotation)
                if v is not None:
                    ctx.env[p.arg] = v
        self.block(fn.body, ctx)
        self.sql_scan(fn, ctx)
        self.memo[mkey] = ctx.ret
        return ctx.ret

    def annot(self, pm: _PyMod, ann):
        if isinstance(ann, ast.Subscript):
            ann = ann.value if _py_dotted(ann.value).rsplit(".", 1)[-1] not in ("Optional", "List", "list", "Annotated") else ann.slice
            if isinstance(ann, ast.Tuple) and ann.elts:
                ann = ann.elts[0]
        d = _py_dotted(ann).rsplit(".", 1)[-1] if isinstance(ann, (ast.Name, ast.Attribute)) else ""
        if d in ("Session", "AsyncSession", "scoped_session"):
            return ("session",)
        k = self.idx.model_key(pm, ann) if isinstance(ann, (ast.Name, ast.Attribute)) else None
        if k:
            return ("inst", k)
        if isinstance(ann, (ast.Name, ast.Attribute)):
            r = self.repo.resolve_expr(pm, ann)
            if r and r[1] == "class":
                return ("obj", r[0], r[2])
        return None

    def sql_scan(self, fn, ctx: _Ctx) -> None:
        docs = set()
        for node in ast.walk(fn):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body and \
                    isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                docs.add(id(node.body[0].value))
        for node in ast.walk(fn):
            if id(node) in docs:
                continue
            if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                s = _py_const_str(node)
                if s is None and isinstance(node, ast.JoinedStr):
                    s = "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "x" for v in node.values)
                if s and len(s) >= 12:
                    self.rec_sql(s, ctx, node.lineno)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id.isupper():
                v = ctx.pm.assigns.get(node.id)
                s = _py_const_str(v) if v is not None else None
                if s:
                    self.rec_sql(s, ctx, node.lineno)

    # -- statements -------------------------------------------------------
    def block(self, stmts: list, ctx: _Ctx) -> None:
        for st in stmts:
            try:
                self.stmt(st, ctx)
            except RecursionError as e:
                _log.debug("atlas.links py statement too deep in %s: %s", ctx.pm.rel, e)
                continue

    def stmt(self, st, ctx: _Ctx) -> None:
        if isinstance(st, ast.Assign):
            v = self.ev(st.value, ctx)
            for t in st.targets:
                self.bind(t, v, ctx)
        elif isinstance(st, ast.AnnAssign):
            v = self.ev(st.value, ctx) if st.value is not None else None
            if v is None and st.annotation is not None:
                v = self.annot(ctx.pm, st.annotation)
            self.bind(st.target, v, ctx)
        elif isinstance(st, ast.AugAssign):
            self.ev(st.value, ctx)
            self.ev(st.target, ctx)
        elif isinstance(st, (ast.For, ast.AsyncFor)):
            v = self.ev(st.iter, ctx)
            if v and v[0] == "mgr":
                v = ("inst", v[1])
            self.bind(st.target, v, ctx)
            self.block(st.body, ctx)
            self.block(st.orelse, ctx)
        elif isinstance(st, (ast.If, ast.While)):
            self.ev(st.test, ctx)
            self.block(st.body, ctx)
            self.block(st.orelse, ctx)
        elif isinstance(st, (ast.With, ast.AsyncWith)):
            for it in st.items:
                v = self.ev(it.context_expr, ctx)
                if it.optional_vars is not None:
                    self.bind(it.optional_vars, v, ctx)
            self.block(st.body, ctx)
        elif isinstance(st, ast.Try) or type(st).__name__ == "TryStar":
            self.block(st.body, ctx)
            for h in st.handlers:
                self.block(h.body, ctx)
            self.block(st.orelse, ctx)
            self.block(st.finalbody, ctx)
        elif isinstance(st, ast.Return):
            if st.value is not None:
                v = self.ev(st.value, ctx)
                if v is not None and ctx.ret is None:
                    ctx.ret = v
        elif isinstance(st, ast.Expr):
            self.ev(st.value, ctx)
        elif isinstance(st, ast.Match) if hasattr(ast, "Match") else False:
            self.ev(st.subject, ctx)
            for c in st.cases:
                self.block(c.body, ctx)
        elif isinstance(st, _PY_FUNCS):
            ctx.env[st.name] = ("func", ctx.pm, st)
        elif isinstance(st, ast.Delete):
            for t in st.targets:
                self.ev(t, ctx)

    def bind(self, t, v, ctx: _Ctx) -> None:
        if isinstance(t, ast.Name):
            if v is not None:
                ctx.env[t.id] = v
            else:
                ctx.env.pop(t.id, None)
        elif isinstance(t, (ast.Tuple, ast.List)) and t.elts:
            # obj, created = M.objects.get_or_create(...)
            if v is not None and v[0] in ("inst", "mgr"):
                self.bind(t.elts[0], ("inst", v[1]), ctx)
            for e in t.elts[1:]:
                self.bind(e, None, ctx)

    # -- expressions ------------------------------------------------------
    def ev(self, node, ctx: _Ctx):
        if node is None:
            return None
        if isinstance(node, ast.Await):
            return self.ev(node.value, ctx)
        if isinstance(node, ast.Name):
            return self.name(node.id, ctx)
        if isinstance(node, ast.Attribute):
            base = self.ev(node.value, ctx)
            return self.attr(base, node.attr, ctx, node)
        if isinstance(node, ast.Call):
            return self.call(node, ctx)
        if isinstance(node, (ast.Lambda,)):
            return None
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for g in node.generators:
                v = self.ev(g.iter, ctx)
                if v and v[0] == "mgr":
                    self.bind(g.target, ("inst", v[1]), ctx)
            for ch in ast.iter_child_nodes(node):
                if not isinstance(ch, ast.comprehension):
                    self.ev(ch, ctx)
            return None
        if isinstance(node, ast.Subscript):
            v = self.ev(node.value, ctx)
            self.ev(node.slice, ctx)
            if v and v[0] == "mgr":
                return v if isinstance(node.slice, ast.Slice) else ("inst", v[1])
            return None
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.expr):
                self.ev(ch, ctx)
        return None

    def name(self, nm: str, ctx: _Ctx):
        if nm in ctx.env:
            return ctx.env[nm]
        r = self.repo.resolve_name(ctx.pm, nm)
        if r is None:
            r = _star_lookup(self.repo, ctx.pm, nm, set())
        if r is None:
            if nm in self.idx.by_name and len(self.idx.by_name[nm]) == 1:
                m = self.idx.by_name[nm][0]
                return ("model", (m.pm.rel, m.name))
            if nm.lower() in _SESSIONISH:
                return ("session",)
            return None
        return self.resolved(r)

    def resolved(self, r):
        pm, kind, node = r
        if kind == "class":
            k = (pm.rel, node.name)
            if k in self.idx.models:
                return ("model", k)
            if k in self.idx.meta_model or _class_assign(node, "Meta") is not None:
                return ("serc", self.idx.meta_model.get(k), (pm, node))
            return ("cls", pm, node)
        if kind == "func":
            return ("func", pm, node)
        if kind == "module":
            return ("module", pm)
        if kind == "assign":
            if isinstance(node, ast.Call):
                fn = _py_dotted(node.func).rsplit(".", 1)[-1]
                if fn in ("sessionmaker", "scoped_session", "SQLAlchemy", "Session", "create_engine", "connect"):
                    return ("session",)
                rr = self.repo.resolve_expr(pm, node.func) if isinstance(node.func, (ast.Name, ast.Attribute)) else None
                if rr and rr[1] == "class":
                    if (rr[0].rel, rr[2].name) in self.idx.models:
                        return ("inst", (rr[0].rel, rr[2].name))
                    return ("obj", rr[0], rr[2])
        return None

    def attr(self, base, a: str, ctx: _Ctx, node):
        if base is None:
            return None
        k = base[0]
        if k == "model":
            m = self.idx.models.get(base[1])
            if a in ("objects", "_default_manager", "_base_manager", "query", "all_objects", "active",
                     "published", "available") or (m is not None and _class_assign(m.node, a) is not None and
                                                    isinstance(_class_assign(m.node, a), ast.Call) and
                                                    "Manager" in _py_dotted(_class_assign(m.node, a).func)):
                return ("mgr", base[1])
            if m is not None and a in m.rels:
                return None
            return None
        if k == "inst":
            m = self.idx.models.get(base[1])
            if m is not None and a in m.rels:
                tgt = m.rels[a]
                # reverse / m2m managers behave like querysets; forward FKs are instances
                if a.endswith("_set") or self._is_reverse_or_m2m(m, a):
                    return ("mgr", tgt)
                return ("inst", tgt)
            return None
        if k in ("obj", "cls"):
            pm, cdef = base[1], base[2]
            if a == "request":
                return None
            if a in ("queryset",) and ctx.view_key:
                return ("mgr", ctx.view_key)
            v = _class_assign(cdef, a)
            if v is not None:
                sub = _Ctx(pm, ctx.fn, None, ctx.depth, ctx.via)
                return self.ev(v, sub) if not isinstance(v, ast.Call) or True else None
            for _bn, bm, bd in self.repo.class_bases(pm, cdef):
                if bd is not None:
                    v = _class_assign(bd, a)
                    if v is not None:
                        return self.ev(v, _Ctx(bm, ctx.fn, None, ctx.depth, ctx.via))
            return None
        if k == "module":
            r = self.repo.resolve_name(base[1], a)
            if r is None:
                sub = self.repo.module(f"{base[1].mod}.{a}", base[1])
                return ("module", sub) if sub else None
            return self.resolved(r)
        if k == "session" and a in ("session",):
            return base
        if k == "ser" and a in ("instance", "validated_data"):
            return ("inst", base[1]) if a == "instance" and base[1] else None
        return None

    def _is_reverse_or_m2m(self, m: _Model, a: str) -> bool:
        for st in m.node.body:
            if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == a for t in st.targets):
                return isinstance(st.value, ast.Call) and _py_dotted(st.value.func).rsplit(".", 1)[-1] == "ManyToManyField"
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == a:
                return isinstance(st.value, ast.Call) and "relationship" in _py_dotted(st.value.func) and \
                    any(k.arg == "uselist" and isinstance(k.value, ast.Constant) and k.value.value is False for k in st.value.keywords) is False
        return True       # not declared on this model -> reverse accessor (related_name)

    def call(self, node: ast.Call, ctx: _Ctx):
        argv = [self.ev(a, ctx) for a in node.args]
        kwv = {k.arg: self.ev(k.value, ctx) for k in node.keywords if k.arg}
        for k in node.keywords:
            if not k.arg:
                self.ev(k.value, ctx)
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("update", "delete", "aupdate", "adelete"):
            inner = f.value
            while isinstance(inner, (ast.Call, ast.Attribute)):
                if isinstance(inner, ast.Call):
                    self.suppress.add(id(inner))
                    inner = inner.func
                else:
                    inner = inner.value
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Call) and isinstance(f.value.func, ast.Name) and f.value.func.id == "super":
                return self.super_call(f.attr, node, ctx, argv, kwv)
            base = self.ev(f.value, ctx)
            return self.method(base, f.attr, node, ctx, argv, kwv, f.value)
        if isinstance(f, ast.Name):
            fnm = f.id
            v = self.name(fnm, ctx)
            if v is None:
                if fnm in ("get_object_or_404", "aget_object_or_404", "get_list_or_404", "aget_list_or_404") and node.args:
                    a0 = argv[0]
                    key = a0[1] if a0 and a0[0] in ("model", "mgr") else None
                    if key:
                        self.rec(key, READ, ctx, node)
                        return ("inst", key) if "object" in fnm else ("mgr", key)
                if fnm in ("select", "insert", "update", "delete") and argv:
                    a0 = argv[0]
                    if a0 and a0[0] in ("model", "inst", "mgr"):
                        op = READ if fnm == "select" else WRITE
                        self.rec(a0[1], op, ctx, node, source="sqlalchemy")
                        return ("stmt", a0[1], op)
                if fnm in ("text",) or fnm in ("raw",):
                    return None
                return None
            return self.invoke(v, node, ctx, argv, kwv)
        self.ev(f, ctx)
        return None

    def invoke(self, v, node, ctx: _Ctx, argv, kwv):
        k = v[0]
        if k == "model":
            return ("inst", v[1])
        if k == "serc":
            return ("ser", v[1], v[2])
        if k == "cls":
            return ("obj", v[1], v[2])
        if k == "func":
            return self.call_func(v[1], v[2], None, ctx.depth + 1, ctx.via, argv, kwv)
        return None

    def super_call(self, a: str, node, ctx: _Ctx, argv, kwv):
        sv = ctx.selfv
        if not sv or sv[0] != "obj":
            return None
        pm, cdef = sv[1], sv[2]
        for _bn, bm, bd in self.repo.class_bases(pm, cdef):
            if bd is not None:
                for st in bd.body:
                    if isinstance(st, _PY_FUNCS) and st.name == a:
                        return self.call_func(bm, st, sv, ctx.depth + 1, ctx.via, argv, kwv, ctx.view_key, ctx.view_cls)
        # library default (DRF / Django generic)
        return self.default_action(a, ctx, node)

    def default_action(self, a: str, ctx: _Ctx, node):
        key = ctx.view_key
        if not key:
            return None
        if a in _DRF_DEFAULT_OPS:
            for op in _DRF_DEFAULT_OPS[a]:
                self.rec(key, op, ctx, node, conf=0.9)
            return None
        if a in ("get_queryset",):
            self.rec(key, READ, ctx, node, conf=0.9)
            return ("mgr", key)
        if a == "get_object":
            self.rec(key, READ, ctx, node, conf=0.9)
            return ("inst", key)
        if a in ("perform_create", "perform_update", "form_valid", "save"):
            self.rec(key, WRITE, ctx, node, conf=0.9)
            return None
        if a == "perform_destroy":
            self.rec(key, WRITE, ctx, node, conf=0.9)
            return None
        return None

    def method(self, base, a: str, node, ctx: _Ctx, argv, kwv, recv):
        if base is None:
            dotted = _py_dotted(recv).lower()
            last = dotted.rsplit(".", 1)[-1]
            if last in _SESSIONISH or dotted.endswith("session") or dotted.endswith("db.session"):
                base = ("session",)
            else:
                if isinstance(recv, (ast.Name, ast.Attribute)) and a not in ("append", "get", "items", "keys", "values",
                                                                             "format", "join", "split", "strip"):
                    root = recv
                    while isinstance(root, ast.Attribute):
                        root = root.value
                    if isinstance(root, ast.Name) and root.id in ctx.pm.imports:
                        mod, _attr = ctx.pm.imports[root.id]
                        if mod and self.repo.module(mod.split(".")[0]) is not None and \
                                any(t in dotted for t in ("repo", "service", "crud", "dao", "store", "manager")):
                            self.res.note_unresolved(f"{dotted}.{a}")
                return None
        k = base[0]
        if k == "mgr":
            key = base[1]
            if a in _QS_WRITE:
                self.rec(key, WRITE, ctx, node)
                if a in _QS_RW:
                    self.rec(key, READ, ctx, node)
                return ("inst", key) if a in _QS_ONE or a in _QS_RW else None
            if a in ("select_related", "prefetch_related", "options", "joinedload"):
                self.rec(key, READ, ctx, node)
                m = self.idx.models.get(key)
                for arg in node.args:
                    s = _py_const_str(arg)
                    if s and m is not None:
                        first = s.split("__")[0]
                        if first in m.rels:
                            self.rec(m.rels[first], READ, ctx, node, conf=0.9)
                return ("mgr", key)
            if a in _QS_READ or a.startswith("a") and a[1:] in _QS_READ:
                if id(node) not in self.suppress:
                    self.rec(key, READ, ctx, node)
                if a in _QS_ONE:
                    return ("inst", key)
                if a in ("count", "exists", "aggregate", "acount", "aexists", "aaggregate", "values", "values_list"):
                    return None
                return ("mgr", key)
            if a in ("add", "remove", "clear", "set"):
                self.rec(key, WRITE, ctx, node, conf=0.9)
                return None
            # custom manager / queryset method
            m = self.idx.models.get(key)
            fn = self._find_method(m.pm, m.node, a) if m else None
            if fn is not None:
                return self.call_func(fn[0], fn[1], ("mgr", key), ctx.depth + 1, ctx.via, argv, kwv)
            self.rec(key, READ, ctx, node, conf=0.8)
            return ("mgr", key)
        if k == "inst":
            key = base[1]
            if a in ("save", "asave", "delete", "adelete"):
                self.rec(key, WRITE, ctx, node)
                return None
            if a in ("refresh_from_db", "arefresh_from_db"):
                self.rec(key, READ, ctx, node)
                return None
            m = self.idx.models.get(key)
            fn = self._find_method(m.pm, m.node, a) if m else None
            if fn is not None:
                return self.call_func(fn[0], fn[1], base, ctx.depth + 1, ctx.via, argv, kwv)
            return None
        if k == "model":
            m = self.idx.models.get(base[1])
            fn = self._find_method(m.pm, m.node, a) if m else None
            if fn is not None:
                return self.call_func(fn[0], fn[1], ("mgr", base[1]), ctx.depth + 1, ctx.via, argv, kwv)
            if a in ("create",) and m is not None:
                self.rec(base[1], WRITE, ctx, node)
            return None
        if k == "ser":
            key, scls = base[1], base[2]
            if a == "save":
                if scls is not None:
                    pm, cdef = scls
                    for hook in ("create", "update"):
                        fn = self._find_method(pm, cdef, hook)
                        if fn is not None:
                            self.call_func(fn[0], fn[1], ("obj", pm, cdef), ctx.depth + 1, ctx.via, [], {})
                if key:
                    self.rec(key, WRITE, ctx, node)
                return ("inst", key) if key else None
            return None
        if k in ("obj", "cls"):
            pm, cdef = base[1], base[2]
            fn = self._find_method(pm, cdef, a)
            if fn is not None:
                return self.call_func(fn[0], fn[1], ("obj", fn[2], fn[3]) if k == "obj" else ("cls", fn[2], fn[3]),
                                      ctx.depth + 1, ctx.via, argv, kwv, ctx.view_key, ctx.view_cls)
            if ctx.view_key and base is ctx.selfv:
                if a == "get_serializer" or a == "get_form":
                    sc = ctx.view_cls
                    return ("ser", ctx.view_key, None)
                return self.default_action(a, ctx, node)
            return None
        if k == "module":
            r = self.repo.resolve_name(base[1], a)
            if r is None:
                return None
            v = self.resolved(r)
            return self.invoke(v, node, ctx, argv, kwv) if v else None
        if k == "session":
            if a in ("query",) and argv:
                for v in argv:
                    if v and v[0] in ("model", "inst"):
                        self.rec(v[1], READ, ctx, node, source="sqlalchemy")
                        return ("mgr", v[1])
                return None
            if a in ("add", "add_all", "delete", "merge") and argv:
                v = argv[0]
                if v and v[0] in ("inst", "model"):
                    self.rec(v[1], WRITE, ctx, node, source="sqlalchemy")
                elif v and v[0] == "mgr":
                    self.rec(v[1], WRITE, ctx, node, source="sqlalchemy")
                return None
            if a in ("get",) and argv:
                v = argv[0]
                if v and v[0] == "model":
                    self.rec(v[1], READ, ctx, node, source="sqlalchemy")
                    return ("inst", v[1])
                return None
            if a in ("execute", "scalars", "scalar", "exec"):
                v = argv[0] if argv else None
                if v and v[0] == "stmt":
                    return ("mgr", v[1]) if v[2] == READ else None
                return None
            return None
        if k == "stmt":
            return base
        return None

    def _find_method(self, pm: _PyMod, cdef: ast.ClassDef, name: str):
        for st in cdef.body:
            if isinstance(st, _PY_FUNCS) and st.name == name:
                return (pm, st, pm, cdef)
        for _bn, bm, bd in self.repo.class_bases(pm, cdef):
            if bd is not None:
                for st in bd.body:
                    if isinstance(st, _PY_FUNCS) and st.name == name:
                        return (bm, st, pm, cdef)
        return None


def resolve_any(repo: _PyRepo, pm: _PyMod, expr, depth: int = 0):
    """resolve_expr + 'from x import *' chains + (last resort) a unique /
    nearest top-level definition of the same name in the repo."""
    r = repo.resolve_expr(pm, expr) if isinstance(expr, (ast.Name, ast.Attribute)) else None
    if r:
        return r
    leaf = _py_dotted(expr).rsplit(".", 1)[-1] if isinstance(expr, (ast.Name, ast.Attribute)) else ""
    if not leaf or depth > 3:
        return None
    if isinstance(expr, ast.Attribute):
        base = resolve_any(repo, pm, expr.value, depth + 1)
        if base and base[1] == "module":
            got = _star_lookup(repo, base[0], leaf, set())
            if got:
                return got
    got = _star_lookup(repo, pm, leaf, set())
    if got:
        return got
    cands = []
    for m in repo.mods.values():
        if leaf in m.classes:
            cands.append((m, "class", m.classes[leaf]))
        elif leaf in m.funcs:
            cands.append((m, "func", m.funcs[leaf]))
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    import posixpath as _pp
    cands.sort(key=lambda c: -len(_pp.commonprefix([c[0].rel, pm.rel])))
    best = len(_pp.commonprefix([cands[0][0].rel, pm.rel]))
    if best > len(_pp.commonprefix([cands[1][0].rel, pm.rel])):
        return cands[0]
    return None


def _star_lookup(repo: _PyRepo, pm: _PyMod, name: str, seen: set):
    if pm is None or pm.rel in seen or len(seen) > 12:
        return None
    seen.add(pm.rel)
    r = repo.resolve_name(pm, name)
    if r:
        return r
    for node in pm.tree.body:
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            pkg = pm.mod if pm.is_pkg else pm.mod.rpartition(".")[0]
            base = node.module or ""
            if node.level:
                up = pkg.split(".") if pkg else []
                if node.level > 1:
                    up = up[: max(0, len(up) - (node.level - 1))]
                base = ".".join([*up, base] if base else up)
            sub = repo.module(base, pm)
            got = _star_lookup(repo, sub, name, seen) if sub is not None else None
            if got:
                return got
    return None


# ---------------------------------------------------------------------------
# routes -> handler entry points
# ---------------------------------------------------------------------------

def _func_at(pm: _PyMod, line: int, name: str):
    best = None
    for node in ast.walk(pm.tree):
        if isinstance(node, _PY_FUNCS) and node.name == name:
            if getattr(node, "lineno", 0) == line or any(getattr(d, "lineno", 0) == line for d in node.decorator_list):
                return node
            best = best or node
    return best


def _class_at(pm: _PyMod, line: int, name: str = ""):
    for node in ast.walk(pm.tree):
        if isinstance(node, ast.ClassDef) and (node.lineno == line or (name and node.name == name)):
            return node
    return None


def _cbv_actions(an: _Analyzer, pm: _PyMod, cdef: ast.ClassDef, method: str, mapping: Optional[dict]) -> list[str]:
    m = method.upper()
    if mapping:
        return [mapping[m.lower()]] if m.lower() in mapping else list(mapping.values())
    own = {st.name for st in cdef.body if isinstance(st, _PY_FUNCS)}
    for _bn, _bm, bd in an.repo.class_bases(pm, cdef):
        if bd is not None:
            own |= {st.name for st in bd.body if isinstance(st, _PY_FUNCS)}
    if m == "ANY":
        hs = [h for h in ("get", "post", "put", "patch", "delete") if h in own]
        return hs or ["get"]
    if m.lower() in own:
        return [m.lower()]
    for bn, _bm, _bd in an.repo.class_bases(pm, cdef):
        acts = _GENERIC_VIEW_ACTIONS.get(bn)
        if acts and m in acts:
            return [acts[m]]
    for bn, _bm, _bd in an.repo.class_bases(pm, cdef):
        if bn in _MIXIN_ACTIONS:
            a = _MIXIN_ACTIONS[bn]
            if (m == "GET" and a in ("list", "retrieve")) or (m == "POST" and a == "create") or \
                    (m in ("PUT", "PATCH") and a == "update") or (m == "DELETE" and a == "destroy"):
                return [a]
    return [m.lower()]


def _run_class_action(an: _Analyzer, res: EndpointLinks, pm: _PyMod, cdef: ast.ClassDef, action: str) -> None:
    view_key = an.idx.view_model(pm, cdef)
    selfv = ("obj", pm, cdef)
    fn = an._find_method(pm, cdef, action)
    if fn is not None:
        an.run(res, [(fn[0], fn[1], selfv, view_key, cdef)])
        return
    # inherited library action: default semantics + overridden hooks
    an.res = res
    an.visits = 0
    an.memo = {}
    ctx = _Ctx(pm, cdef, selfv, 0, (f"{cdef.name}.{action}",), view_key, cdef)
    an.suppress = set()
    ran_hook = False
    ser_cls = None
    sc = _class_assign(cdef, "serializer_class")
    if sc is not None:
        rr = an.repo.resolve_expr(pm, sc)
        if rr and rr[1] == "class":
            ser_cls = (rr[0], rr[2])
    for hook in _HOOKS.get(action, []):
        h = an._find_method(pm, cdef, hook)
        if h is not None:
            args = [("ser", view_key, ser_cls)] if hook.startswith("perform_") else []
            an.call_func(h[0], h[1], selfv, 1, ctx.via, args, {}, view_key, cdef)
            ran_hook = True
    if action in _DRF_DEFAULT_OPS and view_key:
        ops = _DRF_DEFAULT_OPS[action]
        for op in ops:
            if op == READ and ran_hook and any(an._find_method(pm, cdef, h) for h in ("get_queryset", "get_object")):
                continue
            if op == WRITE and an._find_method(pm, cdef, _WRITE_HOOK.get(action, "")):
                continue
            an.rec(view_key, op, ctx, cdef, conf=0.9)
    elif action in _DRF_DEFAULT_OPS and not view_key:
        res.reason = f"{cdef.name}.{action}: inherited action, model not resolvable"


def resolve(files: dict, routes: list, out: dict) -> None:
    py_routes = [(i, r) for i, r in enumerate(routes) if r.stack == "python"]
    if not py_routes:
        return
    repo = _PyRepo({k: v for k, v in files.items() if k.endswith(".py")})
    idx = PyIndex(repo)
    an = _Analyzer(idx)
    for i, r in py_routes:
        res = EndpointLinks()
        try:
            _resolve_one(an, repo, r, res)
        except (RecursionError, ValueError, AttributeError, KeyError, IndexError, TypeError) as e:
            _log.debug("atlas.links py analysis failed %s %s: %s", r.method, r.path, e)
            res.reason = f"analysis error: {type(e).__name__}"
        out[i] = res.finish()


def _resolve_one(an: _Analyzer, repo: _PyRepo, r, res: EndpointLinks) -> None:
    pm = repo.mods.get(r.file)
    if pm is None:
        res.reason = "handler module not parsed"
        return
    if r.style == "drf":
        cdef = _class_at(pm, r.line)
        if cdef is None:
            res.reason = "viewset not resolvable"
            return
        _run_class_action(an, res, pm, cdef, r.handler)
        return
    if r.style == "django":
        call = None
        for node in ast.walk(pm.tree):
            if isinstance(node, ast.Call) and node.lineno == r.line and \
                    _py_dotted(node.func).rsplit(".", 1)[-1] in ("path", "re_path", "url") and len(node.args) >= 1:
                call = node
                break
        if call is None:
            res.reason = "url entry not found"
            return
        view = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "view"), None)
        while isinstance(view, ast.Call) and not (isinstance(view.func, ast.Attribute) and view.func.attr == "as_view") \
                and view.args and isinstance(view.args[0], (ast.Name, ast.Attribute, ast.Call)):
            view = view.args[0]          # login_required(views.x) / csrf_exempt(X.as_view())
        if isinstance(view, ast.Call) and isinstance(view.func, ast.Attribute) and view.func.attr == "as_view":
            rr = resolve_any(repo, pm, view.func.value)
            if not (rr and rr[1] == "class"):
                res.reason = "view class not resolvable"
                return
            mapping = None
            if view.args and isinstance(view.args[0], ast.Dict):
                mapping = {k.value.lower(): _py_const_str(v) for k, v in zip(view.args[0].keys, view.args[0].values)
                           if isinstance(k, ast.Constant) and isinstance(k.value, str) and _py_const_str(v)}
            for act in _cbv_actions(an, rr[0], rr[2], r.method, mapping):
                sub = EndpointLinks()
                _run_class_action(an, sub, rr[0], rr[2], act)
                for a in sub.accesses:
                    res.add(a)
                for u in sub.unresolved:
                    res.note_unresolved(u)
                if sub.reason and not sub.accesses:
                    res.reason = sub.reason
            return
        rr = resolve_any(repo, pm, view) if isinstance(view, (ast.Name, ast.Attribute)) else None
        if rr and rr[1] == "func":
            an.run(res, [(rr[0], rr[2], None, None, None)])
            return
        res.reason = "view not resolvable"
        return
    # fastapi / flask: the route line is the handler def (or add_url_rule call)
    fn = _func_at(pm, r.line, r.handler)
    if fn is None and r.handler:
        rr = repo.resolve_name(pm, r.handler)
        if rr and rr[1] == "func":
            pm, fn = rr[0], rr[2]
    if fn is None:
        res.reason = "handler not found"
        return
    an.run(res, [(pm, fn, None, None, None)])


__all__ = ["resolve", "PyIndex"]
