"""Python source → atlas nodes.

Stdlib `ast` only. Detects:

  function       any module-level def / async def
  class          any class definition
  endpoint       Django path/re_path entries, FastAPI/Flask route
                 decorators, DRF as_view classes
  db_table       Django ORM Models (class X(models.Model)),
                 SQLAlchemy declarative classes (class X(Base))
  db_query       raw SQL string literals at function scope (best-effort
                 — flags string with FROM/INSERT/UPDATE/DELETE keywords
                 so the linker can match table names later)

Robust to broken sources: ast.parse failures yield zero nodes, never
raise. The dispatcher in atlas/extractors/__init__.py logs + moves on.
"""
from __future__ import annotations

import ast
import re
from typing import Any, Iterable, Optional

# ── Endpoint signatures we recognize ─────────────────────────────────
# FastAPI: app.get / app.post / app.put / app.delete / app.patch
# Flask:  app.route("/path", methods=[...])
# Django: path("foo/", view) / re_path(r"^foo/", view)
_FASTAPI_HTTP_VERBS = {"get", "post", "put", "delete", "patch", "options", "head"}
_DJANGO_PATH_FUNCS = {"path", "re_path", "url"}

# Flag any string literal that looks like raw SQL.
# Phase 1B fix (2026-05-13): the prior regex also matched bare `FROM`
# case-insensitively, which fired on every English docstring like
# "Get user information from decoded token" and produced thousands of
# false-positive db_query nodes (observed: 816 rows on a single project
# where many were docstrings, not queries). The fix:
#   1. Drop bare FROM as a primary anchor — require a CRUD verb.
#   2. Require uppercase OR a follow-on SQL token (no IGNORECASE).
#   3. Caller also skips function/class docstrings explicitly.
_SQL_RE = re.compile(
    # NB: no TRAILING \b — each alternative ends with `\w` (the first
    # char of a table/column name). A trailing \b would require a
    # word-to-non-word transition AFTER that char, which fails on every
    # multi-char identifier (\w followed by another \w is not a
    # boundary). Leading \b is enough to anchor the verb.
    r"\b(SELECT\s+(?:DISTINCT\s+)?[\w\*\.,\s\(\)]+\s+FROM\s+\w"
    r"|INSERT\s+INTO\s+\w"
    r"|UPDATE\s+\w[\w\.]*\s+SET\s+"
    r"|DELETE\s+FROM\s+\w"
    r"|MERGE\s+INTO\s+\w"
    r"|CREATE\s+(?:TABLE|INDEX|VIEW)\s+\w"
    r"|ALTER\s+TABLE\s+\w"
    r"|DROP\s+TABLE\s+\w"
    r"|WITH\s+\w+\s+AS\s*\(\s*SELECT)"
)


