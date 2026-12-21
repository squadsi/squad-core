"""Python adapter — contract producer + consumer verification.

Phase 8 of the contract enforcement architecture. Same shape as the
TypeScript (Phase 3) + C# (Phase 4) adapters: regex-based AST
extraction from diff files, uniform Verdict rows.

Supported frameworks:

  Producer (server-side):
    - FastAPI: @app.get("/path"), @router.post("/path"), @app.api_route(...)
    - Flask: @app.route("/path", methods=[...]), @app.get/post/etc.
    - Django REST Framework: @api_view(['POST']) + @action(detail=False, methods=['get'])
    - Plain Django: path("api/users/", view) — best-effort
    - Starlette: routes = [Route("/path", endpoint, methods=[...])]

  Consumer (HTTP client calls):
    - requests:  requests.post(url, json=...), requests.get(url, ...)
    - httpx:     httpx.post / httpx.AsyncClient().post / httpx.get
    - aiohttp:   session.get / session.post (best-effort)
    - urllib:    urllib.request.Request(url, ...) — best-effort

Python's path syntax: FastAPI uses `{name}`, Flask uses `<name>` or
`<type:name>`, Django uses `<str:name>` or `<int:name>`. Normalization
converts all to canonical `{name}` form for contract comparison.
"""

from __future__ import annotations

import re

from .diff_walk import added_lines_for, diff_lines
from .schema import Contract
from .typescript import (
    ExtractedHttpFact,
    Verdict,
    _http_paths_equivalent,
)


def _is_python_file(path: str) -> bool:
    return path.endswith((".py", ".pyi"))


# ─────────────────────────────────────────────────────────────────────
# Framework detection
# ─────────────────────────────────────────────────────────────────────

def detect_framework(project_files: list[str]) -> str:
    """Best-effort framework sniff. Returns one of:
      fastapi | django | flask | starlette | aiohttp | unknown
    """
    blob = " ".join(project_files or []).lower()
    if "fastapi" in blob or "main.py" in blob and "app = fastapi" in blob:
        return "fastapi"
    if "manage.py" in blob or "django" in blob or "settings.py" in blob:
        return "django"
    if "flask" in blob or "app.py" in blob and "flask" in blob:
        return "flask"
    if "starlette" in blob:
        return "starlette"
    if "aiohttp" in blob:
        return "aiohttp"
    return "unknown"


# ─────────────────────────────────────────────────────────────────────
# Path normalization — Python frameworks each use different syntax.
# Convert ALL to canonical {name} form for contract comparison.
# ─────────────────────────────────────────────────────────────────────

# Flask: <name> or <converter:name>
_FLASK_PATH_PARAM_RE = re.compile(r"<(?:[a-zA-Z_]+:)?([a-zA-Z_][a-zA-Z0-9_]*)>")
# Django: <converter:name> or <name>
_DJANGO_PATH_PARAM_RE = re.compile(
    r"<(?:[a-zA-Z_]+:)?([a-zA-Z_][a-zA-Z0-9_]*)>",
)


def _normalize_python_path(path: str) -> str:
    """Convert Flask `<name>` / `<int:name>` / Django converters →
    canonical `{name}`. FastAPI's `{name}` syntax is already canonical."""
    if not path:
        return ""
    # Flask + Django syntax (same regex, different docs)
    out = _FLASK_PATH_PARAM_RE.sub(r"{\1}", path)
    if not out.startswith("/"):
        out = "/" + out
    return out


# ─────────────────────────────────────────────────────────────────────
# Producer extraction
# ─────────────────────────────────────────────────────────────────────

# FastAPI / Starlette decorators on app or router:
#   @app.get("/x"), @router.post("/x", ...), @app.api_route("/x", methods=[...])
# The receiver is captured so its `APIRouter(prefix=…)` / `include_router(…,
# prefix=…)` prefix (see `_router_prefixes`) reaches the route.
_FASTAPI_DECORATOR_RE = re.compile(
    r"@(?P<recv>\w+)\."
    r"(?P<method>get|post|put|patch|delete|head|options)\(\s*"
    r"['\"](?P<path>[^'\"]*)['\"]",      # `@router.post("")` = the router's prefix itself
    re.IGNORECASE,
)
# Receivers accepted WITHOUT a same-file router constructor (the legacy
# alternation); any other name must be a router/blueprint this file built.
_KNOWN_RECEIVERS_RE = re.compile(
    r"^(?:app|router|api|api_router|bp|blueprint|\w+_router|\w+_bp|\w+_blueprint)$", re.I)

# FastAPI's generic api_route (method comes from methods=[...])
_FASTAPI_API_ROUTE_RE = re.compile(
    r"@(?P<recv>\w+)\.api_route\(\s*"
    r"['\"](?P<path>[^'\"]+)['\"]"
    r"[^)]*?methods\s*=\s*\[(?P<methods>[^\]]+)\]",
    re.IGNORECASE | re.DOTALL,
)

# Flask decorators: @app.route("/path", methods=["GET", "POST"])
# OR shorthand @app.get("/x") / @app.post("/x") since Flask 2.0.
_FLASK_ROUTE_RE = re.compile(
    r"@(?P<recv>app|bp|blueprint|\w+)\.route\(\s*"
    r"['\"](?P<path>[^'\"]+)['\"]"
    r"(?:[^)]*?methods\s*=\s*\[(?P<methods>[^\]]+)\])?",
    re.IGNORECASE | re.DOTALL,
)

