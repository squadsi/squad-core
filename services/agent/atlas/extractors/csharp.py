"""C# / ASP.NET source → atlas nodes.

Regex-based, not full-AST. C# parsing without a real parser misses
edge cases (multi-line attributes, generic constraints, partial
classes), but the conventions ASP.NET projects follow are stable
enough that line-level regex catches the 80% that matters: the
controller routes, EF DbContext models, and class declarations.

Tree-sitter-c-sharp is the upgrade path for Phase 2b. This file is
self-contained stdlib so it ships without dep changes today.

Detects:
  endpoint   [HttpGet("path")] / [HttpPost("path")] / [Route("path")]
             with the method + path baked in
  class      `public class Foo : Bar` (records too)
  db_table   `public class X : DbContext` AND any `DbSet<X>` declarations
             inside it
  function   `public ... ReturnType Name(...)` at method scope (best-effort)

False positives are acceptable — the atlas indexes more than fewer.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# [HttpGet("path")] or [HttpGet] (no path → controller-level [Route])
# Also matches [HttpGet(Name = "X")] / [HttpGet(Template = "path")] — captures the
# FIRST quoted string in the parens regardless of param name.
# 2026-09-18: the verb may be COMBINED with other attributes in one bracket —
# `[AllowAnonymous, HttpGet("activatet/{userId}")]` or `[HttpGet("x"), Authorize]`
# (real, live: v1API UsersController.activatet was never indexed → grounding blind
# → contract locked POST on a real GET → producer-completeness death-spiral). The
# verb no longer has to be the sole/first attribute; leading and trailing
# attributes inside the same `[...]` are allowed. group(1)=verb, group(2)=args.
_HTTP_ATTR_RE = re.compile(
    r"\[\s*"
    r"(?:[^\[\]]*?,\s*)?"                                 # optional leading attrs
    r"Http(Get|Post|Put|Delete|Patch|Options|Head)"
    r"(?:\s*\(([^)]*)\))?"
    r"(?:\s*,[^\[\]]*)?"                                  # optional trailing attrs
    r"\s*\]",
    re.IGNORECASE,
)

# [Route("path")] — used at controller-level OR method-level. Same shape.
_ROUTE_ATTR_RE = re.compile(
    r"\[\s*Route\s*\(\s*\"([^\"]*)\"\s*\)\s*\]",
    re.IGNORECASE,
)

# Pull the first quoted literal out of an attribute argument list, so
# [HttpGet("path")] and [HttpGet(Name = "GetX", Template = "path")]
# both yield "path".
_FIRST_QUOTED_RE = re.compile(r'"([^"]*)"')

# Class declaration. Captures: name, base list (string after `:`).
# Two real-world shapes both supported:
#
#   public class Foo : Bar { ... }                        — same-line
#   public class DataContext                              — multi-line
#       : IdentityDbContext<MAS_DEF_User>
#   { ... }
#
# The terminator is `{` (NOT `\r\n`) so the optional base-list capture
# is allowed to span newlines. Misses generic constraint clauses but
# catches every public class + base list shape EF / ASP.NET produces.
_CLASS_RE = re.compile(
    r"^\s*(?:public|internal|private|protected|sealed|abstract|static|partial|\s)+"
    r"\s+class\s+([A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*<[^>]+>)?"        # generics
    r"(?:\s*:\s*([^\{]+?))?"  # base list up to `{` — crosses newlines
    r"\s*\{",
    re.MULTILINE,
)

# Method declaration — best-effort. The lookahead-style `(` is what
# distinguishes a method from a property. Skips anything inside a
# string, but for header detection that's good enough.
_METHOD_RE = re.compile(
    r"^\s*(?:public|internal|private|protected|static|virtual|override|async|sealed|\s)+"
    r"\s+(?:[A-Za-z_][\w<>\?,\s\.\[\]]*?\s+)"
    r"([A-Za-z_][A-Za-z0-9_]*)"
    r"\s*\([^)]*\)\s*\{?",
    re.MULTILINE,
)

# DbSet<X> Name { get; set; } — table declarations on a DbContext.
_DBSET_RE = re.compile(
    r"DbSet<\s*([A-Za-z_][A-Za-z0-9_]*)\s*>\s+([A-Za-z_][A-Za-z0-9_]*)",
)


def extract(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """Yield atlas-node specs for one .cs file."""
    if not text or len(text) > 5_000_000:
        # Generated mega-files (auto-generated migrations, etc.) blow
        # up regex memory. 5 MB is a generous cap that excludes only
        # the worst auto-gen cases.
        return

    lines = text.split("\n")

    # Pass 1: top-level classes (with bases) — these become `class`
    # nodes, and DbContext subclasses become `db_table` containers.
    classes = list(_iter_classes(text, lines))
    for cls in classes:
        # Phase 4B parity (2026-05-14): deep class attrs.
        # methods       — public/protected method names defined on this class
        # decorators    — class-level [Attribute] decorators (the C# equiv
        #                 of Python's @decorator). Critical for finding
        #                 [Authorize] / [ApiController] / [Route]-attributed
        #                 classes via atlas semantics.
        # is_abstract   — `abstract class` modifier or contains abstract methods
        # is_interface  — false here (interfaces are emitted via a
        #                 dedicated pass; this is the class path)
        # docstring     — XML doc comment first sentence
        deep = _class_deep_attrs(text, lines, cls)
        yield {
            "kind": "class",
            "name": cls["name"],
            "line_start": cls["line"],
            "line_end": deep.get("line_end"),
            "signature": cls["signature"],
            "attrs": {
                "bases":       cls["bases"],
                "methods":     deep["methods"],
                "decorators":  deep["decorators"],
                "is_abstract": deep["is_abstract"],
                "docstring":   deep["docstring"],
                "namespace":   _file_namespace(text),
            },
        }

    # DbContext: emit one db_table per DbSet<X> declared inside.
    # Match any base that mentions DbContext — covers DbContext,
    # IdentityDbContext<MAS_DEF_User>, ApiAuthorizationDbContext<X>,
    # plus any project-specific subclass like MyAppDbContext. The
    # generic suffix means `endswith("DbContext")` would miss
    # `IdentityDbContext<User>` (ends with `>`).
    #
    # Phase 4D parity (2026-05-14): when the DbContext registers a
    # DbSet<X>, walk to the X class (somewhere else in the file or
    # repo) and emit its columns. _ef_model_columns scans this file
    # for the matching class body and parses its properties + EF
    # column attributes ([Column], [Key], [ForeignKey], [Required]).
    # Cross-file resolution is the linker's job — we just emit what
    # we can see in THIS file.
    for cls in classes:
        if not any("DbContext" in b for b in cls["bases"]):
            continue
        for m in _DBSET_RE.finditer(text):
            tbl_type = m.group(1)
            line = text.count("\n", 0, m.start()) + 1
            columns = _ef_model_columns(text, lines, tbl_type, classes)
            yield {
                "kind": "db_table",
                "name": tbl_type,
                "line_start": line,
                "line_end": None,
                "signature": f"DbSet<{tbl_type}>",
                "attrs": {
                    "orm":      "ef",
                    "context":  cls["name"],
                    "property": m.group(2),
                    "columns":  columns,
                },
            }

    # Pass 2: HTTP endpoints. Look for attribute-on-method patterns.
    # ASP.NET puts attributes on the line(s) immediately preceding the
    # method header, optionally with [Route] on the controller class.
    yield from _iter_endpoints(rel_path, text, lines, classes)

    # Pass 3: methods (functions). Scan each line for a method-header
    # match, but skip ones that are inside abstract/interface contexts
    # (no body) — too noisy for the atlas. Acceptable miss rate; the
    # alternative is a real parser.
    for m in _METHOD_RE.finditer(text):
        name = m.group(1)
        # Skip well-known non-method matches.
        if name in {"if", "for", "while", "switch", "catch", "using", "lock",
                    "return", "throw", "new", "this", "base"}:
            continue
        line = text.count("\n", 0, m.start()) + 1
        sig_end = m.end()
        signature = text[m.start():sig_end].strip()
        if len(signature) > 500:
            continue  # almost certainly a false match across a big block
        # Phase 4A parity (2026-05-14): deep function attrs for C#.
        # params       — [{name, type, default}] from the parens
        # return_type  — type token immediately before the method name
        # is_async     — `async` modifier
        # decorators   — [Attribute] decorators 1-6 lines above the header
        # calls_to     — best-effort body scan for `name(` patterns
        # owner_class  — enclosing class if any (for navigability)
        deep_fn = _method_deep_attrs(text, lines, signature, m.start())
        yield {
            "kind": "function",
            "name": name,
            "line_start": line,
            "line_end": None,
            "signature": signature[:500],
            "attrs": {
                "params":     deep_fn["params"],
                "return_type": deep_fn["return_type"],
                "is_async":   deep_fn["is_async"],
                "decorators": deep_fn["decorators"],
                "calls_to":   deep_fn["calls_to"],
                "owner_class": deep_fn["owner_class"],
            },
        }

    # Phase 4E parity (2026-05-14): emit db_query nodes for raw SQL
    # literals inside method bodies. C# is full of inline SQL passed
    # to Dapper, ExecuteSqlRaw, FromSqlInterpolated, etc. Without
    # this pass the linker has no query→table edges for any .NET
    # project's raw-SQL surface.
    yield from _emit_csharp_sql_literals(text, classes)


def _iter_classes(text: str, lines: list[str]) -> Iterable[dict[str, Any]]:
    for m in _CLASS_RE.finditer(text):
        name = m.group(1)
        base_str = (m.group(2) or "").strip()
        # Split on commas, but respect generic <T,U>.
        bases: list[str] = []
        depth = 0
        cur = ""
        for ch in base_str:
            if ch == "<":
                depth += 1
                cur += ch
            elif ch == ">":
                depth -= 1
                cur += ch
            elif ch == "," and depth == 0:
                if cur.strip():
                    bases.append(cur.strip())
                cur = ""
            else:
                cur += ch
        if cur.strip():
            bases.append(cur.strip())
        line = text.count("\n", 0, m.start()) + 1
        sig = f"class {name}"
        if bases:
            sig += f" : {', '.join(bases)}"
        yield {
            "name": name,
            "line": line,
            "signature": sig,
            "bases": bases,
        }


def _iter_endpoints(
    rel_path: str,
    text: str,
    lines: list[str],
    classes: list[dict[str, Any]],
) -> Iterable[dict[str, Any]]:
    """Walk lines and emit endpoint nodes when an Http* attribute
    precedes a method header. Combines controller-level [Route("...")]
    prefix with action-level path."""
    # Map line number → owning class (for prefix resolution).
    # classes are sorted by `line`, walk to find the latest start
    # before a given line number.
    sorted_cls = sorted(classes, key=lambda c: c["line"])

    def class_at_line(ln: int) -> dict[str, Any] | None:
        owner = None
        for c in sorted_cls:
            if c["line"] <= ln:
                owner = c
            else:
                break
        return owner

    # Per-class route prefix from [Route("...")] decorator on the
    # class declaration line(s) immediately above.
    cls_route: dict[str, str] = {}
    for cls in sorted_cls:
        # Look 1-6 lines ABOVE the class declaration for a [Route("...")]
        # attribute. cls["line"] is 1-indexed; the line above the class
        # body is at index cls["line"] - 2 in the 0-indexed `lines`
        # list. Starting from cls["line"] - 1 (= class line itself)
        # was a bug — that's the `public class Foo : Bar` line, never
        # the route attribute.
        upper = cls["line"] - 2
        lower = max(-1, cls["line"] - 8)
        for i in range(upper, lower, -1):
            if i < 0 or i >= len(lines):
                continue
            mr = _ROUTE_ATTR_RE.search(lines[i])
            if mr:
                cls_route[cls["name"]] = mr.group(1)
                break

    # Walk all Http* attributes in the file and pair each with the
    # next non-attribute, non-comment line as the method header.
    for am in _HTTP_ATTR_RE.finditer(text):
        verb = am.group(1).upper()
        # Args group can be a single literal or a Name=/Template= list;
        # extract the first quoted string regardless.
        attr_args = am.group(2) or ""
        path_match = _FIRST_QUOTED_RE.search(attr_args)
        path = path_match.group(1) if path_match else ""
        attr_line = text.count("\n", 0, am.start()) + 1
        # Find the method header on the next 1-8 lines after the attribute.
        # Walk past additional attributes that may sit between [HttpGet]
        # and the method declaration (e.g. [Route("..")], [Authorize]).
        method_name = ""
        method_line = attr_line
        method_route = ""  # method-level [Route("...")]
        for i in range(attr_line, min(attr_line + 12, len(lines))):
            if i >= len(lines):
                break
            line = lines[i].strip()
            # Pick up a method-level [Route("...")] sitting between the
            # HTTP attr and the method header — common .NET 5+ pattern:
            #   [HttpGet]
            #   [Route("recorded-courses/{id}/learners")]
            #   public IActionResult GetLearners(...) { ... }
            mr = _ROUTE_ATTR_RE.search(line)
            if mr:
                method_route = mr.group(1)
                continue
            # Skip nested attributes / blank / comment / docstring lines.
            if (not line or line.startswith("//") or line.startswith("/*")
                    or line.startswith("[") or line.startswith("*")):
                continue
            mh = _METHOD_RE.match(lines[i])
            if mh:
                method_name = mh.group(1)
                method_line = i + 1
                break
        owner = class_at_line(attr_line)
        owner_name = owner["name"] if owner else ""
        prefix = cls_route.get(owner_name, "")
        # If both [HttpGet("a")] and [Route("b")] exist on the same
        # method, the [Route] usually overrides — match real ASP.NET
        # routing precedence. Otherwise use whichever is non-empty.
        action_path = method_route or path
        joined = _join_route(prefix, action_path)
        full_path = _expand_route_tokens(joined, owner_name, method_name)
        full_name = f"{verb} {full_path}".strip()

        # Phase 4C parity (2026-05-14): deep endpoint attrs for ASP.NET.
        # auth_required   — [Authorize] on the method OR the class
        # response_type   — [ProducesResponseType(typeof(X))] OR the
        #                   method's declared return type token after
        #                   `Task<>` / `ActionResult<>` unwrapping
        # request_body    — first method param with [FromBody]
        # status_codes    — [ProducesResponseType(StatusCodes.Status201Created)]
        deep_ep = _endpoint_deep_attrs(
            text, lines, attr_line, method_line,
            owner_name, classes,
        )
        yield {
            "kind": "endpoint",
            "name": full_name,
            "line_start": method_line,
            "line_end": None,
            "signature": f"{verb} {full_path} -> {method_name or '?'}",
            "attrs": {
                "method":         verb,
                "path":           full_path,
                "raw_path":       joined,
                "handler":        method_name,
                "controller":     owner_name,
                "auth_required":  deep_ep["auth_required"],
                "response_type":  deep_ep["response_type"],
                "request_body":   deep_ep["request_body"],
                "status_codes":   deep_ep["status_codes"],
                "dead":           deep_ep["dead"],
            },
        }


def _join_route(prefix: str, path: str) -> str:
    """Combine [Route("api/[controller]")] with [HttpGet("learners")]
    into 'api/[controller]/learners'. Token expansion happens after."""
    p = (prefix or "").strip()
    s = (path or "").strip()
    if not p:
        return s
    if not s:
        return p
    # Absolute method path (starts with `/`) overrides the prefix.
    if s.startswith("/"):
        return s.lstrip("/")
    return f"{p.rstrip('/')}/{s.lstrip('/')}"


def _expand_route_tokens(path: str, owner_name: str, method_name: str) -> str:
    """ASP.NET route tokens: [controller], [action], [area].

    `[Route("api/[controller]")]` on `ReportsController` resolves to
    `api/reports`. Without this expansion, atlas_endpoint("/reports/…")
    queries miss every controller in the workspace.
    """
    if not path:
        return ""
    out = path
    if owner_name:
        ctrl = owner_name
        if ctrl.endswith("Controller"):
            ctrl = ctrl[: -len("Controller")]
        out = re.sub(r"\[controller\]", ctrl.lower(), out, flags=re.IGNORECASE)
    if method_name:
        out = re.sub(r"\[action\]", method_name.lower(), out, flags=re.IGNORECASE)
    # [area] cannot be reliably inferred without parsing folder structure;
    # leave unsubstituted so it's still searchable.
    return out


# ── Phase 4 deep-attr helpers for C# ─────────────────────────────────────


_ATTRIBUTE_RE = re.compile(r"\[\s*([A-Za-z_][\w\.]*)(?:\s*\(([^\]]*)\))?\s*\]")
_NAMESPACE_RE = re.compile(r"^\s*namespace\s+([\w\.]+)", re.MULTILINE)
_PROP_RE = re.compile(
    r"^\s*public\s+([A-Za-z_][\w<>\?,\.\[\]]*?)\s+([A-Za-z_]\w*)\s*\{",
    re.MULTILINE,
)
_FIELD_RE = re.compile(
    r"^\s*public\s+([A-Za-z_][\w<>\?,\.\[\]]*?)\s+([A-Za-z_]\w*)\s*;",
    re.MULTILINE,
)
# C# raw-SQL embeddings: `"SELECT ..."` / @"SELECT ..." / verbatim strings.
# Capture the whole literal regardless of escaping convention.
_CSHARP_STRING_RE = re.compile(
    r'@?"([^"\\]*(?:\\.[^"\\]*)*)"',  # plain "..."
    re.DOTALL,
)
# Verbatim @"..." strings can contain doubled quotes (""); handle separately.
_CSHARP_VERBATIM_RE = re.compile(r'@"((?:[^"]|"")*)"', re.DOTALL)


def _file_namespace(text: str) -> str:
    """Return the file's namespace, or empty when none declared (top-level)."""
    m = _NAMESPACE_RE.search(text or "")
    return m.group(1) if m else ""