def extract(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """Yield atlas-node specs for one Python file.

    Each spec is a dict with:
      kind, name, line_start, line_end, signature, attrs
    The dispatcher fills in tenant/workspace/project/repo/file_path.
    """
    try:
        tree = ast.parse(text, filename=rel_path)
    except (SyntaxError, ValueError):
        # Malformed source — skip cleanly. Prod codebases sometimes
        # have generated/templated .py files that aren't valid Python.
        return

    is_models_py = rel_path.endswith("/models.py") or rel_path.endswith("\\models.py") or rel_path == "models.py"
    is_urls_py = rel_path.endswith("/urls.py") or rel_path.endswith("\\urls.py") or rel_path == "urls.py"

    yield from _walk_module(tree, is_models_py=is_models_py, is_urls_py=is_urls_py)


def _walk_module(
    tree: ast.AST,
    *,
    is_models_py: bool,
    is_urls_py: bool,
) -> Iterable[dict[str, Any]]:
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _emit_function(node)
            yield from _emit_endpoint_from_decorators(node)
            yield from _emit_db_queries_in_body(node)
        elif isinstance(node, ast.ClassDef):
            yield from _emit_class(node, is_models_py=is_models_py)
            # Django/DRF: class-based views often carry decorators
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield from _emit_endpoint_from_decorators(sub, owner=node.name)
                    yield from _emit_db_queries_in_body(sub)
        elif isinstance(node, ast.Assign) and is_urls_py:
            # urlpatterns = [path("...", view), ...]
            yield from _emit_django_url_patterns(node)
        elif isinstance(node, ast.Expr):
            # Module-level decorator-on-call patterns are rare in real
            # codebases; nothing to emit here.
            continue


def _emit_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterable[dict[str, Any]]:
    """Phase 2A + 4A (2026-05-14): emit deep attrs.

    attrs.calls_to       — bare names of every function the body calls
                           (Phase 2A: linker resolves to function nodes
                           in the same project)
    attrs.params         — [{name, type, default}] for the signature
    attrs.return_type    — annotated return type string (best-effort)
    attrs.is_async       — true for `async def`
    attrs.decorators     — list of decorator expressions (textual)
    attrs.docstring      — first line of the docstring (max 240 chars)
    """
    # Walk the body once collecting call names.
    calls_to: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Name):
                calls_to.append(fn.id)
            elif isinstance(fn, ast.Attribute):
                calls_to.append(fn.attr)
    # Dedup preserving order, cap at 50 to keep attrs_json small.
    seen: set[str] = set()
    calls_to = [c for c in calls_to if not (c in seen or seen.add(c))][:50]

    # Params with types + defaults
    a = node.args
    n_args = len(a.args)
    n_defaults = len(a.defaults)
    defaults_align = n_args - n_defaults
    params = []
    for i, arg in enumerate(a.args):
        ann = ast.unparse(arg.annotation) if arg.annotation else None
        d = None
        di = i - defaults_align
        if di >= 0 and di < n_defaults:
            try:
                d = ast.unparse(a.defaults[di])[:60]
            except Exception:
                d = "<?>"
        params.append({"name": arg.arg, "type": ann, "default": d})
    if a.vararg:
        params.append({"name": f"*{a.vararg.arg}", "type": None, "default": None})
    for arg in a.kwonlyargs:
        ann = ast.unparse(arg.annotation) if arg.annotation else None
        params.append({"name": arg.arg, "type": ann, "default": None, "kwonly": True})
    if a.kwarg:
        params.append({"name": f"**{a.kwarg.arg}", "type": None, "default": None})

    return_type = ast.unparse(node.returns) if node.returns else None
    decorators = []
    for d in node.decorator_list:
        try:
            decorators.append(ast.unparse(d)[:80])
        except Exception:
            pass
    doc = ast.get_docstring(node) or ""
    doc_line = doc.strip().splitlines()[0][:240] if doc else ""

    yield {
        "kind": "function",
        "name": node.name,
        "line_start": node.lineno,
        "line_end": getattr(node, "end_lineno", None),
        "signature": _function_signature(node),
        "attrs": {
            "is_async":   isinstance(node, ast.AsyncFunctionDef),
            "calls_to":   calls_to,
            "params":     params,
            "return_type": return_type,
            "decorators": decorators,
            "docstring":  doc_line,
        },
    }