# ── Router / blueprint prefixes (2026-09-06 extractor audit, PR 461) ──
# `router = APIRouter(prefix="/api/users")` + `@router.get("/{id}")` serves
# `/api/users/{id}`, but the extractor emitted `/{id}` — a param-only path the
# gates refuse to bind, so every FastAPI router-file producer was "never
# built". Mirrors the C# class-prefix tracking: prefixes are seeded from the
# SAME file (added + context lines), the routes composed on emit.
_ROUTER_CTOR_RE = re.compile(
    r"\b(?P<var>[A-Za-z_]\w*)\s*(?::\s*[A-Za-z_][\w.\[\]]*)?\s*=\s*"
    r"(?:\w+\.)*(?P<ctor>APIRouter|Blueprint|Router)\((?P<args>[^)]*)\)", re.S)
_INCLUDE_RE = re.compile(
    r"\.(?:include_router|register_blueprint)\(\s*(?P<var>[A-Za-z_][\w.]*)\s*,(?P<args>[^)]*)\)", re.S)
_PREFIX_KW_RE = re.compile(r"\b(?:url_)?prefix\s*=\s*['\"](?P<prefix>[^'\"]*)['\"]")


def _router_prefixes(all_lines: list[str]) -> dict[str, str]:
    """receiver-name → path prefix from the file's router constructors and
    `include_router` / `register_blueprint` calls (an include prefix goes in
    FRONT of the router's own)."""
    blob = "\n".join(all_lines)
    out: dict[str, str] = {}
    for m in _ROUTER_CTOR_RE.finditer(blob):
        pm = _PREFIX_KW_RE.search(m.group("args") or "")
        out[m.group("var")] = (pm.group("prefix") if pm else "").rstrip("/")
    for m in _INCLUDE_RE.finditer(blob):
        pm = _PREFIX_KW_RE.search(m.group("args") or "")
        if not pm:
            continue
        var = m.group("var").split(".")[-1]
        out[var] = pm.group("prefix").rstrip("/") + out.get(var, "")
    return out


def _with_prefix(prefixes: dict[str, str], recv: str, path: str) -> str:
    pre = (prefixes or {}).get(recv or "", "")
    if not pre:
        return _normalize_python_path(path)
    tail = path.lstrip("/")
    # `@router.post("")` is the router's prefix ITSELF — no trailing slash.
    return _normalize_python_path(pre + ("/" + tail if tail else ""))


_PY_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|testing)/|(^|/)test_[^/]*\.py$|_tests?\.py$|(^|/)conftest\.py$", re.I)


def _is_test_path(path: str) -> bool:
    """Test modules never SERVE routes: a `@app.get('/fixture')` inside
    `tests/test_api.py` is fixture noise, not a producer."""
    return bool(_PY_TEST_PATH_RE.search(path or ""))

# Django path() / re_path() / url() calls:
#   path("api/users/", UsersView.as_view())
#   path("api/users/<int:id>/", views.detail)
# The method comes from the view (GET/POST/…) which lives in another file,
# so the fact carries method "ANY" — `resolve.routes_agree` treats ANY on the
# extracted-producer side as a wildcard. Wired 2026-09-06 (PR 461): the regex
# existed but no walk used it, so a Django producer yielded zero facts. Only
# `urls.py`-style modules are scanned (`path(` is a common helper name
# elsewhere), and an `include(...)` row is a prefix for ANOTHER module's
# routes, not an endpoint.
_DJANGO_PATH_RE = re.compile(
    r"\b(?P<fn>path|re_path|url)\(\s*"
    r"r?['\"](?P<path>[^'\"]+)['\"]\s*,\s*(?P<target>[^,)]*)",
)
_DJANGO_URLS_FILE_RE = re.compile(r"(^|/)\w*urls\w*\.py$")
_DJANGO_RE_GROUP_RE = re.compile(r"\(\?P<(?P<name>\w+)>[^)]*\)")


def _django_path(fn: str, raw: str) -> str:
    """`re_path(r'^api/users/(?P<id>\\d+)/$')` → `/api/users/{id}/`; `path(
    'api/users/<int:id>/')` → `/api/users/{id}/`."""
    p = raw.strip()
    if fn in ("re_path", "url"):
        p = p.lstrip("^").rstrip("$")
        p = _DJANGO_RE_GROUP_RE.sub(lambda m: "{" + m.group("name") + "}", p)
        p = p.replace("\\/", "/")
    return _normalize_python_path(p)

# ── Django VERB narrowing (2026-09-06 audit2/verbs — merge-critic S-2) ──
# A urlconf row names no HTTP method, so the fact carried `ANY` — a wildcard
# on the extracted side of `resolve.routes_agree`. Consequence: a producer
# that committed `path('api/items/<int:id>/', views.item_detail)` for a
# `DELETE /api/items/{id}` contract passed route_lock, verify_producer and
# producer_completeness even when the view handles GET only. The verb lives
# in the VIEW, so when the view is resolvable from the SAME diff we read the
# verbs it actually serves and emit those instead of `ANY`.
#
# Evidence read (all of it WIDENS the verb set, so a truncated hunk can only
# lose narrowing, never invent a wrong verb):
#   • `@require_http_methods([...])` / `@require_GET` / `@require_POST` /
#     `@require_safe` — Django itself 405s every other verb.
#   • DRF `@api_view([...])` and `@action(methods=[...])`.
#   • `if request.method == 'X'` / `request.method in (...)` in a function view.
#   • class-based views: `def get/post/put/patch/delete/head/options(self, …)`.
# When the view is NOT in the diff the fact stays `ANY` and is tagged
# `verb_unverified` — the gates still pass it (no workspace = no way to read
# the view), but the verdict says the method was never checked.
_PY_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD",
                            "OPTIONS", "TRACE"})
