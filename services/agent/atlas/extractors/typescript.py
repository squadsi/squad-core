"""TypeScript / JavaScript / Angular source → atlas nodes.

Phase 8. Stdlib regex (same approach as csharp.py — tree-sitter is
the upgrade path for Phase 8b). Covers Studyportal / Website / Admin
Panel (all Angular) and any Node/Express/NestJS backend.

Detects:

  class       Angular @Component / @Injectable classes,
              plain class declarations + `extends`/`implements`
  function    `function name()`, `const name = (...) =>`,
              method declarations inside classes (best-effort)
  endpoint    Express:  app.get('/path', handler)
                        router.post('/path', handler)
              NestJS:   @Get('path') / @Post('path') etc.
              Angular routing arrays: { path: '...', component: X }
  route       Angular RouterModule.forRoot([{ path: '...' }])
  db_table    TypeORM @Entity() class declarations

Edge cases skipped on purpose:
  - JSX/TSX <Component> tags (component INSTANCES, not declarations)
  - Dynamic imports / require() calls
  - Decorators with computed string names (`@Get(this.path)`)

False positives are acceptable; the consumers (linker + LLM tools)
benefit more from over-coverage than under-coverage.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# Class declaration. Captures: name, optional extends/implements lists.
# Angular shape: `export class FooComponent implements OnInit { ... }`
_CLASS_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+"
    r"([A-Za-z_$][A-Za-z0-9_$]*)"
    r"(?:\s*<[^>]+>)?"                          # generics
    r"(?:\s+extends\s+([A-Za-z_$][\w$.<>,\s]*?))?"
    r"(?:\s+implements\s+([A-Za-z_$][\w$.<>,\s]*?))?"
    r"\s*\{",
    re.MULTILINE,
)

# Function declaration: `function name(...)` or `async function name(...)`
_FUNCTION_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?"
    r"(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*"
    r"(?:<[^>]+>)?"
    r"\s*\(",
    re.MULTILINE,
)

# Arrow-function const: `export const foo = (a, b) =>` / `const foo = async () =>`
_ARROW_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+"
    r"([A-Za-z_$][A-Za-z0-9_$]*)\s*"
    r"(?::\s*[\w<>,\s\[\]]+)?\s*"               # optional type annotation
    r"=\s*(?:async\s+)?\(",
    re.MULTILINE,
)

# Express route handler: `app.get('/path', handler)` or `router.post(...)`.
# We don't try to capture the handler — that's a separate function the
# function regex catches independently.
_EXPRESS_ROUTE_RE = re.compile(
    r"\b(app|router)\s*\.\s*(get|post|put|delete|patch|options|head)"
    r"\s*\(\s*['\"`]([^'\"`]+)['\"`]",
    re.IGNORECASE,
)

# NestJS HTTP attribute on a method: @Get('path') / @Post() before
# a method declaration. Path is optional (controller-level @Controller
# may carry the prefix; we approximate path = "" when missing).
_NEST_HTTP_RE = re.compile(
    r"@(Get|Post|Put|Delete|Patch|Options|Head)"
    r"\s*\(\s*(?:['\"`]([^'\"`]*)['\"`])?\s*[\)\,]",
)

# NestJS @Controller('prefix') decorator on a class.
_NEST_CONTROLLER_RE = re.compile(
    r"@Controller\s*\(\s*['\"`]([^'\"`]*)['\"`]\s*\)",
)

# TypeORM entity class: `@Entity('table_name')` decorator.
_TYPEORM_ENTITY_RE = re.compile(
    r"@Entity\s*\(\s*(?:\{[^}]*name:\s*)?(?:['\"`]([^'\"`]+)['\"`])?",
)

# Angular routing entry: `{ path: 'foo', component: FooComponent }`.
# Captures path + optional component.
_ANGULAR_ROUTE_RE = re.compile(
    r"\{\s*path:\s*['\"`]([^'\"`]*)['\"`]"
    r"[^}]*?(?:component:\s*([A-Za-z_$][A-Za-z0-9_$]*))?",
    re.DOTALL,
)


def extract(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """Yield atlas-node specs for one TS/JS file."""
    if not text or len(text) > 5_000_000:
        return

    lines = text.split("\n")
    is_routing_file = (
        "routing" in rel_path.lower()
        or rel_path.lower().endswith("/app-routing.module.ts")
        or rel_path.lower().endswith("/routes.ts")
    )

    # Pass 1: classes + their bases. Used by NestJS controller-prefix
    # resolution and TypeORM entity emission.
    classes = list(_iter_classes(text))
    for c in classes:
        # Phase 4B parity (2026-05-14): deep class attrs.
        deep_cls = _ts_class_deep_attrs(text, lines, c)
        # `bases` is the unified key across all extractors (used by
        # linker._link_extends). For TS, bases = extends + implements.
        # _iter_classes returns both as list[str] (Phase 4B 2026-05-14);
        # the old string-with-comma shape was retired then. Iterate
        # directly instead of .split(",") to avoid AttributeError on
        # multi-implements classes.
        bases: list[str] = []
        for b in (c.get("extends") or []):
            b = (b or "").strip()
            if b:
                bases.append(b)
        for impl in (c.get("implements") or []):
            impl = (impl or "").strip()
            if impl:
                bases.append(impl)
        yield {
            "kind": "class",
            "name": c["name"],
            "line_start": c["line"],
            "line_end": deep_cls.get("line_end"),
            "signature": c["signature"],
            "attrs": {
                "extends":     c["extends"],
                "implements":  c["implements"],
                "bases":       bases,
                "methods":     deep_cls["methods"],
                "decorators":  deep_cls["decorators"],
                "is_abstract": deep_cls["is_abstract"],
                "is_component": deep_cls["is_component"],
                "is_injectable": deep_cls["is_injectable"],
            },
        }

    # Pass 2: TypeORM @Entity decorators → db_table nodes.
    for m in _TYPEORM_ENTITY_RE.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        # Use the explicit @Entity('name') value if given; else the
        # next class declaration's name (TypeORM defaults the table
        # name to the class name when omitted).
        explicit = m.group(1)
        owner = _next_class_after(classes, line)
        table_name = explicit or (owner["name"] if owner else "")
        if not table_name:
            continue
        # Phase 4D parity (2026-05-14): column extraction from TypeORM model.
        columns = _typeorm_model_columns(text, lines, owner) if owner else []
        yield {
            "kind": "db_table",
            "name": table_name,
            "line_start": line,
            "line_end": None,
            "signature": f"@Entity({explicit!r})" if explicit else "@Entity()",
            "attrs": {
                "orm":     "typeorm",
                "class":   owner["name"] if owner else "",
                "columns": columns,
            },
        }

    # Pass 3: Express-style HTTP routes.
    for m in _EXPRESS_ROUTE_RE.finditer(text):
        verb = m.group(2).upper()
        path = m.group(3)
        line = text.count("\n", 0, m.start()) + 1
        yield {
            "kind": "endpoint",
            "name": f"{verb} {path}".strip(),
            "line_start": line,
            "line_end": None,
            "signature": f"{verb} {path}",
            "attrs": {
                "method": verb,
                "path": path,
                "framework": "express",
            },
        }

    # Pass 4: NestJS HTTP decorators with controller prefix.
    nest_prefix_by_class = _nest_controller_prefixes(text, classes)
    for m in _NEST_HTTP_RE.finditer(text):
        verb = m.group(1).upper()
        path = m.group(2) or ""
        line = text.count("\n", 0, m.start()) + 1
        owner = _class_at_line(classes, line)
        prefix = nest_prefix_by_class.get(owner["name"], "") if owner else ""
        full_path = _join_path(prefix, path)
        # Phase 4C parity (2026-05-14): NestJS auth + body + response.
        deep_ep = _nestjs_endpoint_deep_attrs(text, lines, line, owner)
        yield {
            "kind": "endpoint",
            "name": f"{verb} {full_path}".strip(),
            "line_start": line,
            "line_end": None,
            "signature": f"{verb} {full_path}",
            "attrs": {
                "method":        verb,
                "path":          full_path,
                "framework":     "nestjs",
                "controller":    owner["name"] if owner else "",
                "auth_required": deep_ep["auth_required"],
                "request_body":  deep_ep["request_body"],
                "response_type": deep_ep["response_type"],
                "guards":        deep_ep["guards"],
            },
        }

    # Pass 5: Angular routing entries (only on routing-flavored files
    # to avoid false positives on regular TS objects with `path:` keys).
    if is_routing_file:
        for m in _ANGULAR_ROUTE_RE.finditer(text):
            path = m.group(1)
            component = m.group(2) or ""
            line = text.count("\n", 0, m.start()) + 1
            yield {
                "kind": "route",
                "name": path,
                "line_start": line,
                "line_end": None,
                "signature": f"{{ path: {path!r}, component: {component or '?'} }}",
                "attrs": {
                    "method": "ANY",
                    "path": path,
                    "handler": component,
                    "framework": "angular",
                },
            }

    # Pass 6: top-level functions (function declarations + arrow consts).
    # Phase 4A parity (2026-05-14): deep attrs for each.
    for m in _FUNCTION_RE.finditer(text):
        name = m.group(1)
        line = text.count("\n", 0, m.start()) + 1
        deep_fn = _ts_function_deep_attrs(text, lines, m.start(), name)
        yield {
            "kind": "function",
            "name": name,
            "line_start": line,
            "line_end": None,
            "signature": f"function {name}",
            "attrs": deep_fn,
        }
    for m in _ARROW_FUNC_RE.finditer(text):
        name = m.group(1)
        line = text.count("\n", 0, m.start()) + 1
        deep_fn = _ts_function_deep_attrs(text, lines, m.start(), name)
        deep_fn["style"] = "arrow"
        yield {
            "kind": "function",
            "name": name,
            "line_start": line,
            "line_end": None,
            "signature": f"const {name} = (...)",
            "attrs": deep_fn,
        }

    # Pass 7: class methods. Earlier extractor only caught top-level
    # functions; Angular/NestJS code is method-heavy inside classes.
    yield from _emit_ts_class_methods(text, lines, classes)


# ── helpers ──────────────────────────────────────────────────────────

def _iter_classes(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in _CLASS_RE.finditer(text):
        name = m.group(1)
        extends_str = (m.group(2) or "").strip()
        implements_str = (m.group(3) or "").strip()
        extends = [s.strip() for s in extends_str.split(",") if s.strip()] if extends_str else []
        implements = [s.strip() for s in implements_str.split(",") if s.strip()] if implements_str else []
        line = text.count("\n", 0, m.start()) + 1
        sig_parts = [f"class {name}"]
        if extends:
            sig_parts.append(f"extends {', '.join(extends)}")
        if implements:
            sig_parts.append(f"implements {', '.join(implements)}")
        out.append({
            "name": name,
            "line": line,
            "signature": " ".join(sig_parts),
            "extends": extends,
            "implements": implements,
        })
    return out


def _class_at_line(classes: list[dict[str, Any]], line: int) -> dict[str, Any] | None:
    """Find the class declaration that owns `line` — i.e. the latest
    class start <= line."""
    owner = None
    for c in sorted(classes, key=lambda c: c["line"]):
        if c["line"] <= line:
            owner = c
        else:
            break
    return owner


def _next_class_after(
    classes: list[dict[str, Any]],
    line: int,
) -> dict[str, Any] | None:
    """Find the first class declaration AT or AFTER `line`. Used by
    TypeORM @Entity decorator → class.name resolution."""
    for c in sorted(classes, key=lambda c: c["line"]):
        if c["line"] >= line:
            return c
    return None


def _nest_controller_prefixes(
    text: str, classes: list[dict[str, Any]],
) -> dict[str, str]:
    """Map class name → @Controller('prefix') value when present."""
    out: dict[str, str] = {}
    for m in _NEST_CONTROLLER_RE.finditer(text):
        prefix = m.group(1)
        line = text.count("\n", 0, m.start()) + 1
        owner = _next_class_after(classes, line)
        if owner:
            out[owner["name"]] = prefix
    return out


def _join_path(prefix: str, path: str) -> str:
    p = (prefix or "").strip().strip("/")
    s = (path or "").strip().strip("/")
    if not p:
        return s
    if not s:
        return p
    return f"{p}/{s}"


# ── Phase 4 deep-attr helpers for TypeScript ─────────────────────────────


_TS_DECORATOR_RE = re.compile(r"@([A-Za-z_][\w$]*)(?:\s*\(([^)]*)\))?")
_TS_METHOD_RE = re.compile(
    r"^\s*(?:public|private|protected|readonly|static|async|\s)*"
    r"\s*([A-Za-z_][A-Za-z0-9_$]*)\s*"
    r"(?:<[^>]+>)?"           # generics
    r"\s*\(([^)]*)\)"         # params
    r"(?:\s*:\s*([\w<>\[\]\|,\s$]+?))?"  # return type
    r"\s*\{",
    re.MULTILINE,
)
_TS_BODY_OPEN = "{"
_TS_BODY_CLOSE = "}"


def _ts_class_body(text: str, lines: list[str], cls: dict[str, Any]) -> tuple[str, int]:
    """Return (body_text, end_line) for a TS class. Empty string if not found."""
    start_line = cls["line"]
    body_start_line = -1
    for i in range(start_line - 1, min(start_line + 200, len(lines))):
        if "{" in lines[i]:
            body_start_line = i
            break
    if body_start_line < 0:
        return "", 0
    depth = 0
    body_end_line = -1
    for i in range(body_start_line, len(lines)):
        for ch in lines[i]:
            if ch == _TS_BODY_OPEN:
                depth += 1
            elif ch == _TS_BODY_CLOSE:
                depth -= 1
                if depth == 0:
                    body_end_line = i
                    break
        if body_end_line >= 0:
            break
    end = body_end_line + 1 if body_end_line >= 0 else len(lines)
    return "\n".join(lines[body_start_line:end]), end


def _ts_class_deep_attrs(
    text: str, lines: list[str], cls: dict[str, Any],
) -> dict[str, Any]:
    """Methods + decorators + abstract + Angular/NestJS-specific flags."""
    body, line_end = _ts_class_body(text, lines, cls)
    methods: list[str] = []
    seen: set[str] = set()
    if body:
        for mm in _TS_METHOD_RE.finditer(body):
            nm = mm.group(1)
            if nm in {
                "if", "for", "while", "switch", "catch", "do", "return",
                "throw", "constructor", "function", "class", "interface",
                "type", "import", "export",
            }:
                continue
            if nm.startswith("_") and nm != "_init":
                # Private convention — still include
                pass
            if nm in seen:
                continue
            seen.add(nm)
            methods.append(nm)
            if len(methods) >= 60:
                break

    # Decorators on the class declaration (lines just above).
    decorators: list[str] = []
    upper = cls["line"] - 2
    lower = max(-1, cls["line"] - 12)
    for i in range(upper, lower, -1):
        if i < 0 or i >= len(lines):
            continue
        ln = lines[i].strip()
        if not ln:
            continue
        if ln.startswith("//") or ln.startswith("/*") or ln.startswith("*"):
            continue
        if ln.startswith("@"):
            decorators.append(ln[:120])
        else:
            break

    is_abstract = "abstract class" in cls.get("signature", "")
    is_component = any("@Component" in d for d in decorators)
    is_injectable = any("@Injectable" in d for d in decorators)

    return {
        "methods":      methods,
        "decorators":   decorators,
        "is_abstract":  is_abstract,
        "is_component": is_component,
        "is_injectable": is_injectable,
        "line_end":     line_end,
    }


def _typeorm_model_columns(
    text: str, lines: list[str], cls: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract @Column / @PrimaryGeneratedColumn / @ManyToOne /
    @OneToMany decorations on properties of a TypeORM @Entity class.

    Each column dict: {name, type, nullable, is_pk, fk_to, db_name}.
    """
    body, _ = _ts_class_body(text, lines, cls)
    if not body:
        return []
    cols: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Walk body line by line; when we see a TypeORM decorator, the
    # next non-blank line is the property declaration.
    body_lines = body.split("\n")
    i = 0
    while i < len(body_lines):
        line = body_lines[i].strip()
        col: dict[str, Any] | None = None
        if line.startswith("@"):
            # Possibly stack of decorators — collect them.
            attrs: dict[str, Any] = {}
            while i < len(body_lines) and body_lines[i].strip().startswith("@"):
                dec_line = body_lines[i].strip()
                if "@Column" in dec_line:
                    qm = _FIRST_QUOTED_RE.search(dec_line) if False else None  # noqa
                    # Look for `name: 'real_name'` or `("real_name", ...)`
                    name_m = re.search(r"['\"`]([\w]+)['\"`]", dec_line)
                    if name_m:
                        attrs["db_name"] = name_m.group(1)
                    if "nullable: true" in dec_line:
                        attrs["nullable"] = True
                    if "nullable: false" in dec_line:
                        attrs["nullable"] = False
                    if "unique: true" in dec_line:
                        attrs["unique"] = True
                if "@PrimaryGeneratedColumn" in dec_line or "@PrimaryColumn" in dec_line:
                    attrs["is_pk"] = True
                if "@CreateDateColumn" in dec_line or "@UpdateDateColumn" in dec_line:
                    attrs.setdefault("type", "Date")
                if "@ManyToOne" in dec_line or "@OneToMany" in dec_line:
                    fkm = re.search(r"=>\s*([A-Za-z_$][\w$]*)", dec_line)
                    if fkm:
                        attrs["fk_to"] = fkm.group(1)
                i += 1
            # Now i points at the property line.
            if i < len(body_lines):
                pline = body_lines[i].strip()
                # `prop: Type;` or `prop?: Type | null;`
                pm = re.match(
                    r"([A-Za-z_$][A-Za-z0-9_$]*)\s*(\?)?\s*:\s*([\w<>\[\]\|\s$\.]+?)\s*[;=]",
                    pline,
                )
                if pm:
                    col = {
                        "name": pm.group(1),
                        "type": pm.group(3).strip(),
                        "nullable": bool(pm.group(2)) or attrs.get("nullable", False),
                        **{k: v for k, v in attrs.items() if k != "nullable"},
                    }
        if col and col["name"] not in seen:
            seen.add(col["name"])
            cols.append(col)
            if len(cols) >= 80:
                break
        i += 1
    return cols