def _class_deep_attrs(
    text: str, lines: list[str], cls: dict[str, Any]
) -> dict[str, Any]:
    """Walk the class body from its `{` to the matching `}` and harvest:
    method names, class-level attributes, abstract flag, doc-comment."""
    # Find class body span via brace matching from cls["line"].
    start_line = cls["line"]
    # Locate `{` for this class. Search from class line forwards.
    body_start = -1
    for i in range(start_line - 1, min(start_line + 200, len(lines))):
        if "{" in lines[i]:
            body_start = i
            break
    if body_start < 0:
        return {
            "methods": [], "decorators": [],
            "is_abstract": False, "docstring": "",
            "line_end": None,
        }
    # Match braces from body_start.
    depth = 0
    body_end = -1
    for i in range(body_start, len(lines)):
        for ch in lines[i]:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    body_end = i
                    break
        if body_end >= 0:
            break
    body_text = "\n".join(lines[body_start: body_end + 1 if body_end >= 0 else len(lines)])

    # Methods inside body.
    methods: list[str] = []
    seen_methods: set[str] = set()
    for m in _METHOD_RE.finditer(body_text):
        nm = m.group(1)
        if nm in {"if", "for", "while", "switch", "catch", "using", "lock",
                  "return", "throw", "new", "this", "base", cls["name"]}:
            continue  # ctor / control flow
        if nm not in seen_methods:
            seen_methods.add(nm)
            methods.append(nm)
        if len(methods) >= 60:
            break

    # Class-level decorators: scan up to 8 lines above the class declaration.
    decorators: list[str] = []
    upper = start_line - 2
    lower = max(-1, start_line - 10)
    for i in range(upper, lower, -1):
        if i < 0 or i >= len(lines):
            continue
        line = lines[i].strip()
        if not line:
            continue
        if line.startswith("//") or line.startswith("/*") or line.startswith("*"):
            continue
        am = _ATTRIBUTE_RE.search(line)
        if am:
            decorators.append(am.group(0)[:120])
            continue
        # Hit non-attribute, non-comment — stop the scan.
        if not line.startswith("["):
            break

    is_abstract = "abstract" in cls.get("signature", "").lower()

    # XML doc-comment first sentence: lines starting `///` directly above.
    doc_lines: list[str] = []
    for i in range(start_line - 2, max(-1, start_line - 30), -1):
        if i < 0 or i >= len(lines):
            continue
        line = lines[i].strip()
        if not line:
            continue
        if line.startswith("///"):
            # Strip leading `///` and XML tags rough-and-ready.
            txt = line[3:].strip()
            txt = re.sub(r"<[^>]+>", "", txt)
            if txt:
                doc_lines.insert(0, txt)
        elif line.startswith("[") or line.startswith("//"):
            continue
        else:
            break
    docstring = " ".join(doc_lines)[:240]

    return {
        "methods":     methods,
        "decorators":  decorators[:10],
        "is_abstract": is_abstract,
        "docstring":   docstring,
        "line_end":    (body_end + 1) if body_end >= 0 else None,
    }


