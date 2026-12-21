"""C# / ASP.NET adapter — contract producer + consumer verification.

Phase 4 of the contract enforcement architecture. Same shape as the
TypeScript adapter (Phase 3): regex-based pattern extraction from
diff files, returning `Verdict` rows uniform across language
adapters.

Supported patterns:

  Producer (server-side):
    - Classic controllers: [Route("api/...")], [HttpPost("templates")],
      [HttpPost], etc. Class-level + method-level routes combine.
    - Minimal API: app.MapGet("/path", handler), app.MapPost(...),
      WebApplication.MapGroup(...).MapPost(...).
    - Carter modules: app.MapPost("/path", ...) inside CarterModule.
    - AcceptVerbs / the CLR `…Attribute` spelling / app.MapMethods(...).

  Consumer (less common in C#, but covered):
    - HttpClient.PostAsync(url, content)
    - HttpClient.PostAsJsonAsync(url, data)
    - HttpClient.GetFromJsonAsync(url)
    - HttpClient.GetStringAsync / GetStreamAsync / GetByteArrayAsync(url)
    - HttpClient.SendAsync with HttpRequestMessage — both the constructor
      and the `{ Method = …, RequestUri = new Uri(…) }` object initializer

For Phase 4, we cover the patterns that Acme Backend V1 + Example
v1API actually use — verified by sampling commit diffs from each repo.
The Roslyn-based parser is a Phase 8+ enhancement; pattern adapter is
good enough for ~90% of real production code AND runs in shadow mode
before strict enforcement (same as TS adapter).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .diff_walk import added_lines_for, brace_delta, diff_lines
from .schema import Contract
from .typescript import (
    ExtractedHttpFact,
    Verdict,
    _http_paths_equivalent,
    _normalize_path,
)


def _is_csharp_file(path: str) -> bool:
    return path.endswith((".cs", ".csx"))


# ─────────────────────────────────────────────────────────────────────
# Framework detection
# ─────────────────────────────────────────────────────────────────────

def detect_framework(project_files: list[str]) -> str:
    """Returns one of: aspnet_controllers | aspnet_minimal_api | carter
    | unknown. Multi-paradigm projects pick the FIRST signal found."""
    blob = " ".join(project_files or [])
    blob_lower = blob.lower()
    if "carter" in blob_lower:
        return "carter"
    # Look for Program.cs minimal API hints. We can't sniff file
    # CONTENTS here without reading files — for now the controllers
    # path is the safe default for ASP.NET projects.
    if ".csproj" in blob_lower or "controllers/" in blob_lower:
        return "aspnet_controllers"
    if "program.cs" in blob_lower:
        return "aspnet_minimal_api"
    return "unknown"


# ─────────────────────────────────────────────────────────────────────
# Producer extraction
# ─────────────────────────────────────────────────────────────────────

# ── Producer extraction (2026-09-06 rewrite: one pass over the WHOLE diff) ──
# The old walk saw only `+` lines, seeded the class [Route] from the first
# match anywhere in the file, and never expanded ASP.NET's `[controller]` /
# `[action]` / `[area]` tokens — so every default-template controller yielded
# `/api/[controller]/x` (a route no agreement rule folds), the prefix of the
# SECOND controller in a file was the FIRST's, and `[HttpPost]` + `[Route("x")]`
# on the next line read as a new class prefix. This pass walks every line
# (added + context; removed lines only advance), tracks the enclosing class,
# its [Route]/[Area] and the MapGroup variables, and emits a fact for a route
# whose declaring attribute (or minimal-API call) is on an ADDED line.
#
# Second pass (2026-09-06 extractor audit, PR 461): an attribute template is
# read ONLY from a string literal (`nameof(X)` / a const / an expression
# skips the fact instead of collapsing to the bare class prefix), attribute
# groups survive removed lines and multi-line attributes, a body-only edit of
# an existing action still emits its fact, comments never become the action
# name, an unresolved `[controller]`/`[action]` token skips the fact, a new
# controller class resets the class prefix/area, several class-level
# `[Route]`s emit one fact each, and nested `MapGroup` chains join every prefix.
_CLASS_DECL_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)")
_STRING_LIT_RE = re.compile(r"[$@]*\"(?:[^\"\\]|\\.)*\"")
# A balanced attribute argument list — quotes and one level of nested parens
# (`nameof(X)`, `typeof(T)`) are opaque.
_ARGS = (r"\((?:[^()\"]|\"(?:[^\"\\]|\\.)*\"|"
         r"\((?:[^()\"]|\"(?:[^\"\\]|\\.)*\")*\))*\)")
# Every attribute has a CLR name with an `Attribute` suffix and C# accepts
# either spelling; `[HttpGetAttribute("x")]` used to match nothing and the
# action's route went MISSING — a false `endpoint_registered` FAIL on a real
# registration (2026-09-06 audit-2, C-4).
_ATTR_SUFFIX = r"(?:Attribute)?"
_HTTP_ATTR_RE = re.compile(
    r"\bHttp(?P<verb>Get|Post|Put|Patch|Delete|Head|Options)" + _ATTR_SUFFIX
    + r"\b\s*(?P<args>" + _ARGS + r")?")
_ROUTE_ATTR_RE = re.compile(r"\bRoute" + _ATTR_SUFFIX + r"\s*(?P<args>" + _ARGS + r")")
_AREA_ATTR_RE = re.compile(r"\bArea" + _ATTR_SUFFIX + r"\s*\(\s*\"(?P<area>[^\"]+)\"")
# `[AcceptVerbs("GET", "POST")]` / `[AcceptVerbs("GET", "POST", Route = "x")]`
# — MVC's multi-verb attribute; the template is the NAMED `Route` argument.
_ACCEPT_VERBS_RE = re.compile(r"\bAcceptVerbs" + _ATTR_SUFFIX + r"\s*(?P<args>" + _ARGS + r")")
_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD",
                         "OPTIONS", "TRACE"})
_ARG_STRING_RE = re.compile(r"[$@]*\"(?P<lit>(?:[^\"\\]|\\.)*)\"")
_NAMED_ROUTE_ARG_RE = re.compile(r"\bRoute\s*=\s*[$@]*\"(?P<lit>(?:[^\"\\]|\\.)*)\"")
_NAMED_ROUTE_KEY_RE = re.compile(r"\bRoute\s*=(?!=)")
# `("api/x", …)` / `(@"api/x")` / `($"api/{id}")` — the template is the FIRST
# positional argument and it must be a string literal.
_TEMPLATE_LITERAL_RE = re.compile(r"^\(\s*[$@]*\"(?P<lit>(?:[^\"\\]|\\.)*)\"")
# `(Name = "X")` / `(Order = 1)` / `()` — a named-argument-only list: no template.
_NAMED_ARG_FIRST_RE = re.compile(r"^\(\s*(?:[A-Za-z_]\w*\s*=(?!=)|\))")
_CONTROLLER_MARKER_RE = re.compile(
    r"\b(?:ApiController" + _ATTR_SUFFIX + r"\b|Route" + _ATTR_SUFFIX
    + r"\s*\(|Controller\s*\])")
_CONTROLLER_FILE_RE = re.compile(r"([A-Za-z_]\w*?)Controller\.cs$")
# Minimal API: app.MapGet("/path", …), g.MapPost(…) where `g` is a MapGroup var,
# app.MapGroup("/a").MapGroup("/b").MapGet("/c", …)
_MAP_VERB_RE = re.compile(r"\.Map(?P<verb>Get|Post|Put|Patch|Delete)\(\s*\"(?P<path>[^\"]+)\"")
# `app.MapMethods("/x", new[] { "GET", "POST" }, handler)` — one registration
# serving several verbs; unmatched until 2026-09-06 audit-2 (C-4), so the
# contract's route read as "never registered".
_MAP_METHODS_RE = re.compile(r"\.MapMethods\(\s*\"(?P<path>[^\"]+)\"\s*,")
# `HttpMethods.Get` / `HttpMethod.Post` constants alongside the "GET" literals,
# and the C# 12 collection expression `["GET", "POST"]` (2026-09-06 skeptic).
_MAP_VERB_TOKEN_RE = re.compile(
    r"\"(?P<lit>[A-Za-z]+)\"|\bHttpMethods?\s*\.\s*(?P<member>[A-Za-z]+)")
_VERB_COLLECTION_RE = re.compile(r"\{(?P<body>[^{}]*)\}|\[(?P<body2>[^\[\]]*)\]")
_PLAIN_STRING_RE = re.compile(r"\"([^\"]*)\"")
_MAPGROUP_LIT_RE = re.compile(r"\bMapGroup\(\s*\"(?P<prefix>[^\"]*)\"")
_GROUP_ASSIGN_RE = re.compile(r"\b(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<expr>[^;=]*\bMapGroup\([^;]*)")
_STMT_RECV_RE = re.compile(r"^\s*(?:return\s+|await\s+)?(?P<recv>[A-Za-z_]\w*)\s*\.")
# A call whose path literal sits on the NEXT line (prettier / dotnet-format
# wrap the first argument) — the line ends right after the opening paren.
_OPEN_MAP_RE = re.compile(r"\.Map(?:Get|Post|Put|Patch|Delete|Group|Methods)\(\s*$")
# A method-CHAIN continuation line — `offers`\n`    .MapGet("/current", …)`.
_CHAIN_CONT_RE = re.compile(r"^\s*\.\s*[A-Za-z_]")
_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)(/|$)|(Tests?|Spec|Specs)\.cs$|\.Tests?/", re.I)


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path or ""))


def _is_absolute_template(tpl: str | None) -> bool:
    """`~/…` or `/…` — an ASP.NET template that IGNORES the controller prefix.
    On an action it overrides the verb attribute's own template (2026-09-06
    audit-2, C-3)."""
    t = (tpl or "").strip()
    return t.startswith(("/", "~/"))


def _refuses_class_prefix(tpl: str | None) -> bool:
    """Is this template disqualified from being the CLASS prefix? Only `~/`.

    A class-level `[Route("/api/[controller]")]` — the idiomatic ASP.NET Core
    spelling, one character from the same route without the slash — is still
    the controller's prefix; treating any leading `/` as "not a prefix" dropped
    it, so `[HttpGet("{id}")]` under it emitted `/api/Users` and the `{id}`
    vanished into a false route_lock violation (2026-09-06 round-2 skeptic)."""
    return (tpl or "").strip().startswith("~/")


def _combine_route(class_prefix: str, method_path: str) -> str:
    """Compose class-level + method-level routes into a full path. A method
    template that starts with `/` or `~/` is ABSOLUTE in ASP.NET (it ignores
    the controller prefix). The `~` is stripped from EITHER side: a `~/`
    template that reached the class-prefix slot used to emit the literal
    `/~/legacy/offers/{id}` — a route no agreement rule folds (2026-09-06
    audit-2, C-3)."""
    mp = (method_path or "").strip()
    if mp.startswith("~/"):
        mp = mp[1:]
    if mp.startswith("/"):
        return "/" + mp.strip("/") if mp.strip("/") else "/"
    cp = (class_prefix or "").strip()
    if cp.startswith("~/"):
        cp = cp[1:]
    cp = cp.strip("/")
    mp = mp.strip("/")
    if cp and mp:
        return f"/{cp}/{mp}"
    if cp:
        return f"/{cp}"
    if mp:
        return f"/{mp}"
    return "/"


def _join_group(prefix: str, *paths: str) -> str:
    """Minimal-API join: a MapGroup prefix + route templates (which always
    start with `/` and are RELATIVE to the group, unlike controller
    attributes). Every nested group prefix joins in order."""
    segs = [s for s in ((p or "").strip("/") for p in (prefix, *paths)) if s]
    return "/" + "/".join(segs) if segs else "/"


def _expand_tokens(path: str, controller: str, action: str, area: str) -> str | None:
    """ASP.NET route tokens → their values (`[controller]` from the enclosing
    class or the file name, `[action]` from the decorated method, `[area]` from
    `[Area("…")]`). None when a token has NO value: a fact carrying a literal
    `[controller]` (or a `{controller}` wildcard) names no route and would only
    ever agree with garbage (2026-09-06 audit, item h)."""
    values = {"controller": controller, "action": action, "area": area}
    unresolved = False

    def _sub(m: "re.Match[str]") -> str:
        nonlocal unresolved
        val = values.get(m.group(1).lower()) or ""
        if not val:
            unresolved = True
        return val or m.group(0)

    out = re.sub(r"\[(controller|action|area)\]", _sub, path, flags=re.I)
    return None if unresolved else out


def _normalize_dotnet_template(path: str) -> str:
    """`{id:int}` / `{id?}` / `{*slug}` / `{id:regex(^\\d{{3}}$)}` → `{id}`.
    Brace-balanced so a regex constraint with its own `{n}` quantifiers (or the
    doubled `{{n}}` C# form) folds to ONE param token."""
    if not path:
        return ""
    out: list[str] = []
    i, n = 0, len(path)
    while i < n:
        ch = path[i]
        if ch != "{":
            out.append(ch)
            i += 1
            continue
        depth, j = 0, i
        while j < n:
            if path[j] == "{":
                depth += 1
            elif path[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        token = path[i + 1:j].strip("{}")      # `$"x/{{id}}"` interpolation-escaped braces
        m = re.match(r"\*{0,2}([A-Za-z_][A-Za-z0-9_]*)", token)
        out.append("{" + (m.group(1) if m else "p") + "}")
        i = j + 1
    return "".join(out)


def _normalize_dotnet_route(path: str) -> str:
    """Template-token fold, then the shared path normalization."""
    return _normalize_path(_normalize_dotnet_template(path))


def _attr_template(args: str | None) -> str | None:
    """The route template of an attribute argument list: `""` for a bare
    attribute (`[HttpGet]`, `[HttpGet(Name = "x")]`, `[HttpGet()]`), the
    literal for `("x")` / `(@"x")` / `($"x/{{id}}")` / `("x", Name = "y")`,
    and None when the first argument is NOT a string literal (`nameof(Get)`,
    `Routes.Create`, a const) — the template is unknowable from the diff, so
    the caller skips the fact instead of pinning the bare class prefix."""
    a = (args or "").strip()
    if not a or a == "()":
        return ""
    m = _TEMPLATE_LITERAL_RE.match(a)
    if m:
        return m.group("lit")
    if _NAMED_ARG_FIRST_RE.match(a):
        return ""
    return None


def _accept_verbs(args: str | None) -> tuple[list[str], str | None]:
    """`[AcceptVerbs("GET", "POST")]` / `[AcceptVerbs("GET", "POST", Route =
    "x")]` → (verbs, template). The verbs are the positional string literals;
    the template is the NAMED `Route` argument — `""` when absent (the action
    then serves the class prefix or a sibling `[Route]`, exactly like a bare
    `[HttpPost]`), and None when the `Route =` value is not a literal, which
    makes the route unknowable from the diff so the caller skips the fact.
    No literal verbs (`[AcceptVerbs(Verbs)]`) → no facts."""
    a = (args or "").strip()
    body = a[1:-1] if a.startswith("(") and a.endswith(")") else a
    tpl: str | None = ""
    named = _NAMED_ROUTE_ARG_RE.search(body)
    if named:
        tpl = named.group("lit")
        body = body[:named.start()]
    elif _NAMED_ROUTE_KEY_RE.search(body):
        tpl = None
    verbs: list[str] = []
    for lit in _ARG_STRING_RE.findall(body):
        v = lit.strip().upper()
        if v in _HTTP_VERBS and v not in verbs:
            verbs.append(v)
    return verbs, tpl


def _strip_cs_comments(text: str) -> str:
    """Drop a trailing `// …` and every `/* … */` from ONE line, quote-aware
    (`"http://x"` is not a comment). Applied before any attribute / declaration
    regex so `[HttpPost] // creates (x)` never yields the action `creates`."""
    out: list[str] = []
    i, n = 0, len(text)
    quote = False
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = False
            i += 1
            continue
        if ch == '"':
            quote = True
            out.append(ch)
            i += 1
            continue
        if text.startswith("//", i):
            break
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                break
            out.append(" ")
            i = j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decl_tail(text: str) -> str:
    """The declaration that follows the LEADING attribute brackets on a line
    (`[HttpGet("{id}")] [Authorize] public IActionResult Get(int id) => …` →
    `public IActionResult Get(int id) => …`). Bracket-depth + quote aware, so
    a `]` inside a template literal never ends the attribute early."""
    s = text.strip()
    while s.startswith("["):
        depth, i, quote = 0, 0, False
        while i < len(s):
            ch = s[i]
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    quote = False
            elif ch == '"':
                quote = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        s = s[i + 1:].lstrip()
    return s


def _action_name(decl: str) -> str:
    """The `[action]` value: the identifier that opens the parameter list of
    the decorated method, read AFTER the leading attributes and comments are
    dropped and generics folded (`Task<ActionResult<Dto>> Get(` → `Get`).
    Parameter attributes (`[FromBody] Dto d`) sit inside the parens and never
    reach the scan."""
    t = _decl_tail(_strip_cs_comments(decl))
    for _ in range(3):
        t = re.sub(r"<[^<>]*>", "", t)
    m = re.search(r"\b([A-Za-z_]\w*)\s*\(", t)
    return m.group(1) if m else ""


def _class_info(decl: str) -> tuple[str, bool]:
    """(class name, inherits a *Controller / *ControllerBase base) — '' when
    the line declares no class."""
    m = re.search(r"\bclass\s+(?P<name>[A-Za-z_]\w*)(?:<[^>]*>)?\s*(?::\s*(?P<bases>[^{]*))?", decl)
    if not m:
        return "", False
    bases_ok = False
    for base in (m.group("bases") or "").split(","):
        b = re.sub(r"<.*", "", base.strip()).split(".")[-1]
        if b.endswith(("Controller", "ControllerBase")):
            bases_ok = True
    return m.group("name"), bases_ok


def _controller_value(name: str) -> str:
    """ASP.NET's `[controller]` value: the class name minus a `Controller`
    suffix, or the name AS-IS when it has no suffix."""
    return name[:-len("Controller")] if name.endswith("Controller") and len(name) > len("Controller") else name


@dataclass
class _CsState:
    controller: str = ""
    prefixes: list[str] = field(default_factory=list)   # class-level [Route] templates
    area: str = ""
    groups: dict[str, str] = field(default_factory=dict)  # MapGroup var → joined prefix
    # The class-level [Route] of the CURRENT class sits on an ADDED line — the
    # todo moved the controller prefix, so every action under it now serves a
    # NEW path even though its own attribute lines are untouched CONTEXT.
    # Without this the prefix-only move emitted ZERO facts and verify_producer
    # failed `endpoint_registered` on a todo that did exactly what the contract
    # asked (2026-09-06 audit-2, C-2). Reset by every class boundary, so an
    # untouched action under an untouched class still emits nothing.
    prefix_added: bool = False


def _is_controller_decl(decl: str, attrs_text: str) -> bool:
    """Does this class declaration open a CONTROLLER context — a `*Controller`
    name, a `*Controller`/`*ControllerBase` base, or an `[ApiController]` /
    `[Route]` / `[Controller]` decoration? A helper DTO declared above the
    controller does not, and must not take its prefix over."""
    name, bases_ok = _class_info(decl)
    if not name:
        return False
    return bool(bases_ok or _controller_value(name) != name
                or _CONTROLLER_MARKER_RE.search(attrs_text or ""))


def _enter_class(st: _CsState, decl: str, attrs_text: str, from_header: bool = False) -> None:
    """A class declaration. A CONTROLLER (name suffix, a *Controller base, or
    an [ApiController]/[Route]/[Controller] decoration) opens a new context:
    the previous class's prefix/area never leak into it. Any other class (a
    DTO nested in the controller, a helper declared above it) keeps the
    enclosing context and is never adopted as the `[controller]` value.

    Entering a class also CLEARS `st.prefix_added`; the caller re-arms it when
    the class's own `[Route]` line is the one that changed."""
    name, _bases_ok = _class_info(decl)
    if not name or not _is_controller_decl(decl, attrs_text):
        return
    new = _controller_value(name)
    if from_header:
        # `@@ … @@ public class UsersController : ControllerBase` — git's
        # function context names the enclosing class when its line fell
        # outside the hunk; a DIFFERENT class than the one tracked resets.
        if new != st.controller:
            st.controller, st.prefixes, st.area = new, [], ""
            st.prefix_added = False
        return
    st.controller, st.prefixes, st.area = new, [], ""
    st.prefix_added = False
    for am in _AREA_ATTR_RE.finditer(attrs_text or ""):
        st.area = am.group("area")
    for rm in _ROUTE_ATTR_RE.finditer(attrs_text or ""):
        tpl = _attr_template(rm.group("args"))
        if tpl is not None:
            st.prefixes.append(tpl)


def _seed_class_prefix(diff_text: str) -> str:
    """Compatibility helper: the FIRST class-level [Route("prefix")] anywhere in
    the diff (added, context, or removed lines). The producer walk below tracks
    the prefix per class instead; this stays for callers/tests that want the
    single seed."""
    for raw in (diff_text or "").splitlines():
        line = raw[1:] if raw[:1] in "+- " else raw
        if line.strip().startswith(("//", "/*", "*")):
            continue
        m = _ROUTE_ATTR_RE.search(line)
        if m and not _HTTP_ATTR_RE.search(line) and line.strip().startswith("["):
            return _attr_template(m.group("args")) or ""
    return ""


def _diff_lines(diff_text: str) -> list[tuple[str, str, int]]:
    """[(kind, text, new_line_no)] — the shared `diff_walk.diff_lines` walk
    (CRLF-safe, strict `@@ … @@ trailing` header parse, kind `"@"` rows carry
    the hunk's function-context text). Kept as the module-private name the
    walk below and older callers use."""
    return diff_lines(diff_text)


def _bracket_delta(text: str) -> int:
    """Net open `[`/`(` on an attribute line with string literals blanked —
    > 0 means the attribute continues on the next line."""
    code = _STRING_LIT_RE.sub("", text)
    return code.count("[") + code.count("(") - code.count("]") - code.count(")")


def _attr_unit(lines: list[tuple[str, str, int]], j: int) -> tuple[str, str, int, int]:
    """One attribute (possibly spanning lines) starting at lines[j] →
    (kind, joined_text, first_line_no, next_index). `[HttpPost(\n "invite",\n
    Name = "X")]` is ONE unit whose closing bracket sits on a later line; the
    old per-line walk read only `[HttpPost(` and lost the template (2026-09-06
    extractor audit). Removed lines are skipped, a hunk header ends the unit."""
    kind, text, no = lines[j]
    parts = [_strip_cs_comments(text)]
    added = kind == "+"
    depth = _bracket_delta(parts[0])
    k = j + 1
    while depth > 0 and k < len(lines) and k - j < 12:
        kk, tt, _n = lines[k]
        if kk == "@":
            break
        k += 1
        if kk == "-":
            continue
        code = _strip_cs_comments(tt).strip()
        parts.append(code)
        added = added or kk == "+"
        depth += _bracket_delta(code)
    return ("+" if added else " ", " ".join(parts), no, k)


def _is_comment(text: str) -> bool:
    st = text.strip()
    return st.startswith(("//", "/*", "*", "///"))


def _body_has_added(lines: list[tuple[str, str, int]], start: int, limit: int = 400) -> bool:
    """True when the member declared at lines[start] has an ADDED line inside
    its body: a body-only edit of an existing action (context attribute +
    context declaration + `+` statements) still touches that endpoint, so its
    fact is emitted (2026-09-06 audit, item g). Stops at the body's closing
    brace, an expression-bodied `;`, or the next hunk."""
    depth, opened = 0, False
    for idx in range(start, min(len(lines), start + limit)):
        kind, text, _no = lines[idx]
        if kind == "@":
            return False
        if kind == "+":
            return True
        if kind == "-":
            continue
        code = _STRING_LIT_RE.sub("", _strip_cs_comments(text))
        depth += code.count("{") - code.count("}")
        opened = opened or "{" in code
        if opened and depth <= 0:
            return False
        if not opened and ";" in code:
            return False
    return False


def _join_open_call(lines: list[tuple[str, str, int]], i: int, open_re: "re.Pattern[str]") -> tuple[str, bool]:
    """lines[i] joined with the following 1-2 non-removed lines when it ends
    right after an opening paren (`app.MapGet(` / `PostAsJsonAsync(` / `new
    HttpRequestMessage(HttpMethod.Put,`) — the path literal sits on the next
    line. Returns (joined_text, any_line_added)."""
    kind, text, _no = lines[i]
    joined = _strip_cs_comments(text)
    added = kind == "+"
    j, n = i + 1, 0
    while n < 2 and j < len(lines) and open_re.search(joined):
        k2, t2, _ = lines[j]
        j += 1
        if k2 == "-":
            continue
        if k2 == "@":
            break
        joined += " " + _strip_cs_comments(t2).strip()
        added = added or k2 == "+"
        n += 1
    return joined, added


def _note_group_assign(text: str, groups: dict[str, str]) -> None:
    """`var users = v1.MapGroup("/users")` → users ↦ <v1's prefix>/users;
    a chained `app.MapGroup("/a").MapGroup("/b")` joins every prefix."""
    m = _GROUP_ASSIGN_RE.search(text)
    if not m:
        return
    expr = m.group("expr")
    rm = _STMT_RECV_RE.match(expr)
    base = groups.get(rm.group("recv"), "") if rm else ""
    groups[m.group("var")] = _join_group(base, *_MAPGROUP_LIT_RE.findall(expr))


def _map_methods_verbs(rest: str) -> list[str]:
    """The verb list of `MapMethods("/x", new[] { "GET", "POST" }, h)` — the
    HTTP verbs quoted inside the FIRST collection initializer after the path
    (`new[] { … }` / `new List<string> { … }` / `new string[] { … }`). Empty
    when the verbs come from a variable: unknowable from the diff, so no fact
    rather than a guessed one."""
    # The FIRST collection that actually names verbs: `new[] { … }` puts an
    # empty `[]` before its brace body, and a C# 12 collection expression puts
    # the verbs in the brackets themselves.
    out: list[str] = []
    body = ""
    for m in _VERB_COLLECTION_RE.finditer(rest or ""):
        cand = m.group("body") if m.group("body") is not None else (m.group("body2") or "")
        if any((tm.group("lit") or tm.group("member") or "").upper() in _HTTP_VERBS
               for tm in _MAP_VERB_TOKEN_RE.finditer(cand)):
            body = cand
            break
    if not body:
        return []
    # `"GET"` literals AND `HttpMethods.Get` / `HttpMethod.Post` constants — all
    # three are idiomatic, and reading only the literals made a real
    # registration read as "never registered" (2026-09-06 round-2 skeptic).
    for tm in _MAP_VERB_TOKEN_RE.finditer(body):
        v = (tm.group("lit") or tm.group("member") or "").strip().upper()
        if v in _HTTP_VERBS and v not in out:
            out.append(v)
    return out


def _minimal_api_facts(text: str, groups: dict[str, str]) -> list[tuple[str, str]]:
    """[(VERB, full_path)] for every `.MapX("…")` / `.MapMethods("…", […])` on
    the line; the receiver's group prefix and every `MapGroup("…")` chained
    before the call join in."""
    hits: list[tuple[int, list[tuple[str, str]]]] = []
    for m in _MAP_VERB_RE.finditer(text):
        hits.append((m.start(), [(m.group("verb").upper(), m.group("path"))]))
    for m in _MAP_METHODS_RE.finditer(text):
        path = m.group("path")
        hits.append((m.start(), [(v, path) for v in _map_methods_verbs(text[m.end():])]))
    out: list[tuple[str, str]] = []
    for start, pairs in sorted(hits, key=lambda h: h[0]):
        head = text[:start].rsplit(";", 1)[-1]
        head = head.rsplit("=", 1)[-1] if "=" in head and "=>" not in head else head
        rm = _STMT_RECV_RE.match(head + ".")
        base = groups.get(rm.group("recv"), "") if rm else ""
        groups_in_head = _MAPGROUP_LIT_RE.findall(head)
        for verb, path in pairs:
            out.append((verb, _join_group(base, *groups_in_head, path)))
    return out


def _statement_unit(lines: list[tuple[str, str, int]], i: int) -> tuple[str, bool, int]:
    """lines[i] joined with (a) a wrapped first argument and (b) the method
    CHAIN continuation lines hanging off it → (joined_text, any_line_added,
    next_index).

    `var offers = app.MapGroup("/api/offers");` / `offers` /
    `    .MapGet("/current", …)` is how dotnet-format writes a multi-route
    group. The receiver sat on its OWN line, so the `.MapGet` line resolved no
    receiver and the fact was `GET /current` — the group prefix LOST. That is
    exactly the prefix-lost shape feedforward now refuses (fewer static
    segments than the declared path) and route_lock reads as a foreign route
    (2026-09-06 audit-2, C-1). The consumed continuation lines are returned as
    `next_index`, so a chained call is never scanned — or emitted — twice."""
    joined, added = _join_open_call(lines, i, _OPEN_MAP_RE)
    j, nxt, hops = i + 1, i + 1, 0
    while j < len(lines) and hops < 8:
        kind, text, _no = lines[j]
        if kind == "-":
            j += 1
            continue
        if kind == "@":
            break
        code = _strip_cs_comments(text)
        if not code.strip():
            # a comment-only / blank / #region line does not END the chain
            # (2026-09-06 round-2 critic C1: it terminated the join and the
            # MapGroup prefix was lost on the registration below it)
            j += 1
            nxt = max(nxt, j)
            continue
        if not _CHAIN_CONT_RE.match(code):
            break
        sub, sub_added = _join_open_call(lines, j, _OPEN_MAP_RE)
        # PER-CALL added-ness (2026-09-06 round-2 skeptic): adding one fluent
        # modifier line (`.RequireAuthorization()`) to an existing chain used to
        # mark the WHOLE statement added, so every untouched `.MapX` in it
        # became a producer fact and a route_lock violation. A chained call is
        # emitted only when ITS OWN line is added — the receiver line is joined
        # purely to resolve the group prefix.
        if sub_added:
            joined += " " + sub.strip()
        else:
            groups_only = _MAPGROUP_LIT_RE.search(sub)
            if groups_only:
                joined += " " + sub.strip()
        added = added or sub_added
        j += 1
        nxt, hops = j, hops + 1
    return joined, added, nxt


def _route_attr_added(units: list) -> bool:
    """Did an ADDED attribute line carry `[Route(...)]` or `[Area(...)]` — the
    only attributes that change what path a controller serves? An added
    `[Authorize]` / `[Produces]` / `[ApiController]` must not arm the
    prefix-changed licence (2026-09-06 round-2 skeptic)."""
    for kind, text, _no in (units or []):
        if kind != "+":
            continue
        if _ROUTE_ATTR_RE.search(text or "") or _AREA_ATTR_RE.search(text or ""):
            return True
    return False


def _attribute_group(lines: list[tuple[str, str, int]], i: int, st: _CsState,
                     file_path: str, facts: list[ExtractedHttpFact]) -> int:
    """Consume the attribute group starting at lines[i] (consecutive attribute
    lines — removed lines are SKIPPED, not a group boundary — then the
    declaration they decorate). A class declaration updates the state; a
    method declaration emits one fact per verb × class prefix when any line of
    the group, the declaration, or the body is added. Returns the next index."""
    j = i
    units: list[tuple[str, str, int]] = []
    inline_decl = ""
    last_unit_start = i
    while j < len(lines):
        k_kind, k_text, _k_no = lines[j]
        if k_kind == "-":
            j += 1
            continue
        if k_kind == "@" or not _strip_cs_comments(k_text).strip().startswith("["):
            break
        last_unit_start = j
        u_kind, u_text, u_no, j = _attr_unit(lines, j)
        units.append((u_kind, u_text, u_no))
        tail = _decl_tail(u_text)
        if tail and ("(" in tail or _CLASS_DECL_RE.search(tail)):
            inline_decl = tail          # `[HttpGet("{id}")] public IActionResult Get(int id) => …`
            break
    k = j
    decl, decl_added, decl_idx = "", False, -1
    if inline_decl:
        decl, decl_added, decl_idx = inline_decl, units[-1][0] == "+", last_unit_start
    else:
        while k < len(lines) and (lines[k][0] == "-" or not lines[k][1].strip() or _is_comment(lines[k][1])):
            k += 1
        if k < len(lines) and lines[k][0] != "@":
            decl, decl_added, decl_idx = _strip_cs_comments(lines[k][1]), lines[k][0] == "+", k
    attrs_text = " ".join(u[1] for u in units)
    attrs_added = any(u[0] == "+" for u in units)
    if not decl.strip() or _CLASS_DECL_RE.search(decl):
        if _CLASS_DECL_RE.search(decl):
            _enter_class(st, decl, attrs_text)
            if _is_controller_decl(decl, attrs_text):
                # The controller's OWN [Route] line changed → every action of
                # this class now serves a new path (see _CsState.prefix_added).
                # ONLY the route-bearing attribute arms it: adding [Authorize]
                # or [Produces] to a controller changes no path, and arming on
                # any added attribute turned every untouched action into a
                # producer fact — false facts that re-pin contracts and raise
                # route_lock violations (2026-09-06 round-2 skeptic).
                st.prefix_added = bool(_route_attr_added(units) and st.prefixes)
            return (decl_idx + 1) if not inline_decl else j
        # Attributes with no declaration in the hunk (the legacy seed shape):
        # a lone class-level [Route]/[Area] still names the prefix.
        for am in _AREA_ATTR_RE.finditer(attrs_text):
            st.area = am.group("area")
        routes = [_attr_template(rm.group("args")) for rm in _ROUTE_ATTR_RE.finditer(attrs_text)] \
            if not (_HTTP_ATTR_RE.search(attrs_text) or _ACCEPT_VERBS_RE.search(attrs_text)) else []
        if any(r is not None for r in routes):
            st.prefixes = [r for r in routes if r is not None]
            st.prefix_added = _route_attr_added(units)
        return j
    action = _action_name(decl)
    verbs: list[tuple[str, str | None, str | None, bool, int, int]] = []
    method_routes: list[tuple[str | None, int]] = []
    for pos, (_k, u_text, u_no) in enumerate(units):
        http_ms = list(_HTTP_ATTR_RE.finditer(u_text))
        accepted: list[tuple[str, str | None]] = []
        for am in _ACCEPT_VERBS_RE.finditer(u_text):
            a_verbs, a_tpl = _accept_verbs(am.group("args"))
            accepted.extend((v, a_tpl) for v in a_verbs)
        if http_ms or accepted:
            in_unit = [_attr_template(rm.group("args")) for rm in _ROUTE_ATTR_RE.finditer(u_text)]
            for hm in http_ms:
                verbs.append((hm.group("verb").upper(), _attr_template(hm.group("args")),
                              in_unit[0] if in_unit else None, bool(in_unit), u_no, pos))
            for a_verb, a_tpl in accepted:
                verbs.append((a_verb, a_tpl, in_unit[0] if in_unit else None,
                              bool(in_unit), u_no, pos))
        else:
            for rm in _ROUTE_ATTR_RE.finditer(u_text):
                method_routes.append((_attr_template(rm.group("args")), pos))
    # A `[Route("v1/users")]` line ABOVE a `[HttpGet("{id}")]` that carries its
    # own template is the CLASS prefix whose class line fell outside the hunk
    # (the legacy seed shape) — not a second method template. A `[Route]`
    # beside a bare `[HttpPost]` is the method's template. An ABSOLUTE
    # `[Route("~/…")]` is never a class prefix: promoting it put the `~` in the
    # prefix slot, where `_combine_route` did not strip it, and the verb
    # template was appended on top — `GET /~/legacy/offers/{id}/{id}` for an
    # action that serves `GET /legacy/offers/{id}` (2026-09-06 audit-2, C-3).
    # …and only when the class prefix is still UNKNOWN. Once the controller's
    # own `[Route]` has been read, a `[Route]` above an action is that action's
    # route (2026-09-06 round-2 skeptic: `[Route("/health/offers")]` inside a
    # class whose prefix we already knew was being promoted over it).
    if method_routes and verbs and any(v[1] for v in verbs) and not st.prefixes:
        first_route, first_pos = method_routes[0]
        if (first_pos < min(v[5] for v in verbs) and first_route is not None
                and not _refuses_class_prefix(first_route)):
            st.prefixes = [first_route]
            method_routes = method_routes[1:]
    # An absolute method-level `[Route]` REPLACES both the controller prefix
    # and the verb attribute's own template — that is what `~/` / `/` mean.
    abs_route = next((r for r, _p in method_routes
                      if r is not None and _is_absolute_template(r)), None)
    added = attrs_added or decl_added \
        or (decl_idx >= 0 and _body_has_added(lines, decl_idx)) \
        or bool(st.prefix_added and verbs)
    if not added:
        return j
    for verb, tpl, rpath, has_route, u_no, _pos in verbs:
        mp = abs_route
        if mp is None:
            if tpl is None:
                continue                   # (a) non-literal template → unknowable
            mp = tpl
            if not mp and has_route:
                if rpath is None:
                    continue
                mp = rpath
            if not mp and method_routes:
                if method_routes[0][0] is None:
                    continue
                mp = method_routes[0][0]
        # An absolute route ignores every class prefix — iterating them would
        # only emit the same fact once per `[Route]` on the class.
        for prefix in ([""] if abs_route is not None else (st.prefixes or [""])):
            full = _expand_tokens(_combine_route(prefix, mp), st.controller, action, st.area)
            if full is None:
                continue                   # (h) unresolved [controller]/[action]
            facts.append(ExtractedHttpFact(
                role="producer", method=verb, url=_normalize_dotnet_route(full),
                file_path=file_path, line_no=u_no, raw_snippet=decl.strip()[:200],
            ))
    return j


def extract_producer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    """Scan a producer-side C# diff for route registrations (see the
    module note above for what this pass tracks). Test projects never SERVE
    routes and are skipped."""
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_csharp_file(file_path) or _is_test_path(file_path):
            continue
        lines = _diff_lines(diff_text or "")
        fm = _CONTROLLER_FILE_RE.search(file_path or "")
        st = _CsState(controller=fm.group(1) if fm else "")
        i = 0
        while i < len(lines):
            kind, text, ln_no = lines[i]
            if kind == "@":
                # A new hunk: the added-prefix licence (C-2) covers the actions
                # that share the hunk with the changed `[Route]` line, never a
                # later hunk whose enclosing class git did not name.
                st.prefix_added = False
                _enter_class(st, text, "", from_header=True)
                i += 1
                continue
            if kind == "-" or _is_comment(text):
                i += 1
                continue
            code = _strip_cs_comments(text)
            if code.strip().startswith("["):
                i = _attribute_group(lines, i, st, file_path, facts)
                continue
            if _CLASS_DECL_RE.search(code):
                _enter_class(st, code, "")
                i += 1
                continue
            joined, any_added, nxt = _statement_unit(lines, i)
            _note_group_assign(joined, st.groups)
            if any_added:
                for verb, path in _minimal_api_facts(joined, st.groups):
                    facts.append(ExtractedHttpFact(
                        role="producer", method=verb, url=_normalize_dotnet_route(path),
                        file_path=file_path, line_no=ln_no, raw_snippet=joined.strip()[:200],
                    ))
            i = nxt
    return facts


# ─────────────────────────────────────────────────────────────────────
# Consumer extraction
# ─────────────────────────────────────────────────────────────────────

# Nested generics: `GetFromJsonAsync<List<Dto>>` / `<Dictionary<string, List<Dto>>>`.
_GENERIC = r"(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)*>)"
# HttpClient.PostAsync(url, content), .PostAsJsonAsync(url, data),
# .GetFromJsonAsync<T>(url); a `"/api/x/" + id` concatenation tail is
# captured so the runtime piece folds to a `{p}` param.
# `GetStringAsync` / `GetStreamAsync` / `GetByteArrayAsync` are HttpClient's
# own read helpers; unmatched until 2026-09-06 audit-2 (C-4), so a consumer
# that used them read as "never called the endpoint".
_HTTPCLIENT_METHOD_RE = re.compile(
    r"\.\s*(?P<method>Get|Post|Put|Patch|Delete|Send)"
    r"(?P<kind>AsJsonAsync|FromJsonAsync|StringAsync|StreamAsync|ByteArrayAsync|Async)"
    + _GENERIC + r"?"
    r"\(\s*"
    r'(?P<interp>\$)?"(?P<url>[^"]*)"'
    r"(?P<concat>(?:\s*\+\s*(?:\"[^\"]*\"|[^+,)]+))*)",
)
# Kinds whose `Get…`/`Send…` spelling is ALSO an IDistributedCache / generic
# store API — a literal with no `/` is a cache key, not a route.
_SLASH_REQUIRED_KINDS = frozenset({"Async", "StringAsync", "StreamAsync", "ByteArrayAsync"})
# SendAsync(new HttpRequestMessage(HttpMethod.Put, "/api/x"))
_HTTP_REQUEST_MESSAGE_RE = re.compile(
    r'new\s+HttpRequestMessage\(\s*HttpMethod\.(?P<method>Get|Post|Put|Patch|Delete)\s*,\s*(?P<interp>\$)?"(?P<url>[^"]+)"'
    r"(?P<concat>(?:\s*\+\s*(?:\"[^\"]*\"|[^+,)]+))*)",
)
# Verbose: builder.WithUrl("/url").PostAsJsonAsync(...)
_HTTPCLIENT_VERB_RE = re.compile(
    r'HttpMethod\.(?P<method>Get|Post|Put|Patch|Delete)',
)
_OPEN_CLIENT_RE = re.compile(
    r"(?:AsJsonAsync|FromJsonAsync|StringAsync|StreamAsync|ByteArrayAsync|Async)"
    + _GENERIC + r"?\(\s*$|HttpMethod\.\w+\s*,\s*$")
# `new HttpRequestMessage { Method = …, RequestUri = new Uri(…) }` — the
# object-INITIALIZER spelling (the constructor form is _HTTP_REQUEST_MESSAGE_RE
# above). Only the constructor was read, so every initializer-built request was
# a false `endpoint_called` FAIL (2026-09-06 audit-2, C-4).
_NEW_REQ_INIT_RE = re.compile(r"\bnew\s+HttpRequestMessage\b\s*(?=\{|$)")
_INIT_METHOD_RE = re.compile(r"\bMethod\s*=\s*(?:new\s+)?HttpMethod\.(?P<method>[A-Za-z]+)")
_INIT_URI_RE = re.compile(r"\bRequestUri\s*=\s*new\s+Uri\s*\(")
_URI_LITERAL_RE = re.compile(r'(?P<interp>\$)?@?"(?P<lit>[^"]*)"')
_CONCAT_PIECE_RE = re.compile(r"\+\s*(?:\"(?P<lit>[^\"]*)\"|(?P<expr>[^+,)]+))")


def _apply_concat(url: str, concat: str) -> str:
    """`"/api/orders/" + id` → `/api/orders/{p}`; a literal piece keeps its
    text, a runtime piece folds to a param."""
    for m in _CONCAT_PIECE_RE.finditer(concat or ""):
        url += m.group("lit") if m.group("lit") is not None else "{p}"
    return url


def _consumer_url(raw: str, interpolated: bool = False, require_slash: bool = True) -> str:
    """A C# HttpClient URL literal → route path: drop scheme+host; in an
    interpolated `$"…"` literal fold the holes (`{id}`, `{_base}`) to a param.
    With `require_slash` (GetAsync / SendAsync — shared with IDistributedCache
    and friends) a literal with no `/` is a cache key, not a path → ''. The
    HttpClient-only methods (PostAsJsonAsync, GetFromJsonAsync, an
    HttpRequestMessage) keep a bare `"templates"` (relative to BaseAddress)."""
    u = (raw or "").strip()
    if "://" in u:
        u = u.split("://", 1)[1]
        u = u[u.find("/"):] if "/" in u else ""
    if not u or (require_slash and "/" not in u):
        return ""
    if interpolated:
        u = re.sub(r"^\{[^{}]*\}", "", u)          # `$"{_base}/api/x"` — the base head
        u = re.sub(r"\{[^{}]*\}", "{p}", u)
    return _normalize_path(u)


def _paren_body(text: str, open_idx: int) -> str:
    """The text between `text[open_idx] == "("` and its matching `)`,
    quote-aware. The whole tail when the call is not closed in `text`."""
    depth, i, quote, n = 0, open_idx, False, len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = False
        elif ch == '"':
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
        i += 1
    return text[open_idx + 1:]


def _join_init_block(lines: list[tuple[str, str, int]], i: int,
                     limit: int = 10) -> tuple[str, bool]:
    """lines[i] joined with the rest of its object initializer (`new
    HttpRequestMessage` / `{` / `Method = …,` / `RequestUri = …` / `};`) —
    dotnet-format writes one property per line, so the verb and the URL never
    share a line. Removed lines are skipped, a hunk header ends the join, and
    the join stops as soon as the initializer's braces balance."""
    kind, text, _no = lines[i]
    joined = _strip_cs_comments(text)
    added = kind == "+"
    depth, opened = brace_delta(joined), "{" in joined
    j, n = i + 1, 0
    while n < limit and j < len(lines) and not (opened and depth <= 0):
        k2, t2, _n2 = lines[j]
        j += 1
        if k2 == "-":
            continue
        if k2 == "@":
            break
        code = _strip_cs_comments(t2)
        joined += " " + code.strip()
        added = added or k2 == "+"
        depth += brace_delta(code)
        opened = opened or "{" in code
        n += 1
    return joined, added


# `Method = HttpMethod.Post` · `new HttpMethod("PATCH")` · `HttpMethod.Parse("PATCH")`
_INIT_METHOD_LIT_RE = re.compile(
    r'\bMethod\s*=\s*(?:new\s+HttpMethod\s*\(\s*"(?P<lit>[A-Za-z]+)"'
    r'|HttpMethod\s*\.\s*Parse\s*\(\s*"(?P<parsed>[A-Za-z]+)"'
    r'|(?:new\s+)?HttpMethod\s*\.\s*(?P<member>[A-Za-z]+))')


def _init_verb(blob: str) -> str:
    """The HTTP verb an object initializer's `Method =` names, or '' when it
    names none we can read.

    2026-09-06 round-2 skeptic: the old regex read only `HttpMethod.<Member>`
    and DEFAULTED everything else to GET, so `new HttpMethod("PATCH")` (the
    pre-.NET-5 idiom) became a positively WRONG `GET` fact and a false consumer
    violation, while `HttpMethod.Parse("PATCH")` became the verb `PARSE`.
    A verb we cannot read is UNKNOWN — no fact at all beats a wrong one; the
    absent `Method` (HttpRequestMessage's own GET default) still reads GET."""
    m = _INIT_METHOD_LIT_RE.search(blob or "")
    if not m:
        return "" if re.search(r"\bMethod\s*=", blob or "") else "GET"
    verb = (m.group("lit") or m.group("parsed") or m.group("member") or "").upper()
    return verb if verb in _HTTP_VERBS else ""


def _init_request_fact(blob: str) -> tuple[str, str] | None:
    """(VERB, url) of a `new HttpRequestMessage { … }` object initializer, or
    None when it carries no readable `RequestUri`. The path is the LAST string
    literal of the `new Uri(…)` argument list that looks like one — covering
    both `new Uri("/api/x", UriKind.Relative)` and `new Uri(baseUri, "/api/x")`
    — with a `+ id` concatenation tail folded to a param. `Method` defaults to
    GET: that is HttpRequestMessage's own default and the same fallback the
    SendAsync path already uses."""
    um = _INIT_URI_RE.search(blob)
    if not um:
        return None
    args = _paren_body(blob, um.end() - 1)
    lits = list(_URI_LITERAL_RE.finditer(args))
    if not lits:
        return None
    chosen = next((m for m in reversed(lits) if "/" in m.group("lit")), lits[0])
    url = _consumer_url(_apply_concat(chosen.group("lit"), args[chosen.end():]),
                        bool(chosen.group("interp")), require_slash=False)
    if not url:
        return None
    verb = _init_verb(blob)
    if not verb:
        return None      # a Method we cannot read is UNKNOWN, never a GET fact
    return (verb, url)


def extract_consumer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    """Scan a consumer-side C# diff for HttpClient calls."""
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_csharp_file(file_path) or _is_test_path(file_path):
            continue
        lines = _diff_lines(diff_text or "")
        for i, (kind, ln_text, ln_no) in enumerate(lines):
            if kind != "+" or _is_comment(ln_text):
                continue
            if _NEW_REQ_INIT_RE.search(_strip_cs_comments(ln_text)):
                blob, _init_added = _join_init_block(lines, i)
                got = _init_request_fact(blob)
                if got:
                    facts.append(ExtractedHttpFact(
                        role="consumer", method=got[0], url=got[1],
                        file_path=file_path, line_no=ln_no, raw_snippet=blob[:200]))
                continue
            joined, _added = _join_open_call(lines, i, _OPEN_CLIENT_RE)
            m = _HTTP_REQUEST_MESSAGE_RE.search(joined)
            if m:
                url = _consumer_url(_apply_concat(m.group("url"), m.group("concat")),
                                    bool(m.group("interp")), require_slash=False)
                if url:
                    facts.append(ExtractedHttpFact(
                        role="consumer", method=m.group("method").upper(), url=url,
                        file_path=file_path, line_no=ln_no, raw_snippet=joined[:200]))
                continue
            m = _HTTPCLIENT_METHOD_RE.search(joined)
            if m:
                raw_method = m.group("method").upper()
                if raw_method == "SEND":
                    m2 = _HTTPCLIENT_VERB_RE.search(joined)
                    raw_method = m2.group("method").upper() if m2 else "GET"
                # (l) only the Get… / Send… read helpers are shared with
                # non-HTTP APIs (IDistributedCache.GetAsync/GetStringAsync).
                strict = (m.group("method") in ("Get", "Send")
                          and m.group("kind") in _SLASH_REQUIRED_KINDS)
                url = _consumer_url(_apply_concat(m.group("url"), m.group("concat")),
                                    bool(m.group("interp")), require_slash=strict)
                if not url:
                    continue
                facts.append(ExtractedHttpFact(
                    role="consumer",
                    method=raw_method,
                    url=url,
                    file_path=file_path,
                    line_no=ln_no,
                    raw_snippet=joined[:200],
                ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Numeric forms are high-precision (StatusCode(400), ProducesResponseType(404),
# Results.StatusCode(409)). Symbolic forms are mapped best-effort:
#   - StatusCodes.Status404NotFound → capture the 3 digits after `Status`
#   - HttpStatusCode.NotFound → map the enum name → code
#   - named result helpers (NotFound()/BadRequest()/Ok()/...) → map name → code,
#     also matching Results.NotFound() / TypedResults.NotFound() forms.
# Advisory only.
_CS_HTTPSTATUSCODE_NAMES = {
    "Continue": 100, "SwitchingProtocols": 101,
    "OK": 200, "Created": 201, "Accepted": 202, "NoContent": 204,
    "ResetContent": 205, "PartialContent": 206,
    "MovedPermanently": 301, "Found": 302, "NotModified": 304,
    "TemporaryRedirect": 307, "PermanentRedirect": 308,
    "BadRequest": 400, "Unauthorized": 401, "PaymentRequired": 402,
    "Forbidden": 403, "NotFound": 404, "MethodNotAllowed": 405,
    "NotAcceptable": 406, "RequestTimeout": 408, "Conflict": 409,
    "Gone": 410, "LengthRequired": 411, "PreconditionFailed": 412,
    "RequestEntityTooLarge": 413, "RequestUriTooLong": 414,
    "UnsupportedMediaType": 415, "UnprocessableEntity": 422,
    "TooManyRequests": 429, "InternalServerError": 500,
    "NotImplemented": 501, "BadGateway": 502, "ServiceUnavailable": 503,
    "GatewayTimeout": 504,
}
# Named result helpers → status code. Matched both bare (NotFound())
# and qualified (Results.NotFound() / TypedResults.NotFound()).
_CS_RESULT_HELPERS = {
    "Ok": 200, "Created": 201, "Accepted": 202, "NoContent": 204,
    "BadRequest": 400, "Unauthorized": 401, "Forbid": 403,
    "NotFound": 404, "Conflict": 409, "UnprocessableEntity": 422,
}

# Numeric: StatusCode(400), ProducesResponseType(404),
# Results.StatusCode(409), TypedResults.StatusCode(500)
_CS_STATUS_NUMERIC = (
    re.compile(r"\bStatusCode\(\s*(\d{3})"),               # StatusCode(400) / Results.StatusCode(409)
    re.compile(r"\bProducesResponseType\(\s*(?:typeof\([^)]*\)\s*,\s*)?(\d{3})"),  # [ProducesResponseType(404)] / (typeof(X), 404)
)
# Symbolic enum: StatusCodes.Status404NotFound → 404
_CS_STATUSCODES_ENUM_RE = re.compile(r"\bStatusCodes\.Status(\d{3})")
# Symbolic enum: HttpStatusCode.NotFound → 404 (name lookup)
_CS_HTTPSTATUSCODE_RE = re.compile(r"\bHttpStatusCode\.([A-Za-z]+)")
# Named helpers: NotFound(), Conflict(), Created(, Accepted(, ... — also
# Results.NotFound() / TypedResults.NotFound(). The leading boundary
# accepts a `.` (qualified) or a non-word char (bare call).
_CS_RESULT_HELPER_RE = re.compile(
    r"(?:\bResults\.|\bTypedResults\.|(?<![\w.]))"
    r"(Ok|Created|Accepted|NoContent|BadRequest|Unauthorized|Forbid|"
    r"NotFound|Conflict|UnprocessableEntity)\s*\("
)


def _extract_csharp_status_codes(diff_files: dict[str, str]) -> set[int]:
    """HTTP status codes (100-599) emitted in added lines of a C# diff.
    Best-effort across numeric + symbolic + named-helper .NET idioms;
    powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_csharp_file(file_path):
            continue
        for _ln_no, ln_text in added_lines_for(file_path, diff_text or ""):
            for pat in _CS_STATUS_NUMERIC:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
            for m in _CS_STATUSCODES_ENUM_RE.finditer(ln_text):
                try:
                    code = int(m.group(1))
                except (TypeError, ValueError):
                    continue
                if 100 <= code <= 599:
                    found.add(code)
            for m in _CS_HTTPSTATUSCODE_RE.finditer(ln_text):
                code = _CS_HTTPSTATUSCODE_NAMES.get(m.group(1))
                if code:
                    found.add(code)
            for m in _CS_RESULT_HELPER_RE.finditer(ln_text):
                code = _CS_RESULT_HELPERS.get(m.group(1))
                if code:
                    found.add(code)
    return found


# ─────────────────────────────────────────────────────────────────────
# Verdicts
# ─────────────────────────────────────────────────────────────────────

def verify_producer(
    contract: Contract,
    diff_files: dict[str, str],
) -> list[Verdict]:
    """Verify a producer-side C# diff implements the contract."""
    verdicts: list[Verdict] = []
    facts = extract_producer_facts(diff_files)
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    matched = [
        f for f in facts
        if f.method.upper() == expected_method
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
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_registered",
            passed=False,
            detail=(
                f"Contract requires {expected_method} {expected_path}; "
                f"C# diff has no matching controller/minimal-API "
                f"registration. Scanned {len(facts)} route(s): "
                + (
                    ", ".join(
                        f"{f.method} {f.url}" for f in facts[:5]
                    ) if facts else "(none)"
                )
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_csharp_status_codes(diff_files)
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
    contract: Contract,
    diff_files: dict[str, str],
) -> list[Verdict]:
    """Verify a consumer-side C# diff calls the contracted endpoint."""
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
                f"{expected_method} {expected_path}; C# diff has no "
                f"matching HttpClient call. Scanned {len(facts)} call(s): "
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
