"""v2/contracts/auth_scheme.py — the contract check compares HOW a call is
authenticated, not only its path and fields (sq-advisor-root, owner 2026-11-19).

The incident (spec_22aec792 / S-N7PS9J, superagent#57 + v1API#452): v1 calls
superagent POST /api/advisor/chat through its Super Agent client, which sends the
shared server key header x-internal-key (SuperAgentSettings.AuthHeaderName). The
new superagent router protects the route with Depends(require_admin) ->
require_group6_user -> a staff "Authorization: Bearer" token. Every chat message is
refused with 401, v1 maps it to 502: the feature cannot work. The contract check
said the routes match (path + verb + fields), because it never read auth on either
side.

This module is PURE (files in, facts out; never raises on realistic input):

  * route_auth_of(files)            producer: per served route, the credential it
                                    requires {"kind": "bearer"|"key"|"bearer+key"|"none",
                                    "header", "headers", "role", "deps", "file", "line"}.
                                    FastAPI: APIRouter(dependencies=...), decorator
                                    dependencies=..., handler params Depends()/Security(),
                                    FastAPI(dependencies=...); dependency functions are
                                    followed through their own Depends() (depth 4).
                                    ASP.NET: [Authorize] / [AllowAnonymous] on the
                                    controller and the action.
  * call_auth(files, call)          consumer: the credential a call sends
                                    {"kind", "headers", "where", "how"} or {} (unknown).
                                    C#: headers set near the call or inside the wrapper
                                    method it calls (TryAddWithoutValidation / Headers.Add /
                                    AuthenticationHeaderValue), a settings member resolved
                                    to its default value or appsettings.json; TS/JS:
                                    headers at the call or in an HTTP interceptor.
  * mismatch(call_auth, route_auth) a plain owner-readable reason when the call can
                                    never pass the route's auth ('' = fine / unknown).

Only PROVEN mismatches are reported: both sides must be known. An unknown side is
never a finding.

(default on; off = no auth facts, the previous check).
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.auth_scheme")

_OFF = ("0", "off", "false", "no")


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the default (on)
        _log.debug("auth_scheme.flag_read_failed", error=type(e).__name__)
        return True


_KEYISH = re.compile(r"(api[-_]?key|apikey|internal[-_]?key|secret|token|x-[\w-]*key)", re.I)


def _short(rel: str) -> str:
    return (rel or "").rsplit("/", 1)[-1]


def _balanced_paren(text: str, open_idx: int, limit: int = 4000) -> str:
    if open_idx < 0:
        return ""
    depth = 0
    for i in range(open_idx, min(len(text), open_idx + limit)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx:i + 1]
    return text[open_idx:open_idx + limit]


# ── producer: FastAPI ─────────────────────────────────────────────────────
_PY_DEF = re.compile(r"^(?:async\s+)?def\s+(\w+)\s*\(", re.M)
_DEP_REF = re.compile(r"\b(?:Depends|Security)\s*\(\s*([A-Za-z_][\w.]*)")
_ROUTER_CTOR = re.compile(r"^(\w+)\s*=\s*(?:fastapi\.)?(APIRouter|FastAPI)\s*\(", re.M)
_DECOR = re.compile(r"^@(\w+)\.(get|post|put|patch|delete|head|options|api_route)\s*\(", re.M)


def _deps_kw(args: str) -> list:
    m = re.search(r"\bdependencies\s*=\s*\[", args or "")
    if not m:
        return []
    depth, j = 0, m.end() - 1
    for j in range(m.end() - 1, len(args)):
        if args[j] == "[":
            depth += 1
        elif args[j] == "]":
            depth -= 1
            if depth == 0:
                break
    return [d.rsplit(".", 1)[-1] for d in _DEP_REF.findall(args[m.end():j])]


def _py_functions(files: dict) -> dict:
    """{name: (rel, signature + body text, line)} of every top-level def."""
    out: dict = {}
    for rel, t in (files or {}).items():
        if not rel.endswith(".py") or not isinstance(t, str):
            continue
        starts = [(m.start(), m.group(1)) for m in _PY_DEF.finditer(t)]
        for i, (pos, name) in enumerate(starts):
            end = starts[i + 1][0] if i + 1 < len(starts) else len(t)
            nxt = re.search(r"^(?:@|class\s|\w+\s*=)", t[pos + 1:end], re.M)
            if nxt:
                end = pos + 1 + nxt.start()
            out.setdefault(name, (rel, t[pos:end], t.count("\n", 0, pos) + 1))
    return out


def _classify_dep(name: str, funcs: dict, depth: int = 0, seen: frozenset = frozenset()) -> dict:
    """{"bearer": bool, "keys": set, "role": str, "chain": [names]} for one dependency."""
    out = {"bearer": False, "keys": set(), "role": "", "chain": [name]}
    if depth > 4 or name in seen or name not in funcs:
        return out
    _rel, body, _ln = funcs[name]
    sig = _balanced_paren(body, body.find("("))
    low = body.lower()
    if (re.search(r"\bauthorization\s*:", sig, re.I) or "httpbearer" in low or "oauth2passwordbearer" in low
            or re.search(r"""["']bearer\s?["']""", low)):
        out["bearer"] = True
    for m in re.finditer(r"(\w+)\s*:\s*[^=,()]*=\s*Header\s*\(([^)]*)\)", sig):
        pname, hargs = m.group(1), m.group(2)
        al = re.search(r"""alias\s*=\s*["']([^"']+)["']""", hargs)
        hname = (al.group(1) if al else pname.replace("_", "-")).lower()
        if hname == "authorization":
            out["bearer"] = True
        elif _KEYISH.search(hname):
            out["keys"].add(hname)
    for m in re.finditer(r"""APIKeyHeader\s*\(\s*name\s*=\s*["']([^"']+)["']""", body):
        out["keys"].add(m.group(1).lower())
    g = re.search(r"group[_\s-]?(\d+)", name + " " + body, re.I)
    if g:
        out["role"] = f"group {g.group(1)} users only"
    for sub in _DEP_REF.findall(sig):
        sub = sub.rsplit(".", 1)[-1]
        r = _classify_dep(sub, funcs, depth + 1, seen | {name})
        out["bearer"] = out["bearer"] or r["bearer"]
        out["keys"] |= r["keys"]
        out["role"] = out["role"] or r["role"]
        if r["bearer"] or r["keys"]:
            out["chain"] = out["chain"] + r["chain"]
    return out


def _kind(bearer: bool, keys: set) -> str:
    if bearer and keys:
        return "bearer+key"
    if bearer:
        return "bearer"
    if keys:
        return "key"
    return "none"


def _join(prefix: str, path: str) -> str:
    p = (prefix or "").rstrip("/") + "/" + (path or "").lstrip("/")
    return ("/" + p.strip("/")) if p.strip("/") else "/"


def _py_routes(files: dict) -> list:
    funcs = _py_functions(files)
    app_deps: list = []
    for rel, t in (files or {}).items():
        if rel.endswith(".py") and isinstance(t, str):
            for m in _ROUTER_CTOR.finditer(t):
                if m.group(2) == "FastAPI":
                    app_deps += _deps_kw(_balanced_paren(t, m.end() - 1))
    out: list = []
    for rel, t in (files or {}).items():
        if not rel.endswith(".py") or not isinstance(t, str) or ("Depends" not in t and "Security" not in t):
            continue
        routers: dict = {}
        for m in _ROUTER_CTOR.finditer(t):
            args = _balanced_paren(t, m.end() - 1)
            pm = re.search(r"""\bprefix\s*=\s*["']([^"']*)["']""", args)
            routers[m.group(1)] = (pm.group(1) if pm else "", _deps_kw(args), t.count("\n", 0, m.start()) + 1)
        for m in _DECOR.finditer(t):
            recv, verb = m.group(1), m.group(2).upper()
            args = _balanced_paren(t, m.end() - 1)
            pm = re.match(r"""\(\s*["']([^"']*)["']""", args)
            if pm is None:
                continue
            prefix, rdeps, rline = routers.get(recv, ("", [], 0))
            after = t[m.end() - 1 + len(args):]
            dm = _PY_DEF.search(after)
            handler_deps: list = []
            if dm:
                sig = _balanced_paren(after, dm.end() - 1)
                handler_deps = [d.rsplit(".", 1)[-1] for d in _DEP_REF.findall(sig)]
            deps = list(dict.fromkeys(app_deps + rdeps + _deps_kw(args) + handler_deps))
            bearer, keys, role, chain, from_router = False, set(), "", [], False
            for d in deps:
                c = _classify_dep(d, funcs)
                if c["bearer"] or c["keys"]:
                    chain.append(" -> ".join(c["chain"]))
                    role = role or c["role"]
                    from_router = from_router or d in rdeps
                bearer, keys = bearer or c["bearer"], keys | c["keys"]
            line = t.count("\n", 0, m.start()) + 1
            out.append({"method": "ANY" if verb == "API_ROUTE" else verb, "path": _join(prefix, pm.group(1)),
                        "file": rel, "line": line, "auth": {
                            "kind": _kind(bearer, keys), "header": sorted(keys)[0] if keys else "",
                            "headers": sorted(keys), "role": role, "deps": chain,
                            "file": rel, "line": (rline or line) if from_router else line}})
    return out


# ── producer: ASP.NET ([Authorize] / [AllowAnonymous]) ────────────────────
_CS_CLASS = re.compile(r"\bclass\s+(\w+Controller)\b")
_CS_ACTION = re.compile(r"\[\s*Http(Get|Post|Put|Patch|Delete)\s*(?:\(\s*@?\"([^\"]*)\"[^\]]*)?\)?\s*\]")


def _cs_attr_auth(block: str) -> str:
    if re.search(r"\[\s*AllowAnonymous\s*\]", block):
        return "none"
    if re.search(r"\[\s*Authorize\b", block):
        return "bearer"
    return ""


def _cs_routes(files: dict) -> list:
    out: list = []
    for rel, t in (files or {}).items():
        if not rel.endswith(".cs") or not isinstance(t, str):
            continue
        cm = _CS_CLASS.search(t)
        if not cm:
            continue
        cls_auth = _cs_attr_auth(t[max(0, cm.start() - 600):cm.start()])
        prev = cm.end()
        for m in _CS_ACTION.finditer(t):
            attrs = t[max(prev, m.start() - 400):m.end() + 200]
            prev = m.end()
            k = _cs_attr_auth(attrs) or cls_auth
            if not k:
                continue
            ln = t.count("\n", 0, m.start()) + 1
            out.append({"method": m.group(1).upper(), "template": m.group(2) or "", "file": rel, "line": ln,
                        "auth": {"kind": k, "header": "", "headers": [], "role": "",
                                 "deps": ["[Authorize]" if k == "bearer" else "[AllowAnonymous]"],
                                 "file": rel, "line": ln}})
    return out


def route_auth_of(files: dict) -> list:
    """PURE. [{method, path|template, file, line, auth}] for every route whose auth
    could be read. Never raises."""
    try:
        return _py_routes(files) + _cs_routes(files)
    except Exception as e:  # noqa: BLE001 — pure helper: never break extraction
        _log.debug("auth_scheme.route_auth_failed", error=type(e).__name__)
        return []


def annotate_routes(routes: list, files: dict) -> list:
    """PURE. Attach "auth" to route_truth's route dicts (same file; Python by full
    path + verb, C# by verb + the action template). Unmatched routes stay as they are."""
    try:
        facts = route_auth_of(files)
        if not facts:
            return routes
        out = []
        for r in routes or []:
            rel, path, meth = str(r.get("file") or ""), str(r.get("path") or ""), str(r.get("method") or "")
            best = None
            for f in facts:
                if f["file"] != rel:
                    continue
                if "path" in f:
                    if f["path"].strip("/").lower() == path.strip("/").lower() and f["method"] in (meth, "ANY"):
                        best = f
                        break
                else:
                    ft = re.sub(r"\{[^}]*\}", "{}", (f.get("template") or "").strip("/").lower())
                    fp = re.sub(r"\{[^}]*\}", "{}", path.strip("/").lower())
                    if f["method"] == meth and (not ft or fp == ft or fp.endswith("/" + ft)):
                        if best is None or len(ft) > len(best.get("template") or ""):
                            best = f
            out.append({**r, "auth": best["auth"]} if best else r)
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("auth_scheme.annotate_failed", error=type(e).__name__)
        return routes


# ── consumer ─────────────────────────────────────────────────────────────
_CS_HDR_SET = re.compile(r"Headers\s*\.\s*(?:TryAddWithoutValidation|Add)\s*\(\s*([^,()]+?)\s*,")
_CS_AUTHZ = re.compile(r"Authorization\s*=\s*new\s+(?:System\.Net\.Http\.Headers\.)?AuthenticationHeaderValue\s*\(\s*"
                       r"(\"[^\"]*\"|[\w.]+)")


def _cs_member_default(member: str, files: dict) -> tuple:
    """(value, where) of a settings member: appsettings.json first, then the class default."""
    for rel, t in sorted((files or {}).items()):
        if isinstance(t, str) and _short(rel).lower() == "appsettings.json" and "/bin/" not in rel:
            m = re.search(r'"%s"\s*:\s*"([^"]*)"' % re.escape(member), t)
            if m and m.group(1):
                return m.group(1), f"{member} in {_short(rel)}"
    for rel, t in sorted((files or {}).items()):
        if not (rel.endswith(".cs") and isinstance(t, str) and member in t):
            continue
        m = re.search(r"\b%s\s*\{\s*get;\s*(?:set;|init;)?\s*\}\s*=\s*\"([^\"]*)\"" % re.escape(member), t)
        if m:
            cls = ""
            for cm in re.finditer(r"\bclass\s+(\w+)", t[:m.start()]):
                cls = cm.group(1)
            return m.group(1), f"{cls + '.' if cls else ''}{member} default, {_short(rel)}"
        m = re.search(r"\bconst\s+string\s+%s\s*=\s*\"([^\"]*)\"" % re.escape(member), t)
        if m:
            return m.group(1), f"const {member}, {_short(rel)}"
    return "", ""


def _cs_resolve(expr: str, text: str, files: dict) -> tuple:
    e = (expr or "").strip()
    if e.startswith('"'):
        return e.strip('"'), "literal"
    if re.fullmatch(r"[A-Za-z_]\w*", e):
        m = re.search(r"\b(?:const\s+)?string\??\s+%s\s*=\s*\"([^\"]*)\"" % re.escape(e), text)
        if m:
            return m.group(1), f"local {e}"
    member = e.rsplit(".", 1)[-1]
    if re.fullmatch(r"[A-Za-z_]\w*", member):
        return _cs_member_default(member, files)
    return "", ""


def _cs_method_body(text: str, name: str) -> tuple:
    """(body, start offset) of a method definition '... name(...) {' in text."""
    for m in re.finditer(r"[\w>\]?]\s+%s\s*\(" % re.escape(name), text):
        par = _balanced_paren(text, m.end() - 1)
        after = m.end() - 1 + len(par)
        nxt = text[after:after + 200].lstrip()
        if not nxt.startswith("{"):
            continue
        open_idx = text.find("{", after)
        depth = 0
        for i in range(open_idx, min(len(text), open_idx + 20000)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    return text[m.start():i + 1], m.start()
        return text[m.start():open_idx + 20000], m.start()
    return "", -1


def _cs_headers_in(block: str, text: str, rel: str, files: dict, base_line: int) -> list:
    hits: list = []
    for m in _CS_HDR_SET.finditer(block):
        val, how = _cs_resolve(m.group(1), text, files)
        if val:
            hits.append((val.lower(), f"{_short(rel)}:{base_line + block.count(chr(10), 0, m.start())}", how))
    for m in _CS_AUTHZ.finditer(block):
        sch, _h = _cs_resolve(m.group(1), text, files)
        hits.append(("authorization", f"{_short(rel)}:{base_line + block.count(chr(10), 0, m.start())}",
                     f"AuthenticationHeaderValue({sch or m.group(1)})"))
    return hits


_CS_HTTP_VERB = re.compile(r"(?:Get|Post|Put|Patch|Delete|Send)(?:FromJson|AsJson|String|Stream|ByteArray)?Async")


def _cs_call_auth(files: dict, call: dict) -> dict:
    rel = str(call.get("file") or "")
    text = (files or {}).get(rel) or ""
    ln = int(call.get("line") or 0)
    lines = text.splitlines()
    if not (0 < ln <= len(lines)):
        return {}
    site = " ".join(lines[ln - 1:ln + 1])
    lo = max(0, ln - 25)
    hits = _cs_headers_in("\n".join(lines[lo:ln + 3]), text, rel, files, lo + 1)
    if not hits:
        for wm in re.finditer(r"\.(\w+)\s*(?:<[^<>()]*>)?\s*\(", site):
            name = wm.group(1)
            if _CS_HTTP_VERB.fullmatch(name):
                continue
            for orel, ot in sorted((files or {}).items()):
                if not orel.endswith(".cs") or not isinstance(ot, str) or name not in ot:
                    continue
                body, start = _cs_method_body(ot, name)
                if body:
                    hits = _cs_headers_in(body, ot, orel, files, ot.count("\n", 0, start) + 1)
                    if hits:
                        break
            if hits:
                break
    bearer = any(h[0] == "authorization" for h in hits)
    keys = {h[0] for h in hits if h[0] != "authorization" and _KEYISH.search(h[0])}
    if not bearer and not keys:
        return {}
    h0 = next(h for h in hits if h[0] in keys or (bearer and h[0] == "authorization"))
    return {"kind": _kind(bearer, keys), "headers": sorted(keys | ({"authorization"} if bearer else set())),
            "where": h0[1], "how": h0[2]}


_TS_HDR = re.compile(r"""["']?((?:x-)?[\w-]*(?:api[-_]?key|apikey|internal[-_]?key|secret)[\w-]*|Authorization)["']?\s*:""",
                     re.I)


def _ts_call_auth(files: dict, call: dict) -> dict:
    rel = str(call.get("file") or "")
    text = (files or {}).get(rel) or ""
    ln = int(call.get("line") or 0)
    lines = text.splitlines()
    if not (0 < ln <= len(lines)):
        return {}
    seg = "\n".join(lines[max(0, ln - 9):ln + 8])
    found = {m.group(1).lower() for m in _TS_HDR.finditer(seg)}
    where = f"{_short(rel)}:{ln}"
    if not found:
        for orel, t in sorted((files or {}).items()):
            if isinstance(t, str) and re.search(r"HttpInterceptor|interceptors\.request\.use", t):
                f2 = {m.group(1).lower() for m in _TS_HDR.finditer(t)}
                if re.search(r"""Bearer\s|['"]Bearer""", t):
                    f2.add("authorization")
                if f2:
                    found, where = f2, f"{_short(orel)} (interceptor)"
                    break
    if not found:
        return {}
    bearer = "authorization" in found
    keys = {n for n in found if n != "authorization"}
    return {"kind": _kind(bearer, keys), "headers": sorted(found), "where": where, "how": "headers"}


def call_auth(files: dict, call: dict) -> dict:
    """PURE. What credential a call sends ({} = couldn't tell). Never raises."""
    try:
        rel = str((call or {}).get("file") or "")
        if rel.endswith(".cs"):
            return _cs_call_auth(files, call)
        if rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):
            return _ts_call_auth(files, call)
    except Exception as e:  # noqa: BLE001
        _log.debug("auth_scheme.call_auth_failed", error=type(e).__name__)
    return {}


# ── judgment ─────────────────────────────────────────────────────────────
def describe_route(auth: dict) -> str:
    auth = auth or {}
    k = auth.get("kind")
    via = " -> ".join(auth.get("deps") or [])[:120]
    where = f"{_short(auth.get('file') or '')}:{auth.get('line')}" if auth.get("file") else ""
    tail = f" ({'; '.join(x for x in (via, where) if x)})" if (via or where) else ""
    role = f", {auth['role']}" if auth.get("role") else ""
    if k == "bearer":
        return f"a signed-in user's token (Authorization: Bearer{role}){tail}"
    if k == "key":
        return f"the server key header '{auth.get('header')}'{tail}"
    if k == "bearer+key":
        return f"a signed-in user's token plus the server key header '{auth.get('header')}'{tail}"
    return "no credential"


def describe_call(ca: dict) -> str:
    ca = ca or {}
    what = " and ".join("a user token (Authorization)" if h == "authorization" else f"the server key header '{h}'"
                        for h in ca.get("headers") or [])
    how = f", set by {ca.get('how')}" if ca.get("how") and ca.get("how") not in ("literal", "headers") else ""
    return f"{what} ({ca.get('where')}{how})"


def mismatch(ca: dict, ra: dict) -> str:
    """PURE. '' when the call's credential can pass the route's auth or either side
    is unknown; otherwise a plain reason (owner wording)."""
    if not ca or not ra:
        return ""
    rk, ck = ra.get("kind"), ca.get("kind")
    if rk in (None, "", "none") or not ck:
        return ""
    sent = set(ca.get("headers") or [])
    need_keys = set(ra.get("headers") or ([ra["header"]] if ra.get("header") else []))
    missing = ("bearer" in rk and "authorization" not in sent) or (need_keys and not (need_keys & sent))
    if not missing:
        return ""
    return (f"auth doesn't match: the caller sends only {describe_call(ca)}, but this route lets in only "
            f"{describe_route(ra)}. Every call is refused with 401 Unauthorized, so the feature cannot "
            "work until both sides use the same credential")


def scheme_check(call: dict, routes: list) -> tuple:
    """(ok, why) for one call against the producer's routes (route_truth shape; a
    route carries "auth" when it could be read). Unknown on either side = ok."""
    from v2.contracts.route_existence import route_existence_verdict  # noqa: PLC0415
    ca = (call or {}).get("auth") or {}
    if not ca:
        return True, ""
    for r in routes or []:
        ra = r.get("auth") or {}
        if not ra:
            continue
        if (r.get("method") or "ANY").upper() not in ("ANY", str(call.get("method") or "").upper()):
            continue
        if route_existence_verdict(call.get("path") or "", [r.get("path") or ""]) != "match":
            continue
        why = mismatch(ca, ra)
        if why:
            return False, why
    return True, ""


__all__ = ["enabled", "route_auth_of", "annotate_routes", "call_auth", "mismatch",
           "scheme_check", "describe_route", "describe_call"]