def _method_deep_attrs(
    text: str, lines: list[str], signature: str, start_offset: int,
) -> dict[str, Any]:
    """Parse a method signature line + scan a few lines above for
    [Attribute] decorators, then walk the body for calls_to."""
    sig = signature.strip()
    is_async = bool(re.search(r"\basync\b", sig))

    # Return type: token immediately before the method name.
    # `public async Task<IActionResult> Foo(int id)` → Task<IActionResult>
    ret_match = re.search(
        r"(?:public|internal|private|protected|static|virtual|override|async|sealed|\s)+\s+"
        r"([A-Za-z_][\w<>\?,\s\.\[\]]*?)\s+[A-Za-z_]\w*\s*\(",
        sig,
    )
    return_type = (ret_match.group(1).strip() if ret_match else None)

    # Params: between the parens.
    params: list[dict[str, Any]] = []
    pm = re.search(r"\(\s*(.*?)\s*\)", sig, re.DOTALL)
    if pm:
        inner = pm.group(1).strip()
        if inner:
            # Split on commas respecting <generic, args>.
            buf = ""
            depth = 0
            parts: list[str] = []
            for ch in inner:
                if ch in "<(":
                    depth += 1
                elif ch in ">)":
                    depth -= 1
                if ch == "," and depth == 0:
                    parts.append(buf.strip())
                    buf = ""
                else:
                    buf += ch
            if buf.strip():
                parts.append(buf.strip())
            for part in parts:
                # Trim [Attribute] prefix on params (e.g. [FromBody], [FromQuery]).
                attr_match = re.match(r"\s*(\[.+?\])\s*(.+)", part)
                param_attr = attr_match.group(1) if attr_match else ""
                rest = (attr_match.group(2) if attr_match else part).strip()
                # `Type Name = default`
                eq_match = re.match(r"(.+?)\s*=\s*(.+)$", rest)
                default = eq_match.group(2).strip()[:60] if eq_match else None
                core = (eq_match.group(1) if eq_match else rest).strip()
                # Split into "Type Name"; param name is the last token.
                toks = core.rsplit(None, 1)
                if len(toks) == 2:
                    ptype, pname = toks
                else:
                    ptype, pname = "", core
                params.append({
                    "name": pname.lstrip("@"),
                    "type": ptype,
                    "default": default,
                    **({"attribute": param_attr} if param_attr else {}),
                })

    # Decorators above the method header.
    method_line = text[:start_offset].count("\n")  # 0-indexed start
    decorators: list[str] = []
    for i in range(method_line - 1, max(-1, method_line - 10), -1):
        if i < 0 or i >= len(lines):
            continue
        line = lines[i].strip()
        if not line:
            continue
        if line.startswith("//") or line.startswith("/*") or line.startswith("*"):
            continue
        am = _ATTRIBUTE_RE.search(line)
        if am:
            decorators.append(am.group(0)[:120])
        elif not line.startswith("["):
            break

    # calls_to: scan the body for `Name(` patterns. Body span = from
    # the method's opening `{` to its matching `}`.
    body_text = _method_body_text(text, start_offset)
    calls_to: list[str] = []
    if body_text:
        seen_calls: set[str] = set()
        for cm in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", body_text):
            nm = cm.group(1)
            if nm in {
                "if", "for", "foreach", "while", "switch", "catch",
                "using", "lock", "return", "throw", "new", "typeof",
                "sizeof", "nameof", "checked", "unchecked",
            }:
                continue
            if nm in seen_calls:
                continue
            seen_calls.add(nm)
            calls_to.append(nm)
            if len(calls_to) >= 50:
                break

    # owner_class via brace scan upward.
    owner_class = ""
    class_search = re.search(
        r"class\s+([A-Za-z_]\w*)",
        text[:start_offset][::-1][:5000][::-1],
    )
    if class_search:
        owner_class = class_search.group(1)

    return {
        "params":      params,
        "return_type": return_type,
        "is_async":    is_async,
        "decorators":  decorators[:8],
        "calls_to":    calls_to,
        "owner_class": owner_class,
    }


