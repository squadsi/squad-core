"""Go adapter — contract producer + consumer verification.

Same shape as the TS / C# / Python adapters.

Supported frameworks:

  Producer:
    - gin:    r.GET("/path", handler), r.POST(...), group.GET(...)
    - echo:   e.GET("/path", h), e.POST(...), g.GET(...)
    - chi:    r.Get("/path", h), r.Post(...), r.Method("PATCH", ...)
    - gorilla/mux: r.HandleFunc("/path", h).Methods("GET", "POST")
    - net/http: http.HandleFunc("/path", h), mux.Handle(...)
    - fiber:  app.Get("/path", h), app.Post(...)

  Consumer:
    - net/http: http.Get(url), http.Post(url, ...), http.NewRequest("METHOD", url, ...)
    - resty:    client.R().Get(url) / .Post(url)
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


def _is_go_file(path: str) -> bool:
    return path.endswith((".go",))


# ─────────────────────────────────────────────────────────────────────
# Framework detection
# ─────────────────────────────────────────────────────────────────────

def detect_framework(project_files: list[str]) -> str:
    blob = " ".join(project_files or []).lower()
    if "gin-gonic/gin" in blob or "gin.engine" in blob or "import \"github.com/gin-gonic/gin\"" in blob:
        return "gin"
    if "labstack/echo" in blob or "echo.echo" in blob:
        return "echo"
    if "go-chi/chi" in blob or "chi.router" in blob:
        return "chi"
    if "gofiber/fiber" in blob:
        return "fiber"
    if "gorilla/mux" in blob:
        return "gorilla_mux"
    if "net/http" in blob:
        return "net_http"
    return "unknown"


# ─────────────────────────────────────────────────────────────────────
# Path normalization
# ─────────────────────────────────────────────────────────────────────

# gin/echo: /users/:id  → canonical /users/{id}
# chi/gorilla-mux: /users/{id} or /users/{id:[0-9]+} → /users/{id}
# fiber: /users/:id → /users/{id}
_GIN_PATH_PARAM_RE = re.compile(r":([a-zA-Z_][a-zA-Z0-9_]*)")
_REGEX_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*):[^}]+\}")


def _normalize_go_path(path: str) -> str:
    if not path:
        return ""
    out = _GIN_PATH_PARAM_RE.sub(r"{\1}", path)
    out = _REGEX_PARAM_RE.sub(r"{\1}", out)
    if not out.startswith("/"):
        out = "/" + out
    return out


# ─────────────────────────────────────────────────────────────────────
# Producer extraction
# ─────────────────────────────────────────────────────────────────────

# ── Producer walk (2026-09-06 extractor audit, PR 461) ──────────────────
# The old walk saw only ADDED lines, one at a time: a chi `r.Route("/api",
# func(r chi.Router) { … })` nesting, a gin/echo/fiber `v1 := r.Group("/v1")`
# or a gorilla `s := r.PathPrefix("/api").Subrouter()` opened ABOVE the hunk
# never reached the route (→ a bare `/{id}` the gates refuse), and a
# middleware-wrapped `r.With(mw).Post("/login", h)` matched nothing. Now every
# non-removed line feeds a brace stack of chi prefixes + a group-var map; a
# fact is emitted for an added registration with the full prefix.
_FRAMEWORK_METHOD_RE = re.compile(
    r"\b(?P<recv>[A-Za-z_]\w*)"          # any receiver — `v1.GET(...)` group vars
    r"(?:\.\w+\([^()]*\))*"                # `.With(mw)` / `.Use(x)` chain
    r"\.(?P<method>GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|Get|Post|Put|Patch|Delete|Head|Options)"
    r"\(\s*\"(?P<path>/[^\"]*)\"",   # …but the literal must be a PATH
)
# chi: r.Route("/prefix", func(r chi.Router) {   /   r.Group(func(r chi.Router) {
_CHI_ROUTE_RE = re.compile(r"\.Route\(\s*\"(?P<prefix>[^\"]*)\"\s*,\s*func\s*\(")
# gin / echo / fiber: v1 := r.Group("/v1")   ·   gorilla: s := r.PathPrefix("/api").Subrouter()
_GROUP_ASSIGN_RE = re.compile(
    r"\b(?P<var>[A-Za-z_]\w*)\s*:?=\s*(?P<recv>[A-Za-z_]\w*)"
    r"\.(?:Group|PathPrefix)\(\s*\"(?P<prefix>[^\"]*)\"")

# gorilla/mux: r.HandleFunc("/path", h).Methods("GET")
_GORILLA_RE = re.compile(
    r'\b(?P<recv>[A-Za-z_]\w*)\.HandleFunc\(\s*"(?P<path>[^"]+)"[^)]*\)\.Methods\(\s*'
    r'(?P<methods>[^)]+)\)',
)

# net/http: http.HandleFunc("/path", handler) — method not in URL. The
# handler expression is captured so its `r.Method` checks (when the handler is
# in the SAME diff) can narrow the verb (2026-09-06 audit2/verbs, critic S-2).
_HTTP_HANDLEFUNC_RE = re.compile(
    r'\b(?P<recv>http|mux|\w+)\.HandleFunc\(\s*"(?P<path>[^"]+)"\s*,\s*(?P<handler>[^,)]*)',
)
# Go 1.22 method-qualified patterns: HandleFunc("GET /x/{id}", h)
_GO122_PATTERN_RE = re.compile(r'^(?P<method>GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(?P<path>/.*)$')

# ── net/http SUBTREE handlers + verb narrowing (2026-09-06 audit2/verbs) ──
# `http.HandleFunc("/api/items/", h)` — a TRAILING slash makes the pattern a
# SUBTREE root in net/http's ServeMux: it serves `/api/items/` AND every path
# under it, `/api/items/42` included. The extractor stripped the slash and
# emitted only `ANY /api/items`, so a correct subtree handler for a
# `DELETE /api/items/{id}` contract tripped route_lock as "drift" (the critic's
# probe). A child fact `/api/items/{p}` is now emitted alongside the root.
#
# The verb still lives in the HANDLER, not at the registration site, so when
# the handler function is in the same diff its method guard narrows `ANY`:
#   switch r.Method { case http.MethodDelete: … }
#   if r.Method != http.MethodDelete { … }     ·    if r.Method == "DELETE" { … }
# Handler not in the diff → `ANY` is KEPT and tagged `verb_unverified`.
_GO_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD",
                            "OPTIONS", "CONNECT", "TRACE"})
_GO_FUNC_DECL_RE = re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(?P<name>\w+)\s*\(")
_GO_SWITCH_METHOD_RE = re.compile(r"\bswitch\s+(?:\w+\s*:?=\s*)?r\.Method\b")
_GO_SWITCH_ANY_RE = re.compile(r"\bswitch\b")
_GO_CASE_RE = re.compile(r"^\s*case\s+(?P<vals>[^:]+):")
_GO_METHOD_CMP_RE = re.compile(r"\br\.Method\s*(?:==|!=)\s*(?P<val>http\.Method\w+|\"[A-Za-z]+\")")
_GO_METHOD_TOKEN_RE = re.compile(r'http\.Method(?P<name>\w+)|"(?P<lit>[A-Za-z]+)"')


def _go_verbs_in(blob: str) -> set[str]:
    """HTTP verbs named as `http.MethodX` constants or `"DELETE"` literals."""
    out: set[str] = set()
    for m in _GO_METHOD_TOKEN_RE.finditer(blob or ""):
        tok = (m.group("name") or m.group("lit") or "").upper()
        if tok in _GO_HTTP_VERBS:
            out.add(tok)
    return out


def _go_handler_verbs(diff_files: dict[str, str]) -> dict[str, set[str]]:
    """`handler func name → verbs it guards on` for every Go func DEFINED in
    this diff. Added AND context lines are read — more lines can only WIDEN a
    handler's verb set, never narrow it wrongly. Pure; never raises."""
    out: dict[str, set[str]] = {}
    for file_path, diff_text in (diff_files or {}).items():
        if not _is_go_file(file_path) or file_path.endswith("_test.go"):
            continue
        cur, in_switch = "", False
        for kind, text, _ln in diff_lines(diff_text or ""):
            if kind == "@":
                # HUNK BOUNDARY: the next hunk's lines belong to whatever
                # function its own header names, never to the previous hunk's
                # (2026-09-06 skeptic: `handleAudit`'s method guard was credited
                # to `handleItem` — a false GREEN on one and a false RED on the
                # other). Seed from the @@ trailing context, as the C# walk does.
                cur, in_switch = "", False
                hm = _GO_FUNC_DECL_RE.search(text)
                if hm:
                    cur = hm.group("name")
                    out.setdefault(cur, set())
                continue
            if kind not in "+ ":
                continue
            fm = _GO_FUNC_DECL_RE.match(text)
            if fm:
                cur, in_switch = fm.group("name"), False
                out.setdefault(cur, set())
                continue
            if not cur:
                continue
            if text.rstrip() == "}":            # top-level close → func ended
                cur, in_switch = "", False
                continue
            if _GO_SWITCH_METHOD_RE.search(text):
                in_switch = True
            elif _GO_SWITCH_ANY_RE.search(text):
                # A LATER switch on something else (`switch r.URL.Query().Get(
                # "op")`) must not keep feeding its `case "DELETE":` labels into
                # the handler's verb set — that fabricated a verb AND marked it
                # checked (2026-09-06 round-2 critic V4, "the worst class").
                in_switch = False
            for m in _GO_METHOD_CMP_RE.finditer(text):
                out[cur] |= _go_verbs_in(m.group("val"))
            if in_switch:
                cm = _GO_CASE_RE.match(text)
                if cm:
                    out[cur] |= _go_verbs_in(cm.group("vals"))
    return out


