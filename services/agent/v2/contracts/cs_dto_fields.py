"""C# producer response fields AS SERIALIZED on the wire.

Before: no response-field facts came out of a C# producer whose returned DTO
sits outside the route hunk (ACA.API FunnelsController GET /{funnelId}/structure
returns FunnelStructureDto declared elsewhere), so field_drift could not fire
while the contract said snake_case (funnel_id, step_ids, suggested_step_types)
and ASP.NET Core serializes camelCase by default (funnelId, stepIds ...).

Now, from the party's FULL files (the changed files + @repo/ evidence):
  1. the action serving the contract route (the shared route rule);
  2. the DTO it returns: ActionResult<T> / Task<T> / [ProducesResponseType(typeof(T))]
     / return Ok(new T ...) / Ok(x) with x declared or returned by a method whose
     signature is visible;
  3. the DTO's public properties (class / record incl. positional / struct, base
     class merged, [JsonIgnore] dropped), nested DTOs (List<StageDto> ...);
  4. the serializer naming policy: System.Text.Json default camelCase;
     [JsonPropertyName("x")] / Newtonsoft [JsonProperty("x")] win per property;
     a configured PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower /
     SnakeCaseUpper / KebabCaseLower / KebabCaseUpper / CamelCase / null
     (PascalCase), or a Newtonsoft NamingStrategy / ContractResolver, wins over
     the default; a custom or conflicting policy = UNKNOWN.
The wire names are compared CASE-SENSITIVELY with the contract response fields:
a required contract field missing on the wire is a PROVEN field_drift row with
file:line evidence. Anything unresolved (no action, no DTO, generic envelope,
unresolvable base class, custom policy, no shared field) = UNKNOWN = no row.
Pure, never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.cs_dto_fields")
_OFF = ("off", "false", "0", "no", "disabled")
_MAX_DEPTH = 3

# Files that configure serialization (full_files keeps them as @repo/ evidence).
NAMING_HINT = re.compile(r"PropertyNamingPolicy|NamingStrategy|ContractResolver")
# Response DTO references in a controller (full_files reads <Name>.cs too).
RESP_DTO_REF = re.compile(
    r"ActionResult\s*<\s*(?:(?:List|IEnumerable|IReadOnlyList|ICollection)\s*<\s*)?([A-Z]\w{2,})|"
    r"ProducesResponseType\s*(?:<\s*([A-Z]\w{2,})|\(\s*typeof\s*\(\s*(?:(?:List|IEnumerable)\s*<\s*)?([A-Z]\w{2,}))|"
    r"\bOk\s*\(\s*new\s+([A-Z]\w{2,})")

_POLICY = re.compile(r"PropertyNamingPolicy\s*=\s*(?:(null)\b|JsonNamingPolicy\s*\.\s*(\w+)|(\S))")
_STRATEGY = re.compile(r"NamingStrategy\s*=\s*new\s+(\w+?)NamingStrategy\b")
_RESOLVER = re.compile(r"ContractResolver\s*=\s*new\s+(CamelCasePropertyNamesContractResolver|DefaultContractResolver)\b"
                       r"(\s*(?:\(\s*\))?\s*\{[^}]*NamingStrategy)?")
_SERIALIZER_SETUP = re.compile(r"AddJsonOptions|ConfigureHttpJsonOptions|AddNewtonsoftJson|Configure\s*<\s*\w*JsonOptions|"
                               r"JsonSerializerSettings|AddControllers")
_JNP = {"camelcase": "camel", "snakecaselower": "snake_lower", "snakecaseupper": "snake_upper",
        "kebabcaselower": "kebab_lower", "kebabcaseupper": "kebab_upper"}
_NS = {"camelcase": "camel", "snakecase": "snake_lower", "kebabcase": "kebab_lower", "default": "pascal"}
POLICY_LABEL = {"camel": "camelCase", "pascal": "PascalCase (no policy)", "snake_lower": "snake_case_lower",
                "snake_upper": "SNAKE_CASE_UPPER", "kebab_lower": "kebab-case-lower", "kebab_upper": "KEBAB-CASE-UPPER"}

_PRIM = {"int", "long", "short", "byte", "string", "bool", "Guid", "double", "float", "decimal", "DateTime",
         "DateTimeOffset", "DateOnly", "TimeOnly", "TimeSpan", "object", "dynamic", "char", "uint", "ulong",
         "Int32", "Int64", "String", "Boolean", "Decimal", "Double"}
_NON_DTO = _PRIM | {"IActionResult", "ActionResult", "IResult", "JsonResult", "OkObjectResult", "ObjectResult",
                    "Task", "ValueTask", "void", "JObject", "JsonElement", "JsonDocument", "IEnumerable"}
_LIST = re.compile(r"^(?:List|IList|IEnumerable|IReadOnlyList|IReadOnlyCollection|ICollection|HashSet|Collection|"
                   r"ImmutableArray|ImmutableList)\s*<\s*(.+)\s*>$", re.S)
_WRAP = re.compile(r"^(?:Task|ValueTask|ActionResult)\s*<\s*(.+)\s*>$", re.S)
_CS_ERR = re.compile(r"^\s*(?:NotFound|BadRequest|Unauthorized|Forbid|Conflict|StatusCode|Problem|NoContent|"
                     r"UnprocessableEntity|ValidationProblem|Challenge|Redirect\w*|File|Accepted\w*|Created\w*)\b")
_MODS = r"(?:(?:public|private|protected|internal|static|async|virtual|override|abstract|sealed|new|extern|unsafe)\s+)"
_SIG_RET = re.compile(r"^\s*" + _MODS + r"+(.+?)\s+(\w+)\s*(?:<[^()]*>)?\s*\(", re.S)
_PROP = re.compile(r"((?:\[[^\]\n]*\][ \t]*(?:\r?\n[ \t]*)?)*)\bpublic[ \t]+"
                   r"((?:(?:required|virtual|override|new|sealed|static|readonly|const)[ \t]+)*)"
                   r"([\w.]+(?:[ \t]*<[^;{}()=]*>)?[ \t]*\??(?:\[\])?\??)[ \t]+(\w+)[ \t]*(\{[ \t]*(?:get|init|set)\b|=>)")
_ATTR_NAME = re.compile(r"\bJsonPropertyName\s*\(\s*\"([^\"]+)\"|\bJsonProperty\s*\(\s*(?:PropertyName\s*=\s*)?\"([^\"]+)\"")
_ATTR_IGNORE = re.compile(r"\bJsonIgnore\b(?!\s*\(\s*Condition\s*=\s*JsonIgnoreCondition\s*\.\s*(?:WhenWritingNull|"
                          r"WhenWritingDefault))")


def on() -> bool:
    return True


# -- small text helpers --------------------------------------------------------------------

def _shape():
    from . import shape_cs_ts as _s  # noqa: PLC0415
    return _s


def _lineno(text: str, off: int) -> int:
    return text.count("\n", 0, max(0, off)) + 1


def _uncomment(text: str) -> str:
    """Block + whole-line comments blanked (line numbers kept)."""
    t = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text or "", flags=re.S)
    return re.sub(r"(?m)^([ \t]*)//.*$", r"\1", t)


def _cs_texts(texts: dict) -> dict:
    return {str(p): t for p, t in (texts or {}).items() if str(p).endswith(".cs") and isinstance(t, str) and t}


def _norm(name: str) -> str:
    return re.sub(r"[_\-\s]", "", str(name or "")).lower()


# -- naming policy ---------------------------------------------------------------------------

def _dotnet_camel(name: str) -> str:
    """System.Text.Json JsonNamingPolicy.CamelCase (and Newtonsoft's) algorithm."""
    n = str(name or "")
    if not n or not n[0].isupper():
        return n
    ch = list(n)
    for i in range(len(ch)):
        if i == 1 and not ch[i].isupper():
            break
        if i > 0 and i + 1 < len(ch) and not ch[i + 1].isupper():
            if ch[i + 1] == " ":
                ch[i] = ch[i].lower()
            break
        ch[i] = ch[i].lower()
    return "".join(ch)


def _words(name: str) -> list:
    words, cur, n = [], "", str(name or "")
    for i, c in enumerate(n):
        if c in "_- ":
            if cur:
                words.append(cur)
            cur = ""
            continue
        if c.isupper() and cur:
            prev, nxt = n[i - 1], (n[i + 1] if i + 1 < len(n) else "")
            if prev.islower() or prev.isdigit() or (prev.isupper() and nxt.islower()):
                words.append(cur)
                cur = ""
        cur += c
    if cur:
        words.append(cur)
    return words


def wire_name(prop: str, policy: str) -> str:
    """The JSON name a C# property gets under policy (no attribute override)."""
    if policy == "pascal":
        return prop
    if policy == "camel":
        return _dotnet_camel(prop)
    sep = "_" if policy.startswith("snake") else "-"
    return sep.join(x.upper() if policy.endswith("upper") else x.lower() for x in _words(prop))


def naming_policy(texts: dict) -> tuple:
    """(policy, where). policy: camel | pascal | snake_lower | snake_upper | kebab_lower |
    kebab_upper, or None = UNKNOWN (custom / conflicting). where: 'file:line' or 'default'."""
    found: dict = {}
    for path, raw in sorted(_cs_texts(texts).items()):
        t = _uncomment(raw)
        if not _SERIALIZER_SETUP.search(t):
            continue          # a local JsonSerializerOptions (an outbound client) is not the API's policy
        hits = []
        for m in _POLICY.finditer(t):
            pol = "pascal" if m.group(1) else (_JNP.get((m.group(2) or "").lower()) if m.group(2) else None)
            hits.append((pol, m.start()))
        for m in _STRATEGY.finditer(t):
            hits.append((_NS.get(m.group(1).lower()), m.start()))
        for m in _RESOLVER.finditer(t):
            if m.group(1).startswith("CamelCase"):
                hits.append(("camel", m.start()))
            elif not m.group(2):
                hits.append(("pascal", m.start()))
        for pol, off in hits:
            where = f"{path}:{_lineno(t, off)}"
            if pol is None:
                return None, where
            found.setdefault(pol, where)
    if len(found) > 1:
        return None, ", ".join(sorted(found.values()))[:200]
    if found:
        pol, where = next(iter(found.items()))
        return pol, where
    return "camel", "default"


# -- type resolution ------------------------------------------------------------------------

def _unwrap(ty: str):
    """('object'|'list', TypeName) of a C# return/property type, or None."""
    t = re.sub(r"\s+", " ", str(ty or "")).strip().rstrip("?").strip()
    for _ in range(4):
        m = _WRAP.match(t)
        if not m:
            break
        t = m.group(1).strip().rstrip("?").strip()
    kind = "object"
    m = _LIST.match(t)
    if m:
        kind, t = "list", m.group(1).strip().rstrip("?").strip()
    elif t.endswith("[]"):
        kind, t = "list", t[:-2].strip().rstrip("?").strip()
    t = t.split(".")[-1] if "<" not in t else t
    if t in _NON_DTO or not re.match(r"^[A-Z]\w*$", t):
        return None
    return kind, t


def _first_arg(expr: str, m) -> str:
    s = _shape()
    p1 = s._balanced(expr, m.end() - 1)
    inner = expr[m.end():p1 - 1].strip() if p1 > 0 else ""
    parts = s._split_top(inner) if inner else []
    return parts[0].strip() if parts else ""


def _method_return(texts: dict, name: str):
    found = set()
    rx = re.compile(r"(?m)^[ \t]*" + _MODS + r"*([\w.]+(?:\s*<[^;{}()=]*>)?\??(?:\[\])?)\s+" + re.escape(name)
                    + r"\s*(?:<[^()]*>)?\s*\(")
    for t in _cs_texts(texts).values():
        for m in rx.finditer(_uncomment(t)):
            if m.group(1) in ("return", "await", "new", "var", "else"):
                continue
            found.add(_unwrap(m.group(1)))
    return next(iter(found)) if len(found) == 1 else None


def _expr_type(expr: str, body: str, texts: dict, depth: int = 0):
    e = str(expr or "").strip()
    if depth > 3 or not e:
        return None
    m = re.match(r"(?:Ok|Json|Results\.Ok|TypedResults\.Ok|Results\.Json|new\s+(?:Ok|Json)(?:Object)?Result)\s*\(", e)
    if m:
        e = _first_arg(e, m)
        if not e:
            return None
    e = re.sub(r"^await\s+", "", e).strip()
    m = re.match(r"^new\s+([A-Z][\w.]*)\s*(<)?", e)
    if m:
        return None if m.group(2) else _unwrap(m.group(1))
    m = re.match(r"^([A-Za-z_]\w*)$", e)
    if m:
        v = re.escape(m.group(1))
        d = re.search(r"\bvar\s+" + v + r"\s*=\s*([^;]+);", body)
        if d:
            return _expr_type(d.group(1), body, texts, depth + 1)
        d = re.search(r"([\w.]+(?:\s*<[^;{}()=]*>)?\??(?:\[\])?)\s+" + v + r"\s*=", body)
        return _unwrap(d.group(1)) if d and d.group(1) not in ("return", "await") else None
    m = re.match(r"^(?:[\w.]+\s*\.\s*)?(\w+)\s*(?:<[^()]*>)?\s*\(", e)
    if m and not re.match(r"^(?:[\w.]+\s*\.\s*)?(?:Select|Where|ToList|ToListAsync|FirstOrDefault\w*|Single\w*)\b",
                          e):
        return _method_return(texts, m.group(1))
    return None


def resolve_return(texts: dict, path: str, line: int):
    """(kind, TypeName, 'file:line') of the DTO the action at path:line returns, or None."""
    s = _shape()
    t = _cs_texts(texts).get(path)
    if not t:
        return None
    act = s._cs_action(t, int(line or 0))
    if act is None:
        return None
    sig, body, boff = act
    where = f"{path}:{_lineno(t, boff)}"
    sm = _SIG_RET.match(sig)
    from_sig = _unwrap(sm.group(1)) if sm else None
    head = t[s._line_offset(t, int(line or 0)):t.find(sig)] if sig in t else ""
    pm = re.search(r"ProducesResponseType\s*(?:<\s*([\w<>\[\]]+)\s*>|\(\s*typeof\s*\(\s*([\w<>\[\]]+)\s*\))", head)
    from_attr = _unwrap(pm.group(1) or pm.group(2)) if pm else None
    found, unresolved = set(), False
    for rm in re.finditer(r"\breturn\s+([^;]+);", body):
        ex = rm.group(1).strip()
        if _CS_ERR.match(ex):
            continue
        r = _expr_type(ex, body, texts)
        if r is None:
            unresolved = True
        else:
            found.add(r)
    if len(found) == 1 and not unresolved:
        got = next(iter(found))
        if from_sig and from_sig != got:
            return None
        return got[0], got[1], where
    if len(found) > 1:
        return None
    pick = from_sig or from_attr
    if pick and (not found or found == {pick}):
        return pick[0], pick[1], where
    return None


# -- DTO properties ----------------------------------------------------------------------------

def _strip_nested_types(body: str) -> str:
    s = _shape()
    out, i = body, 0
    rx = re.compile(r"\b(?:class|record|struct|enum|interface)\s+\w+[^{;]*\{")
    for _ in range(20):
        m = rx.search(out, i)
        if not m:
            break
        end = s._balanced(out, m.end() - 1)
        if end < 0:
            break
        out = out[:m.start()] + re.sub(r"[^\n]", " ", out[m.start():end]) + out[end:]
        i = m.start() + 1
    return out


_DECL_ANY = re.compile(r"\b(?:record\s+(?:class|struct)|record|class|struct)\s+(\w+)\b")
# sq-e2e r7: the journey's body hints looked up ~400 DTOs in a 2300-file back, and every lookup uncommented and
# scanned EVERY file (~65 s of the ~4 min "journey.body_hints" step). A per-texts index name → files is built once
# (the few most recent text sets: the back + the stack's other services) and only those files are read again.
_DECL_IDX: list = []


def index_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down -> default on
        _log.debug("cs_dto_fields.index_flag_failed", error=type(e).__name__)
        return True


def _decl_files(texts: dict) -> dict:
    key = (id(texts), len(texts or {}), next(iter(texts), "") if texts else "")
    for k, idx in _DECL_IDX:
        if k == key:
            return idx
    idx: dict = {}
    for path, t in _cs_texts(texts).items():
        for m in _DECL_ANY.finditer(_uncomment(t)):
            idx.setdefault(m.group(1), set()).add(path)
    _DECL_IDX.append((key, idx))
    del _DECL_IDX[:-4]
    return idx


def _decl(texts: dict, name: str):
    """(path, uncommented text, match) of the ONE declaration of a class/record/struct, or None."""
    rx = re.compile(r"\b(?:record\s+(?:class|struct)|record|class|struct)\s+" + re.escape(name) + r"\b")
    hits = []
    cs = _cs_texts(texts)
    paths = sorted(cs)
    if len(cs) > 50 and index_on():
        paths = sorted(_decl_files(texts).get(name) or ())
    for path in paths:
        u = _uncomment(cs[path])
        hits.extend((path, u, m) for m in rx.finditer(u))
    return hits[0] if len(hits) == 1 else None


def _wire_of(attrs: str, prop: str, policy: str) -> str:
    m = _ATTR_NAME.search(attrs or "")
    return (m.group(1) or m.group(2)) if m else wire_name(prop, policy)


def _positional(t: str, path: str, start: int, pol: str, out: dict) -> int:
    """Positional record parameters at t[start] == '(' into out; returns the index past ')' or -1."""
    s = _shape()
    p1 = s._balanced(t, start)
    if p1 < 0:
        return -1
    for part in s._split_top(t[start + 1:p1 - 1]):
        pm = re.match(r"\s*((?:\[[^\]]*\]\s*)*)([\w.]+(?:\s*<[^=]*>)?\??(?:\[\])?\??)\s+(\w+)\s*(?:=.*)?$",
                      part, re.S)
        if not pm:
            return -1
        if _ATTR_IGNORE.search(pm.group(1) or ""):
            continue
        off = t.find(part, start)
        out[_wire_of(pm.group(1), pm.group(3), pol)] = {
            "prop": pm.group(3), "type": pm.group(2).strip(), "where": f"{path}:{_lineno(t, off)}"}
    return p1


def dto_fields(texts: dict, name: str, policy: str, depth: int = 0):
    """{wire_name: {prop, type, where}} of a DTO's serialized properties, or None (UNKNOWN)."""
    d = _decl(texts, name) if depth <= _MAX_DEPTH else None
    if d is None:
        return None
    s = _shape()
    path, t, m = d
    pos = m.end()
    if re.match(r"\s*<", t[pos:]):
        return None                                    # generic envelope (ApiResponse<T>): UNKNOWN
    cls = re.search(r"NamingStrategyType\s*=\s*typeof\s*\(\s*(\w+?)NamingStrategy\s*\)",
                    t[max(0, m.start() - 400):m.start()].split("}")[-1])
    pol = _NS.get(cls.group(1).lower()) if cls else policy
    if pol is None:
        return None
    out: dict = {}
    k = pos + len(t[pos:]) - len(t[pos:].lstrip())
    if t[k:k + 1] == "(":
        pos = _positional(t, path, k, pol, out)
        if pos < 0:
            return None
    head = re.match(r"\s*:\s*([^{;]+)", t[pos:])
    if head and head.group(1).strip():
        base = re.sub(r"\(.*", "", s._split_top(head.group(1).strip())[0], flags=re.S).strip()
        if base and not re.match(r"^I[A-Z]", base):
            inherited = dto_fields(texts, base, pol, depth + 1) if "<" not in base else None
            if inherited is None:
                return None                            # base class not visible: UNKNOWN, never a guess
            for w, v in inherited.items():
                out.setdefault(w, v)
    b0 = re.search(r"[{;]", t[pos:])
    if b0 and t[pos + b0.start()] == "{":
        bs = pos + b0.start()
        be = s._balanced(t, bs)
        if be < 0:
            return None
        body = _strip_nested_types(t[bs + 1:be - 1])
        for pm in _PROP.finditer(body):
            if re.search(r"\b(?:static|const)\b", pm.group(2) or "") or _ATTR_IGNORE.search(pm.group(1) or ""):
                continue
            out[_wire_of(pm.group(1), pm.group(4), pol)] = {
                "prop": pm.group(4), "type": pm.group(3).strip(),
                "where": f"{path}:{_lineno(t, bs + 1 + pm.start(4))}"}
    return out or None


# -- compare against the contract ---------------------------------------------------------------

def _shape_dict(contract) -> dict:
    rb = getattr(contract, "response_body", None)
    if rb is None and isinstance(contract, dict):
        rb = contract.get("response_body")
    try:
        return rb.to_dict() if hasattr(rb, "to_dict") else (rb if isinstance(rb, dict) else {})
    except Exception as e:  # noqa: BLE001
        _log.debug("cs_dto_contract_shape_failed", error=str(e)[:100])
        return {}


def _obj(sh: dict):
    """(object shape, is_list) unwrapping one array level."""
    sh = sh if isinstance(sh, dict) else {}
    if str(sh.get("type") or "").lower() == "array":
        return (sh.get("items") if isinstance(sh.get("items"), dict) else {}), True
    return sh, False


def _needed(sh: dict) -> list:
    req = [str(r) for r in (sh.get("required") or [])]
    return req or [str(n) for n in (sh.get("properties") or {})]


def _compare(sh: dict, fields: dict, texts: dict, policy: str, prefix: str, depth: int,
             missing: list, evidence: list) -> None:
    if str(sh.get("type") or "").lower() != "object":
        return
    props = sh.get("properties") if isinstance(sh.get("properties"), dict) else {}
    for name in _needed(sh):
        f = fields.get(name)
        if f is None:
            missing.append(prefix + name)
            cand = next(((w, v) for w, v in fields.items() if _norm(w) == _norm(name)), None)
            evidence.append(f"{prefix}{name}: " + (
                f"{cand[1]['prop']} is serialized as '{cand[0]}' ({cand[1]['where']})" if cand
                else "no property serializes to this name"))
            continue
        sub, sub_list = _obj(props.get(name) or {})
        if depth >= _MAX_DEPTH or str(sub.get("type") or "").lower() != "object" or not sub.get("properties"):
            continue
        u = _unwrap(f.get("type") or "")
        if u is None or (u[0] == "list") != sub_list:
            continue
        nested = dto_fields(texts, u[1], policy, depth + 1)
        if nested:
            _compare(sub, nested, texts, policy, prefix + name + ("[]." if sub_list else "."), depth + 1,
                     missing, evidence)


def producer_wire_fields(texts: dict, method: str, path: str, project=None):
    """{action, dto, dto_kind, dto_where, policy, policy_where, fields} of the C# action
    serving (method, path) in texts ({rel_path: current source}), or None (UNKNOWN)."""
    from .registry import producer_facts_for_diff  # noqa: PLC0415
    from .resolve import is_param_only_path, routes_agree  # noqa: PLC0415
    cs = _cs_texts(texts)
    if not cs:
        return None
    facts = [f for f in producer_facts_for_diff(cs, project)
             if str(getattr(f, "file_path", "") or "").endswith(".cs") and not is_param_only_path(f.url or "")
             and routes_agree(str(method or "").upper(), str(path or ""), (f.method or "").upper(), f.url or "")]
    if not facts:
        return None
    f = facts[0]
    ret = resolve_return(cs, str(f.file_path), int(f.line_no or 0))
    policy, pwhere = naming_policy(cs) if ret else (None, "")
    fields = dto_fields(cs, ret[1], policy) if (ret and policy) else None
    if not fields:
        return None
    d = _decl(cs, ret[1])
    return {"action": f"{f.file_path}:{f.line_no}", "dto": ret[1], "dto_kind": ret[0],
            "dto_where": f"{d[0]}:{_lineno(d[1], d[2].start())}" if d else ret[2],
            "policy": policy, "policy_where": pwhere, "fields": fields}


def _directive(wf: dict, missing: list, evidence: list) -> str:
    label = POLICY_LABEL.get(wf["policy"], wf["policy"])
    src = "the ASP.NET Core default" if wf["policy_where"] == "default" else wf["policy_where"]
    return "\n".join([
        "## CRITICAL - the C# response DTO is serialized with names the contract does not use",
        f"{wf['dto']} ({wf['dto_where']}) is returned by {wf['action']}; with the {label} naming policy "
        f"({src}) its JSON names are: {', '.join(sorted(wf['fields']))}.",
        f"The locked contract requires: {', '.join(missing)} (exact, case-sensitive).",
        *[f"- {e}" for e in evidence[:12]],
        "Fix the PRODUCER: put [JsonPropertyName(\"<contract name>\")] on each listed property (or use "
        "the serializer naming policy that yields the contract names). Do NOT rename the contract fields."])


def field_drift_row(contract, prod_party, texts: dict, method: str, path: str, project=None):
    """A PROVEN producer field_drift row (a required contract response field missing on
    the C# wire, case-sensitive, file:line evidence), or None (holds / UNKNOWN)."""
    sh, is_list = _obj(_shape_dict(contract))
    if str(sh.get("type") or "").lower() != "object" or not sh.get("properties"):
        return None
    wf = producer_wire_fields(texts, method, path, project)
    if wf is None or (wf["dto_kind"] == "list") != is_list:
        return None
    if not any(_norm(n) == _norm(w) for n in _needed(sh) for w in wf["fields"]):
        return None                                    # no shared field: not provably the same DTO
    missing: list = []
    evidence: list = []
    _compare(sh, wf["fields"], texts, wf["policy"], "", 0, missing, evidence)
    if not missing:
        return None
    from .schema import party_stable_key  # noqa: PLC0415
    return {"contract_id": getattr(contract, "id", "") or (contract.get("id") if isinstance(contract, dict) else ""),
            "side": "producer", "party_key": party_stable_key(prod_party) if prod_party is not None else "",
            "reason": "field_drift", "check": "cs_dto_fields", "treaty_endpoint": (str(method or "").upper(), path),
            "treaty_fields": sorted(str(n) for n in (sh.get("properties") or {})), "producer_missing": missing,
            "wire_fields": sorted(wf["fields"]), "dto": wf["dto"], "dto_where": wf["dto_where"],
            "action": wf["action"], "naming_policy": wf["policy"], "naming_policy_where": wf["policy_where"],
            "evidence": evidence[:12], "directive": _directive(wf, missing, evidence)}


def party_texts(party, prod_diff: dict | None, party_full_files: dict | None) -> dict:
    """{real_path: current text}: changed full files > diff reconstruction > @repo/ evidence."""
    from .full_files import REPO_PREFIX, SCANNED_KEY  # noqa: PLC0415
    from .shape_model import CTX, file_texts  # noqa: PLC0415
    full: dict = {}
    if isinstance(party_full_files, dict) and party is not None:
        tid = getattr(party, "todo_id", "")
        full = (party_full_files.get(tid) if tid and tid in party_full_files
                else party_full_files.get(getattr(party, "todo_idx", None))) or {}
    out = {str(k)[len(REPO_PREFIX):]: v for k, v in full.items()
           if isinstance(v, str) and v and str(k).startswith(REPO_PREFIX)}
    own = {k: v for k, v in full.items() if k != SCANNED_KEY and not str(k).startswith(REPO_PREFIX)}
    for k, v in file_texts(prod_diff or {}, own).items():
        out[k[len(CTX):] if k.startswith(CTX) else k] = v
    return out


def append_field_drift(out: dict, contract, prod, prod_diff: dict | None, party_full_files: dict | None,
                       method: str, path: str, project=None) -> None:
    """STEP-C hook: add the C# DTO wire-name field_drift row once per contract. Never raises."""
    if not isinstance(out, dict):
        return
    try:
        cid = getattr(contract, "id", "")
        if any(isinstance(r, dict) and r.get("contract_id") == cid and r.get("side") == "producer"
               and r.get("reason") == "field_drift" for r in out.get("drift") or []):
            return
        row = field_drift_row(contract, prod, party_texts(prod, prod_diff, party_full_files), method, path,
                              project)
        if row:
            out.setdefault("drift", []).append(row)
            _log.warning("contract_cs_dto_field_drift", contract=str(cid)[:60], dto=row["dto"],
                         missing=row["producer_missing"][:8], policy=row["naming_policy"],
                         where=row["dto_where"][:120])
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_cs_dto_fields_failed", contract=str(getattr(contract, "id", ""))[:60],
                     error=str(e)[:160])


__all__ = ["NAMING_HINT", "RESP_DTO_REF", "append_field_drift", "dto_fields", "field_drift_row",
           "naming_policy", "on", "party_texts", "producer_wire_fields", "resolve_return", "wire_name"]