def _emit_class(node: ast.ClassDef, *, is_models_py: bool) -> Iterable[dict[str, Any]]:
    base_names = [_base_name(b) for b in node.bases]
    base_names = [b for b in base_names if b]

    is_django_model = any(
        b.endswith("models.Model") or b == "Model" for b in base_names
    ) or (is_models_py and any(b == "Model" for b in base_names))

    is_sqlalchemy_decl = any(
        b == "Base" or b.endswith(".Base") for b in base_names
    )

    # Phase 4B (2026-05-14): deep class attrs.
    # methods       — public method names defined on this class
    # decorators    — class-level decorators (textual)
    # docstring     — first line
    # is_abstract   — has ABCMeta in bases or @abstractmethod on methods
    methods: list[str] = []
    has_abstract_method = False
    for sub in node.body:
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not sub.name.startswith("_") or sub.name == "__init__":
                methods.append(sub.name)
            for d in sub.decorator_list:
                try:
                    if "abstractmethod" in ast.unparse(d):
                        has_abstract_method = True
                except Exception:
                    pass
    class_decorators = []
    for d in node.decorator_list:
        try:
            class_decorators.append(ast.unparse(d)[:80])
        except Exception:
            pass
    is_abstract = (
        has_abstract_method
        or any("ABCMeta" in b or b == "ABC" for b in base_names)
    )
    doc = ast.get_docstring(node) or ""
    doc_line = doc.strip().splitlines()[0][:240] if doc else ""

    yield {
        "kind": "class",
        "name": node.name,
        "line_start": node.lineno,
        "line_end": getattr(node, "end_lineno", None),
        "signature": f"class {node.name}({', '.join(base_names) or 'object'})",
        "attrs": {
            "bases":       base_names,
            "methods":     methods[:60],  # cap
            "decorators":  class_decorators,
            "docstring":   doc_line,
            "is_abstract": is_abstract,
            "is_django_model": is_django_model,
            "is_sqlalchemy_decl": is_sqlalchemy_decl,
        },
    }

    if is_django_model or is_sqlalchemy_decl:
        # Treat the model class as a db_table node — its `name` is
        # the class name (the Meta.db_table override is rare and
        # would require us to walk the class body deeper; ship the
        # 80% case now).
        cols = _model_columns(node)
        yield {
            "kind": "db_table",
            "name": node.name,
            "line_start": node.lineno,
            "line_end": getattr(node, "end_lineno", None),
            "signature": f"class {node.name}({', '.join(base_names)})",
            "attrs": {
                "orm": "django" if is_django_model else "sqlalchemy",
                "columns": cols,
            },
        }


def _emit_endpoint_from_decorators(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    owner: Optional[str] = None,
) -> Iterable[dict[str, Any]]:
    """FastAPI/Flask route decorators → endpoint nodes."""
    # Phase 4C (2026-05-14): deep endpoint attrs.
    # auth_required   — FastAPI Depends() or Flask @login_required-style
    # response_model  — FastAPI `response_model=ModelName`
    # request_body    — type of POST/PUT body param (Pydantic model)
    # status_code     — FastAPI `status_code=`
    auth_required = False
    response_model = None
    status_code = None
    for d in node.decorator_list:
        try:
            txt = ast.unparse(d)
        except Exception:
            txt = ""
        low = txt.lower()
        if "login_required" in low or "requires_auth" in low or "@authorize" in low or "[authorize" in low:
            auth_required = True
        if "response_model=" in txt:
            m = re.search(r"response_model\s*=\s*([\w\.]+)", txt)
            if m:
                response_model = m.group(1)
        if "status_code=" in txt:
            m = re.search(r"status_code\s*=\s*(\d+|\w+\.\w+)", txt)
            if m:
                status_code = m.group(1)

    # Detect Pydantic body param: function arg annotated with a class
    # name (FastAPI auto-binds body to such args).
    request_body = None
    for arg in node.args.args:
        if not arg.annotation:
            continue
        try:
            ann = ast.unparse(arg.annotation)
        except Exception:
            ann = ""
        if (
            ann
            and ann[0].isupper()
            and "Request" in ann or ann.endswith("In")
            or ann.endswith("Body") or ann.endswith("Create") or ann.endswith("Update")
        ):
            request_body = ann
            break
        # Also detect Depends(get_current_user) etc → auth
        if "Depends(" in ann and ("user" in ann.lower() or "auth" in ann.lower() or "current" in ann.lower()):
            auth_required = True

    for dec in node.decorator_list:
        info = _decorator_endpoint_info(dec)
        if not info:
            continue
        method, path = info
        full_name = f"{method} {path}".strip()
        attrs: dict[str, Any] = {"method": method, "path": path, "handler": node.name}
        if owner:
            attrs["class"] = owner
        if auth_required:
            attrs["auth_required"] = True
        if response_model:
            attrs["response_model"] = response_model
        if request_body:
            attrs["request_body"] = request_body
        if status_code:
            attrs["status_code"] = status_code
        yield {
            "kind": "endpoint",
            "name": full_name,
            "line_start": node.lineno,
            "line_end": getattr(node, "end_lineno", None),
            "signature": f"{method} {path} -> {node.name}",
            "attrs": attrs,
        }