def _go_closed_handlers(diff_files: dict[str, str]) -> set:
    """Handler names whose func line is ADDED in this diff — the whole body is
    therefore visible, so "no method guard" really means "serves every verb".
    A handler seen only as context (or via a hunk header) is being EDITED: its
    guard may sit outside every hunk, so its verb set is partial evidence and
    the fact stays un-checked (2026-09-06 skeptic). Pure."""
    out: set = set()
    for file_path, diff_text in (diff_files or {}).items():
        if not _is_go_file(file_path) or file_path.endswith("_test.go"):
            continue
        for kind, text, _ln in diff_lines(diff_text or ""):
            if kind != "+":
                continue
            fm = _GO_FUNC_DECL_RE.match(text)
            if fm:
                out.add(fm.group("name"))
    return out


def _go_handler_name(handler: str) -> str:
    """`h` → `h`; `handlers.ItemsHandler` → `ItemsHandler`; `s.handleItems` →
    `handleItems`; `http.HandlerFunc(h)` → `h`."""
    t = (handler or "").strip()
    if t.endswith(")"):
        t = t[:-1]
    if "(" in t:
        t = t.rsplit("(", 1)[-1]
    return t.strip().split(".")[-1].strip()

# chi explicit method: r.Method("PATCH", "/x", h)
_CHI_METHOD_RE = re.compile(
    r'\b(?P<recv>[A-Za-z_]\w*)\.Method\(\s*"(?P<method>[A-Z]+)"\s*,\s*"(?P<path>[^"]+)"',
)
_GO_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"|`[^`]*`')