_PY_DECORATOR_RE = re.compile(r"^@\s*(?:\w+\.)*(?P<name>\w+)\s*(?:\((?P<args>.*)\))?")
_PY_DEF_RE = re.compile(r"^(?:async\s+)?def\s+(?P<name>\w+)\s*\(")
_PY_CLASS_RE = re.compile(r"^class\s+(?P<name>\w+)\s*(?:\((?P<bases>[^)]*)\))?\s*:")
_PY_REQ_METHOD_EQ_RE = re.compile(r"\brequest\.method\s*==\s*['\"](?P<verb>[A-Za-z]+)['\"]")
_PY_REQ_METHOD_IN_RE = re.compile(r"\brequest\.method\s+in\s*[\(\[\{](?P<verbs>[^)\]}]*)")
_PY_METHODS_KW_RE = re.compile(r"methods\s*=\s*[\(\[](?P<verbs>[^)\]]*)")
_PY_ARG_LIST_RE = re.compile(r"[\(\[](?P<verbs>[^)\]]*)")
# DRF router: `router.register(r"items", ItemViewSet)` + `path("api/",
# include(router.urls))` → the standard viewset routes.
_DRF_REGISTER_RE = re.compile(
    r"\b(?P<recv>\w*[Rr]outer\w*)\.register\(\s*r?['\"](?P<prefix>[^'\"]*)['\"]\s*,\s*"
    r"(?P<viewset>[\w.]+)")
_PY_HTTP_METHOD_NAMES_RE = re.compile(
    r"\bhttp_method_names\s*=\s*\[(?P<verbs>[^\]]*)\]")
_DJANGO_INCLUDE_RE = re.compile(
    r"\b(?:path|re_path|url)\(\s*r?['\"](?P<prefix>[^'\"]*)['\"]\s*,\s*include\(\s*(?P<arg>[^)]*)")
# DRF ViewSet action → (verb, is_detail_route)
_VIEWSET_ACTIONS: tuple[tuple[str, str, bool], ...] = (
    ("list", "GET", False), ("create", "POST", False),
    ("retrieve", "GET", True), ("update", "PUT", True),
    ("partial_update", "PATCH", True), ("destroy", "DELETE", True),
)


def _verbs_in(blob: str) -> set[str]:
    """HTTP verbs named as quoted/bare tokens in a comma-separated blob."""
    out: set[str] = set()
    for tok in re.split(r"[,\s]+", blob or ""):
        t = tok.strip().strip("'\"").upper()
        if t in _PY_HTTP_VERBS:
            out.add(t)
    return out


def _decorator_verbs(decorators: list[str]) -> set[str]:
    """Verbs a view's decorators RESTRICT it to. Empty when the decorators say
    nothing about the method (`@csrf_exempt`, `@login_required`)."""
    out: set[str] = set()
    for dec in decorators or []:
        m = _PY_DECORATOR_RE.match(dec.strip())
        if not m:
            continue
        name = (m.group("name") or "").lower()
        args = m.group("args") or ""
        if name == "require_get":
            out.add("GET")
        elif name == "require_post":
            out.add("POST")
        elif name == "require_safe":
            out.update({"GET", "HEAD"})
        elif name in ("require_http_methods", "api_view"):
            am = _PY_ARG_LIST_RE.search(args)
            out |= _verbs_in(am.group("verbs") if am else args)
        elif name == "action":
            am = _PY_METHODS_KW_RE.search(args)
            if am:
                out |= _verbs_in(am.group("verbs"))
    return out