def _emit_django_url_patterns(node: ast.Assign) -> Iterable[dict[str, Any]]:
    """`urlpatterns = [path("foo/", view), ...]` → endpoint nodes.

    We don't try to resolve the view callable to its handler — the
    function/class extractor already emits those, and the linker
    can match them up later by name. Here we just record the path
    + line so the endpoint is searchable.
    """
    targets = [t for t in node.targets if isinstance(t, ast.Name)]
    if not any(t.id == "urlpatterns" for t in targets):
        return
    if not isinstance(node.value, (ast.List, ast.Tuple)):
        return
    for elt in node.value.elts:
        if not isinstance(elt, ast.Call):
            continue
        fname = _call_func_name(elt.func)
        if fname not in _DJANGO_PATH_FUNCS:
            continue
        path_arg = elt.args[0] if elt.args else None
        if not isinstance(path_arg, ast.Constant) or not isinstance(path_arg.value, str):
            continue
        path_str = path_arg.value
        view_arg = elt.args[1] if len(elt.args) > 1 else None
        view_name = ""
        if view_arg is not None:
            view_name = _expr_to_name(view_arg)
        yield {
            "kind": "route",
            "name": path_str,
            "line_start": elt.lineno,
            "line_end": getattr(elt, "end_lineno", None),
            "signature": f"path({path_str!r}, {view_name or '?'})",
            "attrs": {
                "method": "ANY",
                "path": path_str,
                "handler": view_name,
                "framework": "django",
            },
        }