def _parse_methods_string_list(blob: str) -> list[str]:
    """Extract "GET", "POST" from a comma-separated Go string list."""
    if not blob:
        return []
    out: list[str] = []
    for m in blob.split(","):
        tok = m.strip()
        if not tok:
            continue
        hm = re.match(r"http\.Method(\w+)", tok)      # http.MethodGet → GET
        out.append(hm.group(1).upper() if hm else tok.strip('"').upper())
    return out


def _join_prefix(*parts: str) -> str:
    segs = [s for s in ((p or "").strip("/") for p in parts) if s]
    return "/" + "/".join(segs) if segs else "/"


def _go_line_facts(text: str, prefix: str, groups: dict[str, str],
                   handler_verbs: "dict[str, set[str]] | None" = None,
                   closed_handlers: "set | None" = None,
                   ) -> list[tuple[str, str, bool]]:
    """[(METHOD, full_path, verb_unverified)] registered on one line under the
    chi `prefix` and the receiver's group prefix."""
    out: list[tuple[str, str, bool]] = []

    def _full(recv: str, path: str) -> str:
        return _join_prefix(prefix, groups.get(recv, ""), path)

    for m in _FRAMEWORK_METHOD_RE.finditer(text):
        out.append((m.group("method").upper(), _full(m.group("recv"), m.group("path")), False))
    for m in _GORILLA_RE.finditer(text):
        for method in _parse_methods_string_list(m.group("methods") or ""):
            out.append((method, _full(m.group("recv"), m.group("path")), False))
    for m in _CHI_METHOD_RE.finditer(text):
        out.append((m.group("method").upper(), _full(m.group("recv"), m.group("path")), False))
    # net/http HandleFunc — the method is not at the registration site. It is
    # read from the HANDLER when the handler is in this diff; else the fact
    # keeps the "ANY" wildcard and is TAGGED unverified. A TRAILING slash makes
    # the pattern a SUBTREE root, so a child fact is emitted alongside it.
    if "HandleFunc(" in text and not any(
            s in text for s in (".GET(", ".POST(", ".PUT(", ".DELETE(", ".Method(", ".Methods(")):
        for m in _HTTP_HANDLEFUNC_RE.finditer(text):
            raw = m.group("path").strip()
            gm = _GO122_PATTERN_RE.match(raw)
            pat = gm.group("path") if gm else raw
            full = _full(m.group("recv"), pat)
            if gm:
                methods, unverified = [gm.group("method")], False
            else:
                _hname = _go_handler_name(m.group("handler"))
                verbs = (handler_verbs or {}).get(_hname)
                methods = sorted(verbs) if verbs else ["ANY"]
                # handler absent from the diff → nothing checked the verb; a
                # handler whose whole body is in the diff and guards nothing
                # really serves every verb, so `ANY` is the CHECKED answer. A
                # handler merely EDITED (context lines only) is partial
                # evidence — never a checked verb.
                unverified = verbs is None or _hname not in (closed_handlers or set())
            for method in methods:
                out.append((method, full, unverified))
                if pat.endswith("/") and pat.strip("/"):
                    out.append((method, full.rstrip("/") + "/{p}", unverified))
    return out