def _django_view_index(diff_files: dict[str, str]) -> dict[str, dict]:
    """`view name → {kind, verbs, defs, bases}` for every function / class view
    DEFINED in this diff. Added AND context lines are read: a handler the hunk
    only shows as context is still real evidence, and reading more lines can
    only WIDEN a view's verb set. Pure; never raises."""
    out: dict[str, dict] = {}

    def _slot(name: str, kind: str, where: str = "") -> dict:
        e = out.setdefault(name, {"kind": kind, "verbs": set(), "defs": set(),
                                  "bases": "", "closed": False, "dirs": set(),
                                  "http_method_names": None, "actions": []})
        e["kind"] = kind
        if where:
            e["dirs"].add(where)
        return e

    for file_path, diff_text in (diff_files or {}).items():
        if not _is_python_file(file_path) or _is_test_path(file_path):
            continue
        pending: list[str] = []
        cls: str = ""
        cls_indent = -1
        fn: str = ""
        for kind, text, _ln in diff_lines(diff_text or ""):
            if kind not in "+ ":
                continue
            raw = text.rstrip()
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip())
            if stripped.startswith("@"):
                pending.append(stripped)
                continue
            cm = _PY_CLASS_RE.match(stripped)
            if cm:
                cls, cls_indent, fn = cm.group("name"), indent, ""
                _ce = _slot(cls, "class", _view_dir(file_path))
                _ce["bases"] = cm.group("bases") or ""
                # A class whose `class` line is ADDED is NEW in this diff, so the
                # handler set below it is COMPLETE. One seen only as context is a
                # pre-existing class being edited — its other `def`s may sit
                # outside every hunk, so its handlers never narrow.
                if kind == "+":
                    _ce["closed"] = True
                pending = []
                continue
            dm = _PY_DEF_RE.match(stripped)
            if dm:
                name = dm.group("name")
                dec_verbs = _decorator_verbs(pending)
                pending_snapshot = list(pending)
                pending = []
                if cls and indent > cls_indent:
                    e = _slot(cls, "class", _view_dir(file_path))
                    e["defs"].add(name.lower())
                    if name.upper() in _PY_HTTP_VERBS:
                        e["verbs"].add(name.upper())
                    e["verbs"] |= dec_verbs
                    # a DRF `@action` is its OWN sub-route, not one of the six
                    _act = _action_route(pending_snapshot, name)
                    if _act:
                        e["actions"].append(_act)
                    fn = ""
                else:
                    cls, cls_indent, fn = "", -1, name
                    _e = _slot(fn, "func", _view_dir(file_path))
                    _e["verbs"] |= dec_verbs
                    if dec_verbs:
                        _e["closed"] = True     # a decorator states the WHOLE allowed set
                continue
            pending = []
            hm = _PY_HTTP_METHOD_NAMES_RE.search(stripped)
            if hm and cls:
                _slot(cls, "class", _view_dir(file_path))["http_method_names"] = {
                    v for v in _verbs_in(hm.group("verbs"))}
            if indent == 0:
                cls, cls_indent, fn = "", -1, ""
                continue
            if fn:
                e = out[fn]
                for rm in _PY_NOT_ALLOWED_RE.finditer(stripped):
                    # `return HttpResponseNotAllowed(["GET"])` — the view itself
                    # declares the whole allowed set, so the evidence is CLOSED.
                    e["verbs"] |= _verbs_in(rm.group("verbs"))
                    e["closed"] = True
                for rm in _PY_REQ_METHOD_EQ_RE.finditer(stripped):
                    e["verbs"] |= _verbs_in(rm.group("verb"))
                for rm in _PY_REQ_METHOD_IN_RE.finditer(stripped):
                    e["closed"] = True          # a membership test enumerates the set
                    e["verbs"] |= _verbs_in(rm.group("verbs"))
    return out


def _view_target_name(target: str) -> str:
    """`views.item_detail` → `item_detail`; `ItemView.as_view()` → `ItemView`;
    `views.ItemViewSet.as_view({...})` → `ItemViewSet`."""
    t = (target or "").strip().split("(")[0].strip()
    if t.endswith(".as_view"):
        t = t[: -len(".as_view")]
    return t.split(".")[-1].strip()


_PY_NOT_ALLOWED_RE = re.compile(
    r"HttpResponseNotAllowed\s*\(\s*(?P<verbs>\[[^\]]*\])")


def _view_dir(file_path: str) -> str:
    """The package a view module lives in — the key that separates two apps'
    identically named views (`polls.views.detail` vs `orders.views.detail`)."""
    return (file_path or "").rsplit("/", 1)[0]


def ambiguous_view(entry: dict, urlconf_path: str) -> bool:
    """True when the index entry merges views from SEVERAL packages and the
    urlconf's own package is not the only one — the verb sets of unrelated
    views were unioned, so nothing about them may be trusted (2026-09-06
    skeptic: the Django-tutorial `views.detail` collision made a verb-VERIFIED
    false GREEN)."""
    dirs = {d for d in ((entry or {}).get("dirs") or set()) if d}
    if len(dirs) <= 1:
        return False
    return _view_dir(urlconf_path) not in dirs or len(dirs) > 1


def _django_route_verbs(target: str, index: dict) -> tuple[list[str], bool]:
    """`([verbs], verb_unverified)` for one urlconf row. `[]` means "keep ANY".

      • view not in the diff            → ANY, unverified (nothing checked it)
      • function view, no verb evidence → ANY, VERIFIED (a bare Django function
                                          view really is dispatched every verb)
      • class view, no handler in diff  → ANY, unverified (the `def get/post`
                                          handlers live outside the hunk)
      • verbs found                     → those verbs, verified
    """
    e = (index or {}).get(_view_target_name(target))
    if not e:
        return [], True
    verbs = sorted(e.get("verbs") or ())
    # PARTIAL evidence never narrows (2026-09-06 skeptic): a class view whose
    # `def delete` sits below the hunk, or a function whose `elif request.method`
    # branch was not captured, would otherwise be narrowed to the handlers that
    # happened to be in the diff — and a correct DELETE producer becomes a
    # route_lock violation + a CONTRACT_PRODUCER_MISSING redo. Only CLOSED
    # evidence (a decorator, or the view's own `HttpResponseNotAllowed([...])`)
    # states the whole allowed set; everything else keeps the ANY wildcard and
    # is reported as un-checked.
    if verbs and e.get("closed"):
        return verbs, False
    if verbs:
        return [], True
    return [], e.get("kind") == "class"