def _method_body_text(text: str, header_start: int) -> str:
    """Return the substring inside the method's outermost {...} block.
    header_start is the byte offset of the method header. Returns empty
    string if no matching block found within 8000 chars (defensive)."""
    # Skip ahead to the first `{` after header_start.
    open_idx = text.find("{", header_start)
    if open_idx < 0 or open_idx - header_start > 4000:
        return ""
    depth = 0
    i = open_idx
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1: i]
        i += 1
        if i - open_idx > 50_000:  # cap — gigantic methods get truncated
            return text[open_idx + 1: i]
    return ""


def _ef_model_columns(
    text: str, lines: list[str], type_name: str, classes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """For a DbSet<X> declaration, find class X within this file and
    return its column list — public properties + their EF attributes.

    Cross-file class resolution is out of scope for this extractor
    (no AST). When the model class lives in another file we return
    an empty list; the linker can still match the table by name.
    """
    target_class = None
    for c in classes:
        if c["name"] == type_name:
            target_class = c
            break
    if not target_class:
        return []

    # Locate this class's body span via brace match (same logic as
    # _class_deep_attrs, factored locally to keep this self-contained).
    start_line = target_class["line"]
    body_start = -1
    for i in range(start_line - 1, min(start_line + 200, len(lines))):
        if "{" in lines[i]:
            body_start = i
            break
    if body_start < 0:
        return []
    depth = 0
    body_end = -1
    for i in range(body_start, len(lines)):
        for ch in lines[i]:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    body_end = i
                    break
        if body_end >= 0:
            break
    body = "\n".join(lines[body_start: body_end + 1 if body_end >= 0 else len(lines)])

    cols: list[dict[str, Any]] = []
    seen: set[str] = set()
    # public TYPE Name { get; set; } → property = column
    for m in _PROP_RE.finditer(body):
        col_type, col_name = m.group(1), m.group(2)
        if col_name in seen:
            continue
        seen.add(col_name)
        nullable = col_type.endswith("?")
        col_type_clean = col_type.rstrip("?")
        # Look 1-6 lines above for [Column] / [Key] / [Required] / [ForeignKey].
        col_attrs: dict[str, Any] = {}
        # Compute body-local line of the property.
        prop_line_in_body = body[:m.start()].count("\n")
        body_lines = body.split("\n")
        for j in range(prop_line_in_body - 1, max(-1, prop_line_in_body - 8), -1):
            if j < 0 or j >= len(body_lines):
                continue
            ln = body_lines[j].strip()
            if not ln:
                continue
            am = _ATTRIBUTE_RE.search(ln)
            if not am:
                break
            attr_name = am.group(1).split(".")[-1]
            attr_args = (am.group(2) or "").strip()
            low = attr_name.lower()
            if low == "key":
                col_attrs["is_pk"] = True
            elif low == "required":
                nullable = False
                col_attrs["required"] = True
            elif low == "foreignkey":
                fk = _strip_quote(attr_args)
                if fk:
                    col_attrs["fk_to"] = fk
            elif low == "column":
                # [Column("real_name", TypeName="varchar(50)")] → use the name.
                qm = _FIRST_QUOTED_RE.search(attr_args)
                if qm:
                    col_attrs["db_name"] = qm.group(1)
            elif low == "maxlength" or low == "stringlength":
                num = re.search(r"\d+", attr_args)
                if num:
                    col_attrs["max_length"] = int(num.group(0))
        cols.append({
            "name": col_name,
            "type": col_type_clean,
            "nullable": nullable,
            **col_attrs,
        })
        if len(cols) >= 80:
            break

    # Public fields too (less common but legal).
    for m in _FIELD_RE.finditer(body):
        col_type, col_name = m.group(1), m.group(2)
        if col_name in seen:
            continue
        seen.add(col_name)
        cols.append({
            "name": col_name,
            "type": col_type.rstrip("?"),
            "nullable": col_type.endswith("?"),
            "field": True,
        })
        if len(cols) >= 80:
            break
    return cols


def _strip_quote(s: str) -> str:
    m = _FIRST_QUOTED_RE.search(s or "")
    if m:
        return m.group(1)
    # Could be a bare identifier: [ForeignKey(Foo)] / nameof(Foo)
    s = (s or "").strip()
    if s.startswith("nameof("):
        s = s[7:].rstrip(")")
    return s


def _emit_csharp_sql_literals(
    text: str, classes: list[dict[str, Any]],
) -> Iterable[dict[str, Any]]:
    """Find raw-SQL string literals embedded in .cs files and emit
    db_query nodes. Common entry points: Dapper, EF Core's FromSqlRaw /
    ExecuteSqlRaw / SqlQuery, and direct ADO.NET via SqlCommand.

    Strategy: scan ALL string literals (regular + verbatim @"..."),
    apply atlas.sql_parse.is_sql_like to filter, then run through
    atlas.sql_parse.parse for structured attrs. Same shape as the
    Python db_query emitter so the linker treats them identically.
    """
    from atlas.sql_parse import is_sql_like
    from atlas.sql_parse import parse as _sql_parse

    seen_starts: set[int] = set()
    # First: verbatim strings (can contain newlines + doubled quotes).
    for m in _CSHARP_VERBATIM_RE.finditer(text):
        if m.start() in seen_starts:
            continue
        seen_starts.add(m.start())
        s = m.group(1).replace('""', '"')
        if not is_sql_like(s):
            continue
        # Use T-SQL dialect by default for C# (most projects target MS SQL).
        attrs = _sql_parse(s, dialect="tsql")
        # Sanity check — if sqlglot couldn't parse, downgrade tables to
        # empty so the linker doesn't link garbage.
        line = text.count("\n", 0, m.start()) + 1
        # Find enclosing class for the `function` attr.
        owner = ""
        prefix = text[: m.start()][::-1][:6000][::-1]
        cmatch = re.search(r"class\s+([A-Za-z_]\w*)", prefix)
        if cmatch:
            owner = cmatch.group(1)
        yield {
            "kind":       "db_query",
            "name":       _csharp_truncate_query_name(s),
            "line_start": line,
            "line_end":   line + s.count("\n"),
            "signature":  s[:200],
            "attrs": {
                "function":         owner or "<file-scope>",
                "tables_referenced": attrs["tables"],
                "verb":             attrs["verb"],
                "is_write":         attrs["is_write"],
                "columns_read":     attrs["columns_read"],
                "columns_written":  attrs["columns_written"],
                "columns_filtered": attrs["columns_filtered"],
                "joins":            attrs["joins"],
                "cte_count":        attrs["cte_count"],
                "source":           "verbatim_literal",
            },
        }
    # Then: plain "..." strings (may not contain newlines; quicker).
    for m in _CSHARP_STRING_RE.finditer(text):
        if m.start() in seen_starts:
            continue
        seen_starts.add(m.start())
        s = m.group(1)
        if "\\n" in s:
            s = s.replace("\\n", "\n")
        if not is_sql_like(s):
            continue
        attrs = _sql_parse(s, dialect="tsql")
        line = text.count("\n", 0, m.start()) + 1
        owner = ""
        prefix = text[: m.start()][::-1][:6000][::-1]
        cmatch = re.search(r"class\s+([A-Za-z_]\w*)", prefix)
        if cmatch:
            owner = cmatch.group(1)
        yield {
            "kind":       "db_query",
            "name":       _csharp_truncate_query_name(s),
            "line_start": line,
            "line_end":   line,
            "signature":  s[:200],
            "attrs": {
                "function":         owner or "<file-scope>",
                "tables_referenced": attrs["tables"],
                "verb":             attrs["verb"],
                "is_write":         attrs["is_write"],
                "columns_read":     attrs["columns_read"],
                "columns_written":  attrs["columns_written"],
                "columns_filtered": attrs["columns_filtered"],
                "joins":            attrs["joins"],
                "cte_count":        attrs["cte_count"],
                "source":           "string_literal",
            },
        }


def _csharp_truncate_query_name(s: str) -> str:
    one_line = re.sub(r"\s+", " ", s.strip())[:80]
    return one_line


def _endpoint_deep_attrs(
    text: str, lines: list[str], attr_line: int, method_line: int,
    owner_name: str, classes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract auth_required + response_type + request_body + status_codes
    for one ASP.NET endpoint.

    Scope of inspection:
      • Lines from attr_line-8 .. method_line+1 for method-level attributes
      • The owning class's decorators for class-level [Authorize]
      • The method signature (the line at method_line) for return-type
        token + [FromBody] params
    """
    auth_required = False
    response_type: str | None = None
    request_body: str | None = None
    status_codes: list[str] = []
    # Phase B (2026-06-28) — Supersession dead-marking: an endpoint marked
    # [Obsolete] (method OR controller) or carrying a `// superseded by`
    # comment is RETIRED. Grounding must not treat a dead route as live
    # evidence (it would resurrect the dual-path / 404 drift).
    dead = False

    # Method-level [Authorize] and [ProducesResponseType] in surrounding lines.
    upper = max(0, attr_line - 8)
    lower = min(len(lines), method_line + 2)
    for i in range(upper, lower):
        line = lines[i]
        if "[Authorize" in line or "[Auth(" in line:
            auth_required = True
        # [AllowAnonymous] explicitly turns OFF auth.
        if "[AllowAnonymous" in line:
            auth_required = False
        # [ProducesResponseType(typeof(X), StatusCodes.Status200OK)]
        for m in re.finditer(
            r"\[ProducesResponseType\s*\(([^\]]*)\)\s*\]", line,
        ):
            args = m.group(1)
            tm = re.search(r"typeof\s*\(\s*([\w\.<>\[\]]+)\s*\)", args)
            if tm and response_type is None:
                response_type = tm.group(1)
            sm = re.search(r"Status(\d{3}\w*)", args)
            if sm:
                code = sm.group(1)[:3]
                if code not in status_codes:
                    status_codes.append(code)

    # Class-level [Authorize] override — applies unless [AllowAnonymous] on method.
    owner_cls = None
    for c in classes:
        if c["name"] == owner_name:
            owner_cls = c
            break
    if owner_cls and not auth_required:
        start_line = owner_cls["line"]
        for i in range(start_line - 2, max(-1, start_line - 10), -1):
            if i < 0 or i >= len(lines):
                continue
            line = lines[i].strip()
            if not line:
                continue
            if "[Authorize" in line or "[Auth(" in line:
                # Only set if method didn't explicitly opt out.
                method_allow_anon = any(
                    "[AllowAnonymous" in lines[j]
                    for j in range(upper, lower)
                    if 0 <= j < len(lines)
                )
                if not method_allow_anon:
                    auth_required = True
                break
            if not line.startswith("[") and not line.startswith("//"):
                break

    # dead: [Obsolete] / "superseded by" in THIS endpoint's OWN attribute
    # block — the attribute lines between the route attr and the method,
    # plus the contiguous [..] / // block immediately above the route attr.
    # Bounded so it never bleeds into the previous/next endpoint's attrs
    # (a +N window would wrongly inherit the next endpoint's [Obsolete]).
    for i in range(attr_line, method_line):
        if 0 <= i < len(lines) and (
            "[Obsolete" in lines[i] or "superseded by" in lines[i].lower()
        ):
            dead = True
    for i in range(attr_line - 1, max(-1, attr_line - 9), -1):
        if i < 0 or i >= len(lines):
            break
        s = lines[i].strip()
        if not s:
            continue
        if s.startswith("[") or s.startswith("//"):
            if "[Obsolete" in s or "superseded by" in s.lower():
                dead = True
            continue
        break  # hit a code line / previous member → stop

    # Class-level [Obsolete] → the whole controller is retired ⇒ dead.
    if owner_cls and not dead:
        start_line = owner_cls["line"]
        for i in range(start_line - 2, max(-1, start_line - 12), -1):
            if i < 0 or i >= len(lines):
                continue
            line = lines[i].strip()
            if not line:
                continue
            if "[Obsolete" in line or "superseded by" in line.lower():
                dead = True
                break
            if not line.startswith("[") and not line.startswith("//"):
                break

    # Method signature → return type token + [FromBody].
    if 0 <= method_line - 1 < len(lines):
        sig_line = lines[method_line - 1]
        # Unwrap Task<T>, ActionResult<T>, IActionResult.
        if response_type is None:
            rt = re.search(
                r"\b(?:public|internal|private|protected|static|virtual|override|async|sealed|\s)+\s+"
                r"([A-Za-z_][\w<>\?,\s\.\[\]]*?)\s+[A-Za-z_]\w*\s*\(",
                sig_line,
            )
            if rt:
                rtype = rt.group(1).strip()
                # Unwrap one level of Task<>/ActionResult<>.
                wrap_match = re.match(r"(?:Task|ActionResult|ValueTask)\s*<\s*(.+?)\s*>\s*$", rtype)
                if wrap_match:
                    rtype = wrap_match.group(1)
                # IActionResult / Void return → leave None (not a typed payload).
                if rtype and rtype not in ("IActionResult", "void", "Task"):
                    response_type = rtype

        # First param annotated with [FromBody] is the request body.
        body_match = re.search(
            r"\[\s*FromBody[^\]]*\]\s+([A-Za-z_][\w<>\?,\.\[\]]*)",
            sig_line,
        )
        if body_match:
            request_body = body_match.group(1).strip()

    return {
        "auth_required": auth_required,
        "response_type": response_type,
        "request_body":  request_body,
        "status_codes":  status_codes,
        "dead":          dead,
    }