_FIRST_QUOTED_RE = re.compile(r"['\"`]([^'\"`]+)['\"`]")


def _nestjs_endpoint_deep_attrs(
    text: str, lines: list[str], method_line: int, owner: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """auth_required + request_body + response_type for a NestJS endpoint."""
    auth_required = False
    guards: list[str] = []
    request_body: str | None = None
    response_type: str | None = None

    # Scan up to 12 lines above the method for decorators.
    upper = method_line - 2
    lower = max(-1, method_line - 14)
    for i in range(upper, lower, -1):
        if i < 0 or i >= len(lines):
            continue
        ln = lines[i].strip()
        if not ln:
            continue
        if ln.startswith("//") or ln.startswith("/*") or ln.startswith("*"):
            continue
        if not ln.startswith("@"):
            break
        if "@UseGuards" in ln:
            auth_required = True
            for gm in re.finditer(r"([A-Za-z_$][\w$]*Guard)", ln):
                g = gm.group(1)
                if g not in guards:
                    guards.append(g)
        if "@Auth(" in ln or "@Authorized" in ln or "@Roles(" in ln:
            auth_required = True

    # Class-level @UseGuards override.
    if owner and not auth_required:
        start_line = owner["line"]
        for i in range(start_line - 2, max(-1, start_line - 12), -1):
            if i < 0 or i >= len(lines):
                continue
            ln = lines[i].strip()
            if not ln:
                continue
            if "@UseGuards" in ln:
                auth_required = True
                for gm in re.finditer(r"([A-Za-z_$][\w$]*Guard)", ln):
                    g = gm.group(1)
                    if g not in guards:
                        guards.append(g)
                break
            if not ln.startswith("@") and not ln.startswith("//"):
                break

    # Find the method line; look for @Body() and the return type.
    # method_line is 1-indexed (text.count('\n', 0, m.start()) + 1).
    line_idx = method_line - 1
    if 0 <= line_idx < len(lines):
        ml = lines[line_idx]
        # Walk forward up to 6 lines (method signatures can span lines).
        sig = ml
        for j in range(1, 6):
            if line_idx + j < len(lines):
                sig += " " + lines[line_idx + j]
            if "{" in sig:
                break
        # @Body() param type
        bm = re.search(r"@Body\s*\([^)]*\)\s+[A-Za-z_$][\w$]*\s*:\s*([\w<>\[\]\|$\.]+)", sig)
        if bm:
            request_body = bm.group(1).strip()
        # Return type: `): Type`
        rm = re.search(r"\)\s*:\s*([\w<>\[\]\|$\.]+)\s*\{", sig)
        if rm:
            rt = rm.group(1).strip()
            # Unwrap Promise<T>, Observable<T>.
            wrap = re.match(r"(?:Promise|Observable)\s*<\s*(.+?)\s*>", rt)
            if wrap:
                rt = wrap.group(1)
            response_type = rt

    return {
        "auth_required": auth_required,
        "request_body":  request_body,
        "response_type": response_type,
        "guards":        guards,
    }


def _ts_function_deep_attrs(
    text: str, lines: list[str], start_offset: int, name: str,
) -> dict[str, Any]:
    """Deep attrs for a top-level function or arrow const."""
    # Read the signature (up to closing paren + optional return type).
    sig_end = text.find("{", start_offset)
    if sig_end < 0 or sig_end - start_offset > 4000:
        sig_end = min(start_offset + 800, len(text))
    sig = text[start_offset:sig_end]

    is_async = "async" in sig.split(name, 1)[0]
    # Params
    params: list[dict[str, Any]] = []
    pm = re.search(r"\(\s*(.*?)\s*\)", sig, re.DOTALL)
    if pm:
        inner = pm.group(1).strip()
        if inner:
            for raw in _split_ts_params(inner):
                # `name: Type = default`
                emat = re.match(r"\s*([\w$]+)\s*(\??)\s*:\s*(.+?)\s*(?:=\s*(.+))?$", raw)
                if emat:
                    params.append({
                        "name":     emat.group(1),
                        "type":     emat.group(3).strip(),
                        "optional": bool(emat.group(2)),
                        "default":  (emat.group(4) or "").strip()[:60] or None,
                    })
                else:
                    # Bare name (JS)
                    nm = re.match(r"\s*([\w$]+)", raw)
                    if nm:
                        params.append({
                            "name": nm.group(1), "type": None, "default": None,
                        })

    # Return type: `): Type`
    return_type: str | None = None
    rm = re.search(r"\)\s*:\s*([\w<>\[\]\|$\.\s]+?)(?:\{|=>)", sig)
    if rm:
        rt = rm.group(1).strip()
        wrap = re.match(r"(?:Promise|Observable)\s*<\s*(.+?)\s*>", rt)
        if wrap:
            rt = wrap.group(1)
        return_type = rt

    # Decorators above the line.
    method_line_idx = text[:start_offset].count("\n")
    decorators: list[str] = []
    for i in range(method_line_idx - 1, max(-1, method_line_idx - 10), -1):
        if i < 0 or i >= len(lines):
            continue
        ln = lines[i].strip()
        if not ln:
            continue
        if ln.startswith("//") or ln.startswith("/*") or ln.startswith("*"):
            continue
        if ln.startswith("@"):
            decorators.append(ln[:120])
        else:
            break

    # calls_to: body scan.
    calls_to: list[str] = []
    body_open = text.find("{", start_offset)
    if 0 <= body_open < len(text):
        depth = 0
        i = body_open
        end = body_open
        while i < len(text):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
            i += 1
            if i - body_open > 40_000:
                end = i
                break
        body = text[body_open + 1: end]
        seen_calls: set[str] = set()
        for cm in re.finditer(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", body):
            nm = cm.group(1)
            if nm in {
                "if", "for", "while", "switch", "catch", "return", "throw",
                "new", "typeof", "instanceof", "function", "constructor",
                "Array", "Object", "Promise", "console",
            }:
                continue
            if nm in seen_calls:
                continue
            seen_calls.add(nm)
            calls_to.append(nm)
            if len(calls_to) >= 50:
                break

    return {
        "is_async":    is_async,
        "params":      params,
        "return_type": return_type,
        "decorators":  decorators[:8],
        "calls_to":    calls_to,
    }


def _split_ts_params(s: str) -> list[str]:
    """Comma-split respecting <>, (), [], <T,U>."""
    parts: list[str] = []
    depth = 0
    buf = ""
    for ch in s:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
    if buf.strip():
        parts.append(buf.strip())
    return parts


def _emit_ts_class_methods(
    text: str, lines: list[str], classes: list[dict[str, Any]],
) -> Iterable[dict[str, Any]]:
    """Phase 4A parity (2026-05-14): emit every method inside every class
    as a `function` atlas node. Previously only top-level functions and
    arrow consts were extracted; Angular / NestJS code is mostly inside
    classes so this is the bulk of real-world TS coverage.
    """
    for c in classes:
        body, _ = _ts_class_body(text, lines, c)
        if not body:
            continue
        for m in _TS_METHOD_RE.finditer(body):
            name = m.group(1)
            if name in {
                "if", "for", "while", "switch", "catch", "constructor",
                "do", "return", "throw", "function",
            }:
                continue
            # Compute line in the original file.
            class_body_offset = text.find(body)
            if class_body_offset < 0:
                continue
            absolute_start = class_body_offset + m.start()
            line_no = text[:absolute_start].count("\n") + 1
            deep_fn = _ts_function_deep_attrs(text, lines, absolute_start, name)
            deep_fn["owner_class"] = c["name"]
            params_str = m.group(2) or ""
            ret = (m.group(3) or "").strip()
            sig = f"{name}({params_str})"
            if ret:
                sig += f": {ret}"
            yield {
                "kind": "function",
                "name": name,
                "line_start": line_no,
                "line_end": None,
                "signature": sig[:500],
                "attrs": deep_fn,
            }


# Need typing.Optional for the helpers above.
from typing import Optional  # noqa: E402