def _join_url(*parts: str) -> str:
    """Join DRF route parts into a trailing-slash collection path (DRF's
    default `trailing_slash=True`): `("api/", "items")` → `/api/items/`."""
    segs = [s for s in ((p or "").strip("/") for p in parts) if s]
    return "/" + "/".join(segs) + "/" if segs else "/"


def _router_include_prefixes(diff_text: str) -> dict:
    """{router variable → mount prefix} for every `include(<var>.urls)` in this
    file, plus `""` → the first mount as a fallback for an unnamed include. A
    single dict replaces the old single-string mount, which applied the FIRST
    include's prefix to EVERY router (2026-09-06 round-2 critic V2)."""
    out: dict = {}
    for kind, text, _ln in diff_lines(diff_text or ""):
        if kind not in "+ ":
            continue
        m = _DJANGO_INCLUDE_RE.search(text)
        if not m:
            continue
        arg = (m.group("arg") or "").strip()
        if "router" not in arg.lower():
            continue
        var = arg.split(".")[0].strip()
        prefix = m.group("prefix") or ""
        out.setdefault(var, prefix)
        out.setdefault("", prefix)
    return out


def _router_include_prefix(diff_text: str) -> str:
    """The mount point of `include(router.urls)` in THIS file (added or context
    lines), so `path("api/", include(router.urls))` puts `router.register(
    r"items", …)` at `/api/items/`. "" when the include is not in the diff —
    the routes are then emitted prefix-less, which `resolve.paths_agree`
    still matches as a trailing-segment suffix of the contract path."""
    for kind, text, _ln in diff_lines(diff_text or ""):
        if kind not in "+ ":
            continue
        m = _DJANGO_INCLUDE_RE.search(text)
        if m and "router" in (m.group("arg") or "").lower():
            return m.group("prefix") or ""
    return ""


def _viewset_routes(entry: dict) -> list[tuple[str, bool]]:
    """DRF ViewSet class → [(verb, is_detail_route)]. `ModelViewSet` implies
    the full six; `ReadOnlyModelViewSet` implies list+retrieve; otherwise the
    action methods actually defined in the diff decide. [] = cannot tell."""
    bases = (entry or {}).get("bases") or ""
    defs = set((entry or {}).get("defs") or ())
    if "ReadOnlyModelViewSet" in bases:
        names = {"list", "retrieve"}
    elif "ModelViewSet" in bases:
        names = {a for a, _v, _d in _VIEWSET_ACTIONS}
    else:
        # MIXIN-COMPOSED viewsets are the DRF idiom: the route set is the union
        # of the mixins, and an OVERRIDDEN action must not delete the rest
        # (2026-09-06 round-2 critic V1 — overriding `create` erased every
        # inherited route and produced a false RED).
        names = {a for a, _v, _d in _VIEWSET_ACTIONS if _mixin_in(bases, a)}
        names |= {a for a, _v, _d in _VIEWSET_ACTIONS} & defs
    allowed = (entry or {}).get("http_method_names")
    out = [(v, d) for a, v, d in _VIEWSET_ACTIONS if a in names]
    if allowed is not None:
        # `http_method_names = ['get','head','options']` really does 405 the
        # rest (critic V3): a route we know is refused is not a route.
        out = [(v, d) for v, d in out if v in allowed]
    return out


_MIXIN_FOR_ACTION = {"list": "ListModelMixin", "create": "CreateModelMixin",
                     "retrieve": "RetrieveModelMixin", "update": "UpdateModelMixin",
                     "partial_update": "UpdateModelMixin", "destroy": "DestroyModelMixin"}


def _mixin_in(bases: str, action: str) -> bool:
    return _MIXIN_FOR_ACTION.get(action, "\0") in (bases or "")


_PY_ACTION_DEC_RE = re.compile(r"@action\s*\((?P<args>[^)]*)\)")
_PY_DETAIL_KW_RE = re.compile(r"\bdetail\s*=\s*(?P<val>True|False)")
_PY_URLPATH_KW_RE = re.compile(r"""\burl_path\s*=\s*['\"](?P<p>[^'\"]+)['\"]""")


def _action_route(decorators: list, fn_name: str):
    """A DRF `@action(detail=…, methods=[…], url_path=…)` → (verbs, detail,
    url_segment), or None. The action serves its OWN sub-route; emitting only
    the six standard routes made a contract on `/items/{id}/activate` read as
    "never registered" (2026-09-06 round-2 critic V3)."""
    for dec in decorators or []:
        m = _PY_ACTION_DEC_RE.match((dec or "").strip())
        if not m:
            continue
        args = m.group("args") or ""
        verbs = sorted(_decorator_verbs([dec])) or ["GET"]
        dm = _PY_DETAIL_KW_RE.search(args)
        detail = bool(dm and dm.group("val") == "True")
        um = _PY_URLPATH_KW_RE.search(args)
        seg = (um.group("p") if um else fn_name).strip("/")
        return (verbs, detail, seg)
    return None


# Starlette: Route("/path", endpoint, methods=["GET"])
_STARLETTE_ROUTE_RE = re.compile(
    r"\bRoute\(\s*['\"](?P<path>[^'\"]+)['\"]"
    r"[^)]*?methods\s*=\s*\[(?P<methods>[^\]]+)\]",
    re.DOTALL,
)


