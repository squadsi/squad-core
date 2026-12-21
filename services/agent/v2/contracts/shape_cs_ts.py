"""C# / TypeScript / JavaScript response & request shape extraction (contract-engine P2).

Producer side:
  * ASP.NET Core actions (the method after a resolved [HttpX] fact): Ok(new { a, b = .. })
    incl. projection shorthand, Ok(new Dto { A = .. }), Ok(list) where the
    list is materialised (.ToList(), new List<>, arrays), Json(...),
    Results.Ok(...), ActionResult<List<T>> return types; the [FromBody] DTO
    (properties, [Required] / required, basic types). ASP.NET Core
    serialises camelCase and binds case-insensitively.
  * Express routers (res.json / res.send) and Next.js route handlers
    (NextResponse.json); a zod z.object({...}) body schema.
Consumer side (TS/JS): the generic type argument of the HTTP call
(http.get<Course[]>, axios.get<ApiResponse<X>>), interfaces / type aliases
resolved across the diff, the request body object literal, and the base URL
expression (environment.apiUrl, process.env.X, this.baseUrl ...).

Regex + bracket matching on purpose (no TS/C# parser in the image). Anything
it cannot resolve is None (UNKNOWN). Pure, never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

from .dto_guard import _cs_members
from .shape_model import RequestShape, ResponseShape, camel, real

_log = get_logger("squadcode.contracts.shape_cs_ts")

_CS_EXT = (".cs",)
_TS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_BT = "\x60"
_TPL = "\x60$" "{"
_CS_ERR = re.compile(r"^\s*(NotFound|BadRequest|Unauthorized|Forbid|Conflict|StatusCode|Problem|"
                     r"UnprocessableEntity|ValidationProblem|NoContent)\b")
_CS_LISTY = re.compile(r"\.(ToList|ToListAsync|ToArray|ToArrayAsync)\s*\(|new\s+List\s*<|"
                       r"new\s*\w*\s*\[\s*\]|Array\.Empty|Enumerable\.")
_CS_PRIM = {"int", "long", "short", "string", "bool", "Guid", "double", "float", "decimal",
            "DateTime", "CancellationToken", "IFormFile"}
_CS_TYPES = {"string": "string", "int": "number", "long": "number", "decimal": "number",
             "double": "number", "float": "number", "short": "number", "bool": "boolean",
             "Guid": "string", "DateTime": "string"}
_TS_LIST = re.compile(r"^\s*(?:readonly\s+)?(?:[\w.$]+(?:<[^<>]*>)?\s*\[\s*\]|(?:Readonly)?Array\s*<.*>)\s*$",
                      re.S)


def _balanced(text: str, i: int) -> int:
    """Index just past the bracket that closes text[i] (one of ([{<), or -1."""
    pairs = {"(": ")", "[": "]", "{": "}", "<": ">"}
    if i < 0 or i >= len(text) or text[i] not in pairs:
        return -1
    stack, q, j = [text[i]], "", i + 1
    while j < len(text):
        ch = text[j]
        if q:
            if ch == "\\":
                j += 2
                continue
            if ch == q:
                q = ""
        elif ch in "'\"" + _BT:
            q = ch
        elif ch in pairs and (ch != "<" or stack[-1] == "<"):
            stack.append(ch)
        elif ch in ")]}>" and stack and pairs[stack[-1]] == ch:
            stack.pop()
            if not stack:
                return j + 1
        elif ch in ")]}" and stack and stack[-1] == "<":
            return -1
        j += 1
    return -1


def _split_top(s: str) -> list:
    parts, depth, cur, q = [], 0, "", ""
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = ""
            continue
        if ch in "'\"" + _BT:
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def _line_offset(text: str, line: int) -> int:
    if line <= 1:
        return 0
    idx = -1
    for _ in range(line - 1):
        idx = text.find("\n", idx + 1)
        if idx < 0:
            return len(text)
    return idx + 1


def _lineno(text: str, off: int) -> int:
    return text.count("\n", 0, off) + 1


def _texts(texts: dict, exts) -> dict:
    return {real(p): t for p, t in (texts or {}).items() if real(p).endswith(exts) and t}


# -- C# ---------------------------------------------------------------------------------

def _cs_action(text: str, line: int):
    """(signature, body, body_offset) of the action declared at/after line."""
    off = _line_offset(text, line)
    m = re.compile(r"\b(?:public|private|protected|internal)\b[^;{=(]*\(").search(text, off)
    if m is None or _lineno(text, m.start()) > line + 8:
        return None
    p0 = m.end() - 1
    p1 = _balanced(text, p0)
    if p1 < 0:
        return None
    b0 = text.find("{", p1)
    if b0 < 0 or text[p1:b0].strip().startswith("=>"):
        return None
    b1 = _balanced(text, b0)
    if b1 < 0:
        return None
    return text[m.start():p1], text[b0 + 1:b1 - 1], b0 + 1


def _cs_class_props(texts: dict, name: str):
    for path, t in texts.items():
        m = re.search(r"\b(?:class|record)\s+" + re.escape(name) + r"\b[^{;]*\{", t)
        if not m:
            continue
        b1 = _balanced(t, m.end() - 1)
        body = t[m.end():b1 - 1] if b1 > 0 else ""
        req, decl, types = set(), set(), {}
        for pm in re.finditer(r"((?:\[[^\]\n]+\][ \t\r\n]*)*)public[ \t]+(required[ \t]+)?"
                              r"([\w<>\[\]?.]+(?:,[ \t]?[\w<>\[\]?.]+)*)[ \t]+(\w+)[ \t]*\{[ \t]*get", body):
            nm, ty = pm.group(4), pm.group(3).strip()
            decl.add(nm)
            types[nm] = _CS_TYPES.get(ty.rstrip("?"), "array" if ("List<" in ty or "[]" in ty
                                                                  or "IEnumerable<" in ty) else "")
            if pm.group(2) or "Required" in (pm.group(1) or ""):
                req.add(nm)
        return req, decl, types, f"{path}:{_lineno(t, m.start())}"
    return None


def _cs_ret_shape(expr: str, body: str, texts: dict, where: str):
    e = expr.strip()
    m = re.match(r"(?:Ok|Json|Results\.Ok|TypedResults\.Ok|Results\.Json|new\s+(?:Json|Ok)(?:Object)?Result)\s*\(", e)
    if m:
        p1 = _balanced(e, m.end() - 1)
        inner = e[m.end():p1 - 1].strip() if p1 > 0 else ""
        inner = _split_top(inner)[0].strip() if inner else ""
        return _cs_value_shape(inner, body, texts, where) if inner else None
    return None


def _cs_value_shape(v: str, body: str, texts: dict, where: str):
    m = re.match(r"new\s*\{", v)
    if m:
        p1 = _balanced(v, m.end() - 1)
        block = v[m.end():p1 - 1] if p1 > 0 else ""
        return ResponseShape("object", frozenset(camel(k) for k in _cs_members(block)), where=where)
    m = re.match(r"new\s+([A-Z]\w*)(?:<[^>]*>)?\s*(\{|\()", v)
    if m:
        if m.group(1) == "List":
            return ResponseShape("list", where=where)
        if m.group(2) == "{":
            p1 = _balanced(v, m.end() - 1)
            block = v[m.end():p1 - 1] if p1 > 0 else ""
            return ResponseShape("object", frozenset(camel(k) for k in _cs_members(block)), where=where)
        props = _cs_class_props(texts, m.group(1))
        return ResponseShape("object", frozenset(camel(k) for k in props[1]), where=where) if props else None
    if _CS_LISTY.search(v):
        return ResponseShape("list", where=where)
    m = re.match(r"^(\w+)$", v)
    if m:
        d = re.search(r"\b(?:var|[\w<>\[\]?]+)[ \t]+" + re.escape(m.group(1)) + r"[ \t]*=[ \t]*([^;]+);", body)
        if d:
            if _CS_LISTY.search(d.group(1)):
                return ResponseShape("list", where=where)
            if re.match(r"\s*new\s*\{", d.group(1)):
                return _cs_value_shape(d.group(1).strip(), body, texts, where)
        if re.search(r"\b(?:List|IEnumerable|IList|ICollection)\s*<[^>]+>\s+" + re.escape(m.group(1)) + r"\b",
                     body):
            return ResponseShape("list", where=where)
    return None


def _cs_request(sig: str, cs: dict):
    params = sig[sig.find("(") + 1:]
    for pm in re.finditer(r"(\[[^\]]+\]\s*)?([A-Za-z_][\w<>\[\],.?]*)\s+(\w+)\s*(?=[,)=]|$)", params):
        attr, ty = (pm.group(1) or ""), pm.group(2)
        if any(a in attr for a in ("FromRoute", "FromQuery", "FromServices", "FromHeader")):
            continue
        if "FromBody" not in attr and ty.rstrip("?") in _CS_PRIM:
            continue
        if ty in ("JObject", "JsonElement", "dynamic", "object") or ty.startswith(("Dictionary", "List<object")):
            return None
        props = _cs_class_props(cs, re.sub(r"<.*", "", ty))
        if props:
            return RequestShape(required=props[0], declared=props[1], types=props[2],
                                case_insensitive=True, where=props[3])
        return None
    return None


def cs_producer(texts: dict, fact):
    """(response_shape, request_shape) of a C# action, each possibly None."""
    try:
        cs = _texts(texts, _CS_EXT)
        path = real(getattr(fact, "file_path", "") or "")
        t = cs.get(path)
        if not t:
            return None, None
        act = _cs_action(t, int(getattr(fact, "line_no", 0) or 0))
        if act is None:
            return None, None
        sig, body, boff = act
        shapes = []
        for rm in re.finditer(r"\breturn\s+([^;]+);", body):
            expr = rm.group(1).strip()
            if _CS_ERR.match(expr):
                continue
            shapes.append(_cs_ret_shape(expr, body, cs, f"{path}:{_lineno(t, boff + rm.start())}"))
        resp = None
        if shapes and all(s is not None for s in shapes) and len({s.kind for s in shapes}) == 1:
            resp = shapes[0] if shapes[0].kind == "list" else ResponseShape(
                "object", frozenset().union(*[s.keys for s in shapes]), where=shapes[0].where)
        elif not shapes:
            rt = re.search(r"(?:ActionResult|Task)\s*<\s*(?:ActionResult\s*<)?\s*([\w<>\[\]]+)", sig)
            if rt and re.match(r"(List|IEnumerable|IList|ICollection)<|.*\[\]$", rt.group(1)):
                resp = ResponseShape("list", where=f"{path}:{_lineno(t, boff)}")
        return resp, _cs_request(sig, cs)
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_cs_producer_failed", error=str(e)[:160])
        return None, None


# -- JS / TS producers (Express, Next.js) ------------------------------------------------------

def _js_obj_keys(lit: str):
    """(keys, open) of a JS object literal text starting with '{'."""
    p1 = _balanced(lit, 0)
    if p1 < 0:
        return None
    keys, open_ = set(), False
    for part in _split_top(lit[1:p1 - 1]):
        s = part.strip()
        if not s:
            continue
        if s.startswith("..."):
            open_ = True
            continue
        m = re.match(r"""['"]?([A-Za-z_$][\w$]*)['"]?\s*(:|$|\()""", s)
        if m:
            keys.add(m.group(1))
        else:
            open_ = True
    return keys, open_


def _js_value_shape(v: str, scope: str, where: str, depth: int = 0):
    v = v.strip()
    if not v or depth > 3:
        return None
    if v.startswith("["):
        return ResponseShape("list", where=where)
    if v.startswith("{"):
        k = _js_obj_keys(v)
        return ResponseShape("object", frozenset(k[0]), k[1], where) if k else None
    m = re.match(r"^([A-Za-z_$][\w$]*)$", v)
    if m:
        d = re.search(r"(?:const|let|var)\s+" + re.escape(m.group(1)) + r"\s*(?::[^=]+)?=\s*(?:await\s+)?",
                      scope)
        if d:
            rest = scope[d.end():]
            if rest.startswith(("[", "{")):
                end = _balanced(rest, 0)
                return _js_value_shape(rest[:end] if end > 0 else rest, scope, where, depth + 1)
            if re.match(r"[\w$.]+\.(find|findAll|findMany|filter|map|select|query|all)\s*\(", rest):
                return ResponseShape("list", where=where)
    return None


def _zod_request(scope: str, t: str, path: str):
    if "req.body" not in scope:
        return None
    for b in (scope, t):
        z = re.search(r"z\.object\s*\(\s*\{", b)
        if not z:
            continue
        k0 = z.end() - 1
        k1 = _balanced(b, k0)
        if k1 < 0:
            return None
        req_f, decl = set(), set()
        for part in _split_top(b[k0 + 1:k1 - 1]):
            pm = re.match(r"\s*['\"]?(\w+)['\"]?\s*:\s*(.*)", part, re.S)
            if pm:
                decl.add(pm.group(1))
                if ".optional()" not in pm.group(2) and ".default(" not in pm.group(2):
                    req_f.add(pm.group(1))
        return RequestShape(required=req_f, declared=decl, where=f"{path}:{_lineno(b, k0)}")
    return None


def js_producer(texts: dict, fact):
    """(response_shape, request_shape) of an Express / Next.js handler."""
    try:
        js = _texts(texts, _TS_EXT)
        path = real(getattr(fact, "file_path", "") or "")
        t = js.get(path)
        if not t:
            return None, None
        off = _line_offset(t, int(getattr(fact, "line_no", 0) or 0))
        m = re.compile(r"\.(get|post|put|patch|delete|all)\s*\(|function\s+(GET|POST|PUT|PATCH|DELETE)\s*\(").search(t, off)
        if m is None or _lineno(t, m.start()) > _lineno(t, off) + 2:
            return None, None
        if m.group(2):
            b0 = t.find("{", m.end())
            end = _balanced(t, b0) if b0 >= 0 else -1
        else:
            end = _balanced(t, m.end() - 1)
        if end < 0:
            return None, None
        scope = t[m.start():end]
        shapes = []
        for rm in re.finditer(r"(res(?:\.status\((\d+)\))?|NextResponse|Response)\.(json|send)\s*\(", scope):
            if rm.group(2) and int(rm.group(2)) >= 400:
                continue
            a1 = _balanced(scope, rm.end() - 1)
            if a1 < 0:
                continue
            args = _split_top(scope[rm.end():a1 - 1])
            if len(args) > 1 and re.search(r"status\s*:\s*[45]\d\d", args[1]):
                continue
            shapes.append(_js_value_shape(args[0] if args else "", scope,
                                          f"{path}:{_lineno(t, m.start() + rm.start())}"))
        resp = shapes[0] if shapes and all(shapes) and len({s.kind for s in shapes}) == 1 else None
        return resp, _zod_request(scope, t, path)
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_js_producer_failed", error=str(e)[:160])
        return None, None


# -- TS consumers --------------------------------------------------------------------------------

def _ts_call(t: str, line: int):
    """(generic_text|'', args_text, call_start) of the HTTP call on line."""
    off = _line_offset(t, line)
    eol = t.find("\n", off)
    m = re.compile(r"(?:\.(get|post|put|patch|delete|request)|\bfetch)\s*(<)?").search(
        t, off, (eol if eol >= 0 else len(t)) + 1)
    if m is None:
        return None
    i, gen = m.end(), ""
    if m.group(2):
        g1 = _balanced(t, m.end() - 1)
        if g1 < 0:
            return None
        gen, i = t[m.end():g1 - 1], g1
    while i < len(t) and t[i] in " \t\n":
        i += 1
    if i >= len(t) or t[i] != "(":
        return None
    a1 = _balanced(t, i)
    if a1 < 0:
        return None
    return gen, t[i + 1:a1 - 1], m.start()


def _ts_type_shape(ty: str, texts: dict, where: str, depth: int = 0):
    ty = (ty or "").strip()
    if not ty or depth > 3 or ty in ("any", "unknown", "object", "void"):
        return None
    if _TS_LIST.match(ty):
        return ResponseShape("list", where=where)
    if ty.startswith("{"):
        k = _js_obj_keys(ty.replace(";", ","))
        return ResponseShape("object", frozenset(k[0]), k[1], where) if k else None
    m = re.match(r"([A-Za-z_$][\w$]*)\s*(<.*>)?$", ty, re.S)
    if not m:
        return None
    name = m.group(1)
    for p, t in texts.items():
        d = re.search(r"\binterface\s+" + re.escape(name) + r"\b[^{]*\{", t)
        if d:
            b1 = _balanced(t, d.end() - 1)
            if b1 > 0:
                body = t[d.end():b1 - 1]
                keys = set(re.findall(
                    r"(?:^|[\n;,{])[ \t\r\n]*(?:readonly[ \t]+)?['\"]?([A-Za-z_$][\w$]*)['\"]?[ \t]*\??:", body))
                if keys:
                    return ResponseShape("object", frozenset(keys), "[key" in body,
                                         f"{p}:{_lineno(t, d.start())}")
        a = re.search(r"\btype\s+" + re.escape(name) + r"\b[^=]*=\s*", t)
        if a:
            rest = t[a.end():]
            if rest.startswith("{"):
                stop = _balanced(rest, 0)
            else:
                sm = re.search(r";|\n\s*\n", rest)
                stop = sm.start() if sm else len(rest)
            return _ts_type_shape(rest[:stop], texts, f"{p}:{_lineno(t, a.start())}", depth + 1)
    return None


def _ts_payload(parts: list, t: str, start: int, where: str):
    if len(parts) < 2:
        return None
    body = parts[1].strip()
    bm = re.search(r"body\s*:\s*JSON\.stringify\s*\(", body)
    if bm:
        e = _balanced(body, bm.end() - 1)
        body = body[bm.end():e - 1].strip() if e > 0 else ""
    elif t[start:start + 6].startswith("fetch"):
        return None
    if re.match(r"^[A-Za-z_$][\w$]*$", body):
        d = re.search(r"(?:const|let|var)\s+" + re.escape(body) + r"\s*(?::[^=]+)?=\s*\{", t[:start])
        body = t[d.end() - 1:] if d else ""
    if not body.startswith("{"):
        return None
    k = _js_obj_keys(body)
    if not k or k[1]:
        return None
    return RequestShape(keys=k[0], where=where)


def ts_consumer(texts: dict, fact):
    """(expected_response, payload, base_label) of a TS/JS consumer call."""
    try:
        ts = _texts(texts, _TS_EXT)
        path = real(getattr(fact, "file_path", "") or "")
        t = ts.get(path)
        if not t:
            return None, None, None
        call = _ts_call(t, int(getattr(fact, "line_no", 0) or 0))
        if call is None:
            return None, None, None
        gen, args, start = call
        where = f"{path}:{_lineno(t, start)}"
        exp = _ts_type_shape(gen, ts, where) if gen else None
        parts = _split_top(args)
        payload = None
        if str(getattr(fact, "method", "") or "").upper() in ("POST", "PUT", "PATCH"):
            payload = _ts_payload(parts, t, start, where)
        base = ts_base(parts[0] if parts else "", t, getattr(fact, "base_url", "") or "")
        return exp, payload, base
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_ts_consumer_failed", error=str(e)[:160])
        return None, None, None


def ts_base(url_arg: str, t: str, fact_base: str = "", depth: int = 0):
    """The env var / config member / literal URL a TS call's base comes from."""
    u = (url_arg or "").strip()
    if depth > 3:
        return None
    m = re.match(r"\x60\s*\$\{\s*([^}]+?)\s*\}", u) or re.match(r"([\w$.]+)\s*\+", u)
    if not m:
        if re.match(r"""['"\x60]https?://""", u):
            return u.strip("'\"" + _BT)
        return fact_base or None
    expr = m.group(1).strip()
    env = re.match(r"(?:process\.env|import\.meta\.env)\.([A-Za-z_]\w*)", expr)
    if env:
        return env.group(1)
    if expr.startswith("this."):
        name = expr[5:]
        d = re.search(r"\b" + re.escape(name) + r"\s*(?::[^=;]+)?=\s*([^;\n]+)", t)
        if not d:
            return None
        val = d.group(1).strip()
        if val.startswith(("'", '"')):
            return val.strip("'\"") if "://" in val else None
        if val.startswith(_BT):
            return ts_base(val, t, fact_base, depth + 1)
        return ts_base(_TPL + val + "}", t, fact_base, depth + 1)
    if "." in expr:
        return expr.rsplit(".", 1)[1]
    d = re.search(r"(?:const|let|var)\s+" + re.escape(expr) + r"\s*(?::[^=]+)?=\s*([^;\n]+)", t)
    if d:
        val = d.group(1).strip()
        if val.startswith(("'", '"')):
            return val.strip("'\"") if "://" in val else None
        if val.startswith(_BT):
            return ts_base(val, t, fact_base, depth + 1)
        return ts_base(_TPL + val + "}", t, fact_base, depth + 1)
    return expr


__all__ = ["cs_producer", "js_producer", "ts_base", "ts_consumer"]