def extract_producer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    # Handlers defined ANYWHERE in this diff — `main.go` registers a handler
    # that lives in `handlers.go`, so the index is built over the WHOLE diff.
    handler_verbs = _go_handler_verbs(diff_files)
    closed_handlers = _go_closed_handlers(diff_files)
    for file_path, diff_text in diff_files.items():
        if not _is_go_file(file_path) or file_path.endswith("_test.go"):
            continue
        stack: list[str] = []          # one entry per open `{`: the chi prefix it introduced
        groups: dict[str, str] = {}    # group var → its prefix (gin / echo / fiber / gorilla)
        seen: set[tuple[str, str, int]] = set()
        for kind, text, ln_no in diff_lines(diff_text or ""):
            if kind in "-@":
                continue
            code = re.sub(r"//.*$", "", _GO_STR_RE.sub('""', text))
            gm = _GROUP_ASSIGN_RE.search(text)
            if gm:
                groups[gm.group("var")] = _join_prefix(groups.get(gm.group("recv"), ""), gm.group("prefix"))
            if kind == "+":
                for method, url, unverified in _go_line_facts(
                        text, "".join(stack), groups, handler_verbs, closed_handlers):
                    key = (method, url, ln_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    facts.append(ExtractedHttpFact(
                        role="producer", method=method, url=_normalize_go_path(url),
                        file_path=file_path, line_no=ln_no, raw_snippet=text[:200],
                        verb_unverified=unverified,
                    ))
            rm = _CHI_ROUTE_RE.search(text)
            route_prefix = ("/" + rm.group("prefix").strip("/")) if rm and rm.group("prefix").strip("/") else ""
            for ch in code:
                if ch == "{":
                    stack.append(route_prefix)   # the FIRST `{` of a Route line carries its prefix
                    route_prefix = ""
                elif ch == "}" and stack:
                    stack.pop()
    return facts

# ─────────────────────────────────────────────────────────────────────
# Consumer extraction
# ─────────────────────────────────────────────────────────────────────

# http.Get(url), http.Post(url, ...), http.Head(url)
_NET_HTTP_VERB_RE = re.compile(
    r'\bhttp\.(?P<method>Get|Post|Put|Patch|Delete|Head|Options)\(\s*'
    r'"(?P<url>[^"]+)"',
)

# http.NewRequest("METHOD", url, body)
_NEW_REQUEST_RE = re.compile(
    r'\b(?:http\.)?NewRequest(?:WithContext)?\(\s*'
    r'(?:[^,]+,\s*)?'  # optional ctx arg
    r'"(?P<method>[A-Z]+)"\s*,\s*"(?P<url>[^"]+)"',
)

# resty: client.R().Get(url), client.R().Post(url)
_RESTY_RE = re.compile(
    r'\.R\(\)(?:\.[A-Za-z]+\([^)]*\))*\.'
    r'(?P<method>Get|Post|Put|Patch|Delete|Head|Options)\(\s*'
    r'"(?P<url>[^"]+)"',
)


def extract_consumer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        # `http.Get` in `*_test.go` is an assertion — skip like the producer
        # walks already do (:158/:211/:315).
        if not _is_go_file(file_path) or file_path.endswith("_test.go"):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for ln_no, ln_text in added_lines:
            for pat in (_NET_HTTP_VERB_RE, _NEW_REQUEST_RE, _RESTY_RE):
                for m in pat.finditer(ln_text):
                    facts.append(ExtractedHttpFact(
                        role="consumer",
                        method=m.group("method").upper(),
                        url=_normalize_go_path(m.group("url")),
                        file_path=file_path,
                        line_no=ln_no,
                        raw_snippet=ln_text[:200],
                    ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# In Go the PRIMARY form is symbolic `http.Status<Name>` constants from
# net/http; numeric literals show up in gin (c.JSON(409, ...)) and via
# WriteHeader / AbortWithStatus / .Status. Best-effort; advisory only.
_GO_HTTP_STATUS_NAMES = {
    "StatusOK": 200, "StatusCreated": 201, "StatusNoContent": 204,
    "StatusBadRequest": 400, "StatusUnauthorized": 401,
    "StatusForbidden": 403, "StatusNotFound": 404,
    "StatusMethodNotAllowed": 405, "StatusConflict": 409,
    "StatusUnprocessableEntity": 422, "StatusTooManyRequests": 429,
    "StatusInternalServerError": 500, "StatusBadGateway": 502,
    "StatusServiceUnavailable": 503, "StatusGatewayTimeout": 504,
}
_GO_HTTPSTATUS_RE = re.compile(r"http\.Status([A-Za-z]+)")
_GO_STATUS_NUMERIC = (
    re.compile(r"WriteHeader\(\s*(\d{3})"),         # w.WriteHeader(409)
    re.compile(r"AbortWithStatus\(\s*(\d{3})"),     # gin c.AbortWithStatus(404)
    re.compile(r"\.Status\(\s*(\d{3})"),            # echo c.Status(204) / gin
    re.compile(r"\.JSON\(\s*(\d{3})"),              # gin c.JSON(409, ...)
)


def _extract_go_status_codes(diff_files: dict[str, str]) -> set[int]:
    """HTTP status codes (100-599) emitted in added lines of a Go diff.
    Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_go_file(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for _ln_no, ln_text in added_lines:
            for pat in _GO_STATUS_NUMERIC:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
            for m in _GO_HTTPSTATUS_RE.finditer(ln_text):
                code = _GO_HTTP_STATUS_NAMES.get("Status" + m.group(1))
                if code:
                    found.add(code)
    return found


# ─────────────────────────────────────────────────────────────────────
# Verdicts
# ─────────────────────────────────────────────────────────────────────

# The ANY-verb verdict wording (2026-09-06 audit2/verbs, critic S-2) — the
# net/http twin of the Django urlconf hole: `http.HandleFunc("/api/items/", h)`
# names no method, so the fact's `ANY` matched a `DELETE` contract whatever the
# handler served. When the handler is in the diff the extractor narrows the
# verb; when it is NOT, the pass STAYS a pass (no workspace = no way to read
# the handler) but the verdict says the method was never checked.
_VERB_UNVERIFIED_NOTE = (
    " — VERB NOT CHECKED: the registration names no HTTP method (net/http "
    "`HandleFunc`: the handler decides) and the handler is not in this diff, "
    "so the contract's method matched the `ANY` wildcard rather than being "
    "verified; a handler that serves a different verb would pass here too."
)


def _verb_unverified(matched: list) -> bool:
    """Every fact that matched carries an UNCHECKED verb (`ANY` from a
    registration site that names no method, handler outside the diff)."""
    return bool(matched) and all(
        (getattr(f, "method", "") or "").upper() == "ANY"
        and getattr(f, "verb_unverified", False) for f in matched)


def _matches(facts: list[ExtractedHttpFact], contract: Contract) -> list:
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    return [
        f for f in facts
        if (
            f.method.upper() == expected_method
            or f.method.upper() == "ANY"  # net/http HandleFunc fallback
        )
        and _http_paths_equivalent(f.url, expected_path)
    ]


def verify_producer(
    contract: Contract, diff_files: dict[str, str],
) -> list[Verdict]:
    verdicts: list[Verdict] = []
    facts = extract_producer_facts(diff_files)
    matched = _matches(facts, contract)
    if matched:
        verdicts.append(Verdict(
            check="endpoint_registered", passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{contract.endpoint.method} {contract.endpoint.path} "
                f"registered at {matched[0].file_path}:{matched[0].line_no}"
                + (_VERB_UNVERIFIED_NOTE if _verb_unverified(matched) else "")
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_registered", passed=False,
            detail=(
                f"Contract requires {contract.endpoint.method} "
                f"{contract.endpoint.path}; Go diff has no matching route. "
                f"Scanned {len(facts)} route(s): "
                + (
                    ", ".join(f"{f.method} {f.url}" for f in facts[:5])
                    if facts else "(none)"
                )
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_go_status_codes(diff_files)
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
    facts = extract_consumer_facts(diff_files)
    matched = _matches(facts, contract)
    if matched:
        return [Verdict(
            check="endpoint_called", passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{contract.endpoint.method} {contract.endpoint.path} "
                f"called at {matched[0].file_path}:{matched[0].line_no}"
            ),
        )]
    return [Verdict(
        check="endpoint_called", passed=False,
        detail=(
            f"Contract requires consumer to call "
            f"{contract.endpoint.method} {contract.endpoint.path}; "
            f"Go diff has no matching client call. "
            f"Scanned {len(facts)} call(s): "
            + (
                ", ".join(f"{f.method} {f.url}" for f in facts[:5])
                if facts else "(none)"
            )
        ),
    )]


__all__ = [
    "detect_framework",
    "extract_producer_facts",
    "extract_consumer_facts",
    "verify_producer",
    "verify_consumer",
]