def _parse_methods_list(methods_blob: str) -> list[str]:
    """Extract method strings from a Python list literal blob."""
    if not methods_blob:
        return []
    return [
        m.strip().strip("'\"").upper()
        for m in methods_blob.split(",")
        if m.strip()
    ]


def extract_producer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    """Scan a producer-side Python diff for endpoint registrations.

    Handles FastAPI / Flask / Django / Starlette patterns. Returns
    ExtractedHttpFact rows uniform across language adapters; one row per
    (method, url, line). Test modules are skipped.
    """
    facts: list[ExtractedHttpFact] = []
    seen: set[tuple[str, str, int]] = set()

    def _emit(method: str, url: str, file_path: str, ln_no: int, snippet: str,
              verb_unverified: bool = False) -> None:
        key = (method, url, ln_no)
        if not url or key in seen:
            return
        seen.add(key)
        facts.append(ExtractedHttpFact(
            role="producer", method=method, url=url,
            file_path=file_path, line_no=ln_no, raw_snippet=snippet[:200],
            verb_unverified=verb_unverified,
        ))

    # Views defined ANYWHERE in this diff — a urlconf row in `urls.py` points
    # at a view in `views.py`, so the index is built over the WHOLE diff once.
    view_index = _django_view_index(diff_files)

    for file_path, diff_text in diff_files.items():
        if not _is_python_file(file_path) or _is_test_path(file_path) or _is_ctx(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        prefixes = _router_prefixes(
            [t for k, t, _n in diff_lines(diff_text or "") if k in "+ "])
        # Combine multi-line decorators by joining adjacent added lines —
        # @app.route("/x",\n  methods=["POST"]) spans two lines.
        joined_blob = "\n".join(ln for _, ln in added_lines)
        line_offsets: list[tuple[int, int, int]] = []  # (start_pos, end_pos, line_no)
        pos = 0
        for ln_no, ln_text in added_lines:
            line_offsets.append((pos, pos + len(ln_text), ln_no))
            pos += len(ln_text) + 1  # +1 for the \n we joined with

        def _find_line(match_start: int, _offs=line_offsets) -> int:
            for start, end, ln_no in _offs:
                if start <= match_start <= end:
                    return ln_no
            return 0

        # FastAPI / Starlette method-named decorators
        for m in _FASTAPI_DECORATOR_RE.finditer(joined_blob):
            recv = m.group("recv")
            if not _KNOWN_RECEIVERS_RE.match(recv) and recv not in prefixes:
                continue
            _emit(m.group("method").upper(), _with_prefix(prefixes, recv, m.group("path")),
                  file_path, _find_line(m.start()), m.group(0))

        # FastAPI api_route with methods list
        for m in _FASTAPI_API_ROUTE_RE.finditer(joined_blob):
            path = _with_prefix(prefixes, m.group("recv"), m.group("path"))
            for method in _parse_methods_list(m.group("methods") or ""):
                _emit(method, path, file_path, _find_line(m.start()), m.group(0))

        # Flask @route with methods list (or default GET)
        for m in _FLASK_ROUTE_RE.finditer(joined_blob):
            path = _with_prefix(prefixes, m.group("recv"), m.group("path"))
            methods_blob = m.group("methods")
            methods = _parse_methods_list(methods_blob) if methods_blob else ["GET"]
            for method in methods:
                _emit(method, path, file_path, _find_line(m.start()), m.group(0))

        # Starlette Route() calls
        for m in _STARLETTE_ROUTE_RE.finditer(joined_blob):
            path = _normalize_python_path(m.group("path"))
            for method in _parse_methods_list(m.group("methods") or ""):
                _emit(method, path, file_path, _find_line(m.start()), m.group(0))

        # Django urlpatterns — the VIEW decides the method, so narrow to the
        # verbs the view serves when it is in this diff; else keep the `ANY`
        # wildcard and TAG it so the verdict can say the verb was not checked
        # (2026-09-06 audit2/verbs, critic S-2). urls modules only.
        if _DJANGO_URLS_FILE_RE.search(file_path):
            for m in _DJANGO_PATH_RE.finditer(joined_blob):
                if "include(" in (m.group("target") or ""):
                    continue
                url = _django_path(m.group("fn"), m.group("path"))
                verbs, unverified = _django_route_verbs(m.group("target"), view_index)
                if verbs and ambiguous_view(
                        view_index.get(_view_target_name(m.group("target"))) or {}, file_path):
                    verbs, unverified = [], True     # two apps, one view name
                for method in (verbs or ["ANY"]):
                    _emit(method, url, file_path, _find_line(m.start()), m.group(0),
                          verb_unverified=(unverified and not verbs))

        # DRF routers: `router.register(r"items", ItemViewSet)` serves the six
        # standard routes under wherever `include(router.urls)` is mounted. The
        # old walk emitted NOTHING for a router-only producer, so
        # producer_completeness read "built nothing" on a correct diff.
        mounts = _router_include_prefixes(diff_text or "")
        for m in _DRF_REGISTER_RE.finditer(joined_blob):
            entry = view_index.get(_view_target_name(m.group("viewset")))
            routes = _viewset_routes(entry or {})
            # PER ROUTER (2026-09-06 round-2 critic V2): a project with a v1 and
            # a v2 router had every route emitted under the FIRST include's
            # prefix — a false RED on the v2 contract and a false GREEN on a v1
            # route that does not exist.
            mount = mounts.get((m.group("recv") or "").strip()) or mounts.get("") or ""
            base = _join_url(mount, m.group("prefix"))
            ln = _find_line(m.start())
            for verbs, detail, seg in ((entry or {}).get("actions") or []):
                sub = base + ("{id}/" if detail else "") + seg.strip("/") + "/"
                for verb in verbs:
                    _emit(verb, sub, file_path, ln, m.group(0), verb_unverified=True)
            # Router-derived routes are an INFERENCE from the base class, not an
            # observation of a registration site, so they are never a CHECKED
            # verb (2026-09-06 skeptic: a ModelViewSet restricted by
            # `http_method_names` produced a verb-verified false GREEN).
            for method, detail in (routes or [("ANY", False), ("ANY", True)]):
                _emit(method, base + ("{id}/" if detail else ""), file_path, ln,
                      m.group(0), verb_unverified=True)

    if _py_ast_on():
        # Cross-file mounts: Django include() / FastAPI include_router(prefix=)
        # in ANOTHER module of the diff (or an @ctx/ repo module).
        from . import py_ast  # noqa: PLC0415
        facts = py_ast.apply_mounts(facts, diff_files)
    return facts


# ─────────────────────────────────────────────────────────────────────
# Consumer extraction
# ─────────────────────────────────────────────────────────────────────

# requests.post("/url", ...) / requests.get(...)
_REQUESTS_RE = re.compile(
    r"\brequests\.(?P<method>get|post|put|patch|delete|head|options)\(\s*"
    r"f?['\"](?P<url>[^'\"]+)['\"]",
    re.IGNORECASE,
)

# httpx.post(...) / httpx.get(...) / httpx.AsyncClient().post(...)
_HTTPX_RE = re.compile(
    r"\bhttpx\.(?:AsyncClient\(\)\.|Client\(\)\.|)\s*"
    r"(?P<method>get|post|put|patch|delete|head|options)\(\s*"
    r"f?['\"](?P<url>[^'\"]+)['\"]",
    re.IGNORECASE,
)

# session.post / session.get for httpx + aiohttp sessions
_SESSION_RE = re.compile(
    r"\b(?:session|self\._client|self\._session|client|self\.client)\."
    r"(?P<method>get|post|put|patch|delete|head|options)\(\s*"
    r"f?['\"](?P<url>[^'\"]+)['\"]",
    re.IGNORECASE,
)

# `await foo.get("/x")` — short async client variable like
# `async with httpx.AsyncClient() as c: r = await c.get("/x")`.
# The `await` keyword is the signal; any identifier may precede the verb.
_AWAIT_HTTP_RE = re.compile(
    r"\bawait\s+\w+\.(?P<method>get|post|put|patch|delete|head|options)"
    r"\(\s*f?['\"](?P<url>[^'\"]+)['\"]",
    re.IGNORECASE,
)


def _is_ctx(path: str) -> bool:
    """An `@ctx/` key is an UNCHANGED repo module supplied only so constants /
    include() mounts resolve — it never emits a fact (py_ast.CTX_PREFIX)."""
    return str(path or "").startswith("@ctx/")


def _py_ast_on() -> bool:
    from .verdict import py_ast_on  # noqa: PLC0415
    return py_ast_on()


def extract_consumer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    """Scan a consumer-side Python diff for HTTP client calls.

    contract-py-ast (default on): AST extraction with constant propagation
    (py_ast.extract_consumer); a file the AST could not parse at all falls back
    to the literal-only regexes below. Flag off → regexes only (legacy)."""
    if _py_ast_on():
        from . import py_ast  # noqa: PLC0415
        ex = py_ast.extract_consumer(
            diff_files, skip=_is_test_path)
        rest = {k: v for k, v in diff_files.items()
                if py_ast.real_path(k) not in ex.files_parsed and not _is_ctx(k)}
        return list(ex.facts) + (_regex_consumer_facts(rest) if rest else [])
    return _regex_consumer_facts(diff_files)


def unresolved_consumer_calls(diff_files: dict[str, str]) -> int:
    """HTTP client calls on added lines whose URL could NOT be resolved (a
    dynamic route) — the treaty verifier reads this so a consumer with an
    unresolvable call is UNKNOWN, not judged on some other call. 0 when the
    AST extractor is off."""
    if not _py_ast_on():
        return 0
    from . import py_ast  # noqa: PLC0415
    skip = _is_test_path
    return py_ast.extract_consumer(diff_files, skip=skip).unresolved_calls


def _regex_consumer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    """The legacy literal-only consumer regexes (flag off / unparseable file)."""
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        # A `requests.delete('/x')` in a test is an assertion, not a prod call
        # — skip test modules like the producer walk already does (:591).
        if not _is_python_file(file_path) or _is_test_path(file_path) \
                or _is_ctx(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        seen: set[tuple[str, str, int]] = set()
        for ln_no, ln_text in added_lines:
            for pat in (_REQUESTS_RE, _HTTPX_RE, _SESSION_RE, _AWAIT_HTTP_RE):
                for m in pat.finditer(ln_text):
                    # `await client.post("/x")` matches BOTH the session and
                    # the await pattern — one call, one fact (2026-09-06).
                    key = (m.group("method").upper(), _normalize_python_path(m.group("url")), ln_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    facts.append(ExtractedHttpFact(
                        role="consumer",
                        method=key[0],
                        url=key[1],
                        file_path=file_path,
                        line_no=ln_no,
                        raw_snippet=ln_text[:200],
                    ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Status codes are EXPLICIT tokens in source (a framework rarely emits a
# non-200 / error status implicitly), so regex extraction is high-
# precision — unlike body-shape extraction, which needs a real parser.
# Best-effort across the same frameworks the producer extractor handles.
_STATUS_PATTERNS = (
    re.compile(r"status_code\s*=\s*(\d{3})"),          # FastAPI/Starlette/JSONResponse
    re.compile(r"\bstatus\s*=\s*(\d{3})\b"),            # DRF Response(status=400)
    re.compile(r"\babort\(\s*(\d{3})"),                # Flask abort(404)
    re.compile(r"\bHTTP_(\d{3})_"),                    # DRF status.HTTP_404_NOT_FOUND
    re.compile(r",\s*(\d{3})\s*\)?\s*$"),              # Flask `return jsonify(...), 400`
)


def _extract_python_status_codes(diff_files: dict[str, str]) -> set[int]:
    """Collect HTTP status codes (100-599) emitted in added lines of the
    Python diff. Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_python_file(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for _ln_no, ln_text in added_lines:
            for pat in _STATUS_PATTERNS:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
    return found


# ─────────────────────────────────────────────────────────────────────
# Verdicts
# ─────────────────────────────────────────────────────────────────────

# The ANY-verb verdict wording (2026-09-06 audit2/verbs, critic S-2). A
# `path("api/items/<int:id>/", views.item_detail)` row names no method, so the
# fact's `ANY` matched a `DELETE` contract even when the view served GET only —
# and every per-todo gate said PASS. When the view is in the diff the extractor
# now narrows the verb; when it is NOT, the pass STAYS a pass (without the
# workspace there is no way to read the view — a RED here would fail correct
# producers), but the verdict says out loud that the method was never checked.
_VERB_UNVERIFIED_NOTE = (
    " — VERB NOT CHECKED: the registration names no HTTP method (Django "
    "urlconf `path(...)`: the view decides) and the view is not in this diff, "
    "so the contract's method matched the `ANY` wildcard rather than being "
    "verified; a view that serves a different verb would pass here too."
)


def _verb_unverified(matched: list) -> bool:
    """Every fact that matched carries an UNCHECKED verb (`ANY` from a
    registration site that names no method, handler outside the diff)."""
    return bool(matched) and all(
        (getattr(f, "method", "") or "").upper() == "ANY"
        and getattr(f, "verb_unverified", False) for f in matched)


def verify_producer(
    contract: Contract, diff_files: dict[str, str],
) -> list[Verdict]:
    verdicts: list[Verdict] = []
    facts = extract_producer_facts(diff_files)
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    matched = [
        f for f in facts
        if f.method.upper() in (expected_method, "ANY")   # Django urlpatterns carry ANY
        and _http_paths_equivalent(f.url, expected_path)
    ]
    if matched:
        verdicts.append(Verdict(
            check="endpoint_registered",
            passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{expected_method} {expected_path} registered at "
                f"{matched[0].file_path}:{matched[0].line_no}"
                + (_VERB_UNVERIFIED_NOTE if _verb_unverified(matched) else "")
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_registered",
            passed=False,
            detail=(
                f"Contract requires {expected_method} {expected_path}; "
                f"Python diff has no matching route registration. "
                f"Scanned {len(facts)} route(s): "
                + (
                    ", ".join(
                        f"{f.method} {f.url}" for f in facts[:5]
                    ) if facts else "(none)"
                )
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    # 200 is implicit in most frameworks, so we require only the
    # EXPLICITLY-declared statuses: any non-200 success + all error
    # statuses. Advisory → never blocks (rides shadow until proven).
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_python_status_codes(diff_files)
        missing = sorted(expected_statuses - found)
        verdicts.append(Verdict(
            check="status_codes_declared",
            passed=not missing,
            advisory=True,
            detail=(
                f"contract declares statuses {sorted(expected_statuses)}; "
                f"producer diff emits {sorted(found) or '(none found)'}"
                + (f"; MISSING {missing}" if missing else "")
            ),
        ))
    return verdicts


def verify_consumer(
    contract: Contract, diff_files: dict[str, str],
) -> list[Verdict]:
    verdicts: list[Verdict] = []
    facts = extract_consumer_facts(diff_files)
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    matched = [
        f for f in facts
        if f.method.upper() == expected_method
        and _http_paths_equivalent(f.url, expected_path)
    ]
    if matched:
        verdicts.append(Verdict(
            check="endpoint_called",
            passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{expected_method} {expected_path} called at "
                f"{matched[0].file_path}:{matched[0].line_no}"
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_called",
            passed=False,
            detail=(
                f"Contract requires consumer to call "
                f"{expected_method} {expected_path}; Python diff has no "
                f"matching client call. Scanned {len(facts)} call(s): "
                + (
                    ", ".join(
                        f"{f.method} {f.url}" for f in facts[:5]
                    ) if facts else "(none)"
                )
            ),
        ))
    return verdicts


__all__ = [
    "detect_framework",
    "extract_producer_facts",
    "extract_consumer_facts",
    "verify_producer",
    "verify_consumer",
]