def _emit_db_queries_in_body(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> Iterable[dict[str, Any]]:
    """Best-effort: any string literal inside this function that
    looks like raw SQL gets a db_query node so the linker can match
    table names later. False positives are fine — they just don't
    link to anything."""
    # Phase 1B (2026-05-13): identify the function's docstring (if any)
    # so we never confuse English prose for SQL. ast.get_docstring
    # returns the cleaned docstring text; we compare against the raw
    # first-stmt string constant by its position in the node body.
    docstring_lineno: int | None = None
    if (
        node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        docstring_lineno = node.body[0].value.lineno

    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            # Skip the function's own docstring.
            if docstring_lineno is not None and getattr(sub, "lineno", 0) == docstring_lineno:
                continue
            s = sub.value
            if len(s) < 12 or len(s) > 4000:
                continue
            if not _SQL_RE.search(s):
                continue
            # Phase 4E v2 (2026-05-14): use sqlglot via atlas.sql_parse
            # for production-grade SQL parsing. Handles T-SQL, PostgreSQL,
            # CTEs, window functions, JOINs — everything the regex parser
            # missed. Falls back to {verb:"UNPARSEABLE"} on truly bad input;
            # the linker treats that as a normal read (safe default).
            from atlas.sql_parse import parse as _sql_parse
            _sql_attrs = _sql_parse(s)
            yield {
                "kind": "db_query",
                "name": _truncate_query_for_name(s),
                "line_start": getattr(sub, "lineno", node.lineno),
                "line_end": getattr(sub, "end_lineno", node.lineno),
                "signature": s[:200],
                "attrs": {
                    "function": node.name,
                    # Tables: prefer sqlglot's list (handles JOINs +
                    # CTE-source resolution); fall back to the legacy
                    # regex extractor if sqlglot returned nothing
                    # (unparseable / sqlglot missing).
                    "tables_referenced": (
                        _sql_attrs["tables"] or _extract_table_names(s)
                    ),
                    "verb":             _sql_attrs["verb"],
                    "is_write":         _sql_attrs["is_write"],
                    "columns_read":     _sql_attrs["columns_read"],
                    "columns_written":  _sql_attrs["columns_written"],
                    "columns_filtered": _sql_attrs["columns_filtered"],
                    "joins":            _sql_attrs["joins"],
                    "cte_count":        _sql_attrs["cte_count"],
                },
            }


# ─── helpers ─────────────────────────────────────────────────────────

def _function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = []
    a = node.args
    for arg in a.args:
        ann = ast.unparse(arg.annotation) if arg.annotation else None
        args.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if a.vararg:
        args.append(f"*{a.vararg.arg}")
    for arg in a.kwonlyargs:
        ann = ast.unparse(arg.annotation) if arg.annotation else None
        args.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if a.kwarg:
        args.append(f"**{a.kwarg.arg}")
    rt = ast.unparse(node.returns) if node.returns else None
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    sig = f"{prefix} {node.name}({', '.join(args)})"
    if rt:
        sig += f" -> {rt}"
    return sig[:500]


def _base_name(b: ast.expr) -> str:
    try:
        return ast.unparse(b)
    except Exception:
        return ""


def _decorator_endpoint_info(dec: ast.expr) -> Optional[tuple[str, str]]:
    """Return (METHOD, path) for a recognized route decorator, else None."""
    # @app.get("/x")  /  @router.post("/x")
    if isinstance(dec, ast.Call):
        verb = ""
        path = ""
        if isinstance(dec.func, ast.Attribute) and isinstance(dec.func.attr, str):
            verb = dec.func.attr.lower()
        # @app.route("/x", methods=["GET","POST"])
        if verb == "route":
            if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                path = dec.args[0].value
            methods: list[str] = []
            for kw in dec.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    for m in kw.value.elts:
                        if isinstance(m, ast.Constant) and isinstance(m.value, str):
                            methods.append(m.value.upper())
            verb_str = "|".join(methods) if methods else "ANY"
            return (verb_str, path)
        if verb in _FASTAPI_HTTP_VERBS:
            if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                path = dec.args[0].value
            return (verb.upper(), path)
    return None


def _call_func_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _expr_to_name(expr: ast.expr) -> str:
    try:
        return ast.unparse(expr)[:120]
    except Exception:
        return ""


def _model_columns(cls: ast.ClassDef) -> list[dict[str, Any]]:
    """Phase 4D (2026-05-14): rich column list — name + type + nullable
    + fk_to + is_pk parsed from Django/SQLAlchemy model assignments.

    Returns a list of column dicts (was just list[str] previously).
    Linker still matches on `col.name`, so this is a backward-compat
    expansion: any code reading `cols` as strings should switch to
    reading `col['name']`."""
    out: list[dict[str, Any]] = []
    for sub in cls.body:
        col_name: str | None = None
        rhs: ast.expr | None = None
        if isinstance(sub, ast.Assign):
            for t in sub.targets:
                if isinstance(t, ast.Name):
                    col_name = t.id
                    rhs = sub.value
                    break
        elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
            col_name = sub.target.id
            rhs = sub.value

        if not col_name or col_name.startswith("_"):
            continue
        if col_name.lower() in ("class", "meta", "objects"):
            continue

        # Default schema info.
        col: dict[str, Any] = {"name": col_name}

        # Parse Field(...) RHS for type, nullable, fk_to, is_pk.
        if isinstance(rhs, ast.Call):
            try:
                func_name = ast.unparse(rhs.func)
            except Exception:
                func_name = ""
            # Django: `models.CharField(...)` / SQLAlchemy: `Column(String, ...)`
            # Type heuristic: last component of the func name.
            type_token = (func_name.rsplit(".", 1)[-1] or "").strip()
            if type_token:
                col["type"] = type_token
            # Detect FK: ForeignKey('OtherModel', ...) — first arg.
            if "ForeignKey" in func_name or "relationship" in func_name:
                if rhs.args:
                    try:
                        first = ast.unparse(rhs.args[0])
                        # Drop quotes if string literal.
                        col["fk_to"] = first.strip("'\"")[:80]
                    except Exception:
                        pass
            # Keyword args — null/nullable/primary_key/unique.
            for kw in rhs.keywords:
                if kw.arg in ("null", "nullable"):
                    try:
                        col["nullable"] = ast.unparse(kw.value).lower() == "true"
                    except Exception:
                        pass
                elif kw.arg == "primary_key":
                    try:
                        col["is_pk"] = ast.unparse(kw.value).lower() == "true"
                    except Exception:
                        pass
                elif kw.arg == "unique":
                    try:
                        col["unique"] = ast.unparse(kw.value).lower() == "true"
                    except Exception:
                        pass
                elif kw.arg in ("default", "server_default"):
                    try:
                        col["default"] = ast.unparse(kw.value)[:60]
                    except Exception:
                        pass
        elif isinstance(sub, ast.AnnAssign) and sub.annotation:
            # Plain typed attribute: name: int = 5
            try:
                col["type"] = ast.unparse(sub.annotation)[:60]
            except Exception:
                pass

        out.append(col)
        if len(out) >= 80:
            break
    return out


def _truncate_query_for_name(sql: str) -> str:
    """Stable short-name for a query — first verb + first table-ish
    token. db_query.name doesn't have to be unique; the unique key
    includes file_path + line so we won't collide."""
    s = sql.strip().replace("\n", " ").replace("\r", " ")
    return s[:80]


_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([\"`]?)([A-Za-z_][A-Za-z0-9_\.]*)\1",
    re.IGNORECASE,
)


def _extract_table_names(sql: str) -> list[str]:
    seen: list[str] = []
    for m in _TABLE_RE.finditer(sql or ""):
        name = m.group(2)
        # Strip schema prefix (dbo.X → X) for cross-project matching.
        if "." in name:
            name = name.rsplit(".", 1)[-1]
        if name and name not in seen:
            seen.append(name)
    return seen[:20]


# ── Phase 4E SQL parsing helpers ──────────────────────────────────────────

_SQL_VERB_RE = re.compile(
    r"^\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|CREATE|ALTER|DROP)\b",
    re.IGNORECASE,
)
_SELECT_COLS_RE = re.compile(
    r"\bSELECT\s+(?:DISTINCT\s+)?(.+?)\s+FROM\b",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_COLS_RE = re.compile(
    r"\bINSERT\s+INTO\s+[\w\.]+\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_UPDATE_SET_RE = re.compile(
    r"\bUPDATE\s+[\w\.]+\s+SET\s+(.+?)(?:\s+WHERE\b|\s*$)",
    re.IGNORECASE | re.DOTALL,
)


def _sql_verb(sql: str) -> str:
    """Return canonical SQL verb (SELECT/INSERT/UPDATE/DELETE/...). Empty
    string when the string isn't a recognizable SQL statement."""
    m = _SQL_VERB_RE.match(sql or "")
    if not m:
        return ""
    v = m.group(1).upper()
    # WITH-clauses ultimately do SELECT — treat as SELECT for write/read
    # classification. CREATE/ALTER/DROP are DDL — treat as write.
    if v == "WITH":
        return "SELECT"
    return v


def _split_col_list(s: str, cap: int = 30) -> list[str]:
    """Split a comma-separated column-ish list, stripping aliases.
    Best-effort — handles `a.b AS c`, `t.col`, plain names. Caps at 30."""
    out: list[str] = []
    depth = 0
    cur = ""
    for ch in s:
        if ch in "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    cleaned: list[str] = []
    for tok in out:
        # Strip alias (AS x / trailing identifier)
        low = tok.lower()
        if " as " in low:
            tok = tok[: low.index(" as ")].strip()
        # Strip table prefix: t.col → col
        if "." in tok:
            tok = tok.rsplit(".", 1)[-1]
        tok = tok.strip().rstrip(",").strip()
        if tok and tok != "*" and len(tok) < 80:
            cleaned.append(tok)
        if len(cleaned) >= cap:
            break
    return cleaned


def _extract_select_columns(sql: str) -> list[str]:
    """For SELECT statements, the columns in the projection."""
    m = _SELECT_COLS_RE.search(sql or "")
    if not m:
        return []
    inner = m.group(1).strip()
    if inner.startswith("*"):
        return []  # SELECT * — column-level read can't be enumerated
    return _split_col_list(inner)


def _extract_write_columns(sql: str) -> list[str]:
    """For INSERT/UPDATE statements, columns being written."""
    m = _INSERT_COLS_RE.search(sql or "")
    if m:
        return _split_col_list(m.group(1))
    m = _UPDATE_SET_RE.search(sql or "")
    if m:
        # SET col1 = x, col2 = y → ['col1', 'col2']
        assignments = m.group(1).strip()
        out: list[str] = []
        for part in _split_col_list(assignments):
            # Each assignment is "col = expr"; split on '='
            if "=" in part:
                lhs = part.split("=", 1)[0].strip()
                if "." in lhs:
                    lhs = lhs.rsplit(".", 1)[-1]
                if lhs and len(lhs) < 80:
                    out.append(lhs)
        return out
    return []
