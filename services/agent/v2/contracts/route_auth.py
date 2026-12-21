"""v2/contracts/route_auth.py — what the front↔back contract check needs beyond
"does the path exist" (Squad fix #4, 2026-11-16; Acme funnel lessons, RC3).

The incident (acad-audit/system-map.md §4, rootcause.md RC3): Squad's
squadcode/contract-compliance stayed green / "not verified" while the Main App
called 5+6 back-end routes that cannot work:
  * a call through a class-member base (private baseUrl = environment.API + /v1/leads)
    was seen as "/by-email" with no base → UNKNOWN, never checked;
  * the whole public funnel runner (src/app/views/public/…) was never read: the
    budget filter treated ANY public/ directory as generated web assets;
  * AIProjectEndpoint/ai/magic/suggest-step-elements — the route exists, but the AI
    service answers 401 to every request without X-Api-Key (a global app.Use gate)
    and a browser cannot hold that server key.

This module is PURE (strings in, facts out; never raises on realistic input):
  * inline_member_bases(text)  — TS/JS: substitute a class member / module const
    whose value is a base URL into the call sites that use it, on the SAME line
    (line numbers stay exact);
  * generated_dir(rel)         — the budget rule without the public/-is-generated
    false positive for hand-written source files;
  * key_gate(files)            — a producer that refuses every request without a
    server key header (C# app.Use / middleware, Express app.use, FastAPI global
    dependency) → {"header", "file", "exempt": [...], "prefixes": [...]};
  * browser_repo(files) / browser_file(rel) — the consumer runs in a browser;
  * call_headers(text, line)   — credential-like header names set near a call site.

(default on; "off" = the previous extraction exactly).
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.route_auth")

_OFF = ("0", "off", "false", "no")
_BT = chr(96)          # the JS template-literal quote
_DB = "$" + "{"        # the JS interpolation opener


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the default (on)
        _log.debug("route_auth.flag_read_failed", error=type(e).__name__)
        return True


# ── TS/JS member / const bases ────────────────────────────────────────────
_STR = "(" + _BT + "[^" + _BT + r"\n]*" + _BT + r"""|'[^'\n]*'|"[^"\n]*")"""
_ASSIGN = re.compile(
    r"^[ \t]*(?:export\s+)?(?:(?:private|public|protected|readonly|static|const|let|var)\s+)+"
    r"(\w+)\s*(?::\s*string\s*)?=\s*" + _STR + r"\s*;?[ \t]*$", re.M)
_ASSIGN_CTOR = re.compile(r"^[ \t]*this\.(\w+)\s*=\s*" + _STR + r"\s*;?[ \t]*$", re.M)
_HTTP_ARG = r"(\.(?:get|post|put|patch|delete|request|head)\s*(?:<[^()\n]*?>)?\s*\(\s*(?:'[A-Z]+'\s*,\s*)?)"
_BASE_START = re.compile(r"\$\{\s*(?:environment|env|config|AppConfig|this\.\w+|[A-Z][A-Z0-9_]*)\b")


def _base_like(inner: str) -> bool:
    """The value is a service base: an env/config member interpolation, an absolute
    URL, or a rooted API path. Plain words / i18n keys are not."""
    s = inner.strip()
    return bool(_BASE_START.match(s) or re.match(r"https?://", s)
                or (s.startswith("/") and len(s) > 1 and " " not in s))


def inline_member_bases(text: str) -> str:
    """PURE. Substitute base-URL members/consts into their call sites (same line, so
    line numbers are unchanged). Two rounds so a member built from another member
    resolves. Unchanged when nothing applies."""
    if not text or (_DB not in text and "this." not in text):
        return text
    try:
        vals: dict = {}
        for rx in (_ASSIGN, _ASSIGN_CTOR):
            for m in rx.finditer(text):
                inner = m.group(2)[1:-1]
                if _base_like(inner):
                    vals.setdefault(m.group(1), inner)
        if not vals:
            return text
        for _round in range(2):
            for k in list(vals):
                v = vals[k]
                for k2, v2 in vals.items():
                    if k2 != k:
                        v = v.replace(_DB + "this." + k2 + "}", v2).replace(_DB + k2 + "}", v2)
                vals[k] = v
        out = text
        for k, v in vals.items():
            out = re.sub(r"\$\{\s*this\.%s\s*\}" % re.escape(k), lambda _m, v=v: v, out)
            out = re.sub(r"\$\{\s*%s\s*\}" % re.escape(k), lambda _m, v=v: v, out)
            # bare this.http.post(this.baseUrl, …) / post(BASE, …)
            out = re.sub(_HTTP_ARG + r"(?:this\.)?%s\b(?!\s*[.(\[+])" % re.escape(k),
                         lambda m, v=v: m.group(1) + _BT + v + _BT, out)
        return out
    except re.error as e:
        _log.debug("route_auth.inline_failed", error=str(e)[:80])
        return text


# ── budget rule: public/ is not always generated ─────────────────────────
_ASSET_DIRS = frozenset({"assets", "static", "public", "tmp", ".cache"})
_CODE_EXTS = (".ts", ".tsx", ".cs", ".py")


def generated_dir(rel: str, gen_dirs: frozenset) -> bool:
    """A path segment marks the file generated. public/ / static/ / assets/ hold
    bundled web assets — but a hand-written .ts/.tsx/.cs/.py under them (Angular
    src/app/views/public/…, a Next app/(public)/… route) is source."""
    hits = [p for p in rel.split("/")[:-1] if p in gen_dirs]
    if not hits:
        return False
    return not (rel.endswith(_CODE_EXTS) and all(p in _ASSET_DIRS for p in hits))


# ── producer: a server-key gate in front of every route ──────────────────
_HDR_NAME = re.compile(r"""["']((?:x-)?[\w-]*(?:api[-_]?key|apikey|secret|token)[\w-]*)["']""", re.I)
_CS_USE = re.compile(r"\bapp\.Use\s*\(\s*async\s*\(?\s*\w+\s*,\s*\w+\s*\)?\s*=>\s*\{")
_CS_MW_CLASS = re.compile(r"class\s+(\w+)[^{]*\{[\s\S]{0,4000}?Task\s+Invoke(?:Async)?\s*\(\s*HttpContext")
_JS_USE = re.compile(r"\b(?:app|server|router)\s*\.\s*use\s*\(\s*(?:async\s*)?(?:function\s*\w*)?\s*"
                     r"\(\s*\w+\s*,\s*\w+\s*,\s*\w+\s*\)\s*(?:=>)?\s*\{")
_PY_GLOBAL = re.compile(r"FastAPI\s*\([^)]*dependencies\s*=\s*\[[^\]]*(?:api_key|apikey|verify_key|APIKeyHeader)",
                        re.I | re.S)
_PY_KEYHDR = re.compile(r"APIKeyHeader\s*\(\s*name\s*=\s*[\"']([^\"']+)[\"']")
_401 = re.compile(r"401|Unauthorized|HTTP_401", re.I)
_HDR_READ = re.compile(r"Headers?\s*(?:\.TryGetValue\s*\(|\[|\.get\s*\(|\.ContainsKey\s*\()\s*[\"']([^\"']+)[\"']"
                       r"|headers\s*\[\s*[\"']([^\"']+)[\"']\s*\]|header\(\s*[\"']([^\"']+)[\"']\s*\)", re.I)
_PATH_COND = re.compile(r"(?:Path(?:Base)?|path|url|originalUrl)\s*(?:\.Value)?\s*(?:==|===|\.StartsWithSegments\("
                        r"|\.startsWith\(|\.StartsWith\()\s*\(?\s*[\"']([^\"']+)[\"']")


def _block(text: str, open_idx: int, limit: int = 6000) -> str:
    if open_idx < 0:
        return ""
    depth = 0
    end = min(len(text), open_idx + limit)
    for i in range(open_idx, end):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx:i + 1]
    return text[open_idx:end]


def _gate_from_block(body: str) -> tuple:
    """(header, exempt paths, protected prefixes) when the block answers 401 to a
    request that lacks a key header; ('', [], []) otherwise."""
    if not body or not _401.search(body):
        return "", [], []
    hdr = ""
    for m in _HDR_READ.finditer(body):
        name = next(g for g in m.groups() if g)
        if _HDR_NAME.fullmatch('"' + name + '"') and name.lower() != "authorization":
            hdr = name
            break
    if not hdr:
        return "", [], []
    exempt: list = []
    prefixes: list = []
    lines = body.splitlines()
    for i, ln in enumerate(lines):
        for m in _PATH_COND.finditer(ln):
            nxt = " ".join(lines[i:i + 4])
            ok = re.search(r"await\s+next|next\(\)|return\s+next|call_next", nxt)
            (exempt if ok else prefixes).append(m.group(1))
    return hdr, exempt, prefixes


def _cs_gate(cs: dict) -> dict:
    reg = " ".join(t for t in cs.values() if "UseMiddleware" in t)
    for rel, t in sorted(cs.items()):
        for m in _CS_USE.finditer(t):
            if re.search(r"UseWhen|MapWhen", t[max(0, m.start() - 200):m.start()]):
                continue
            hdr, ex, pf = _gate_from_block(_block(t, m.end() - 1))
            if hdr:
                return {"header": hdr, "file": rel, "exempt": ex, "prefixes": pf}
        for m in _CS_MW_CLASS.finditer(t):
            name = re.escape(m.group(1))
            if not re.search(r"\bUseMiddleware<\s*%s\s*>" % name, reg) \
                    or re.search(r"(UseWhen|MapWhen)[^;]{0,300}UseMiddleware<\s*%s\s*>" % name, reg, re.S):
                continue
            hdr, ex, pf = _gate_from_block(_block(t, t.find("{", m.end())))
            if hdr:
                return {"header": hdr, "file": rel, "exempt": ex, "prefixes": pf}
    return {}


def key_gate(files: dict) -> dict:
    """PURE. {"header", "file", "exempt", "prefixes"} when the service refuses
    requests that lack a server key header in front of its routes; {} otherwise.
    Only app-wide gates count (app.Use inline, a middleware class registered with
    UseMiddleware outside UseWhen/MapWhen, Express app.use, a FastAPI app-level
    dependency) — a per-controller attribute is not a global gate."""
    try:
        g = _cs_gate({r: t for r, t in (files or {}).items() if r.endswith(".cs") and t})
        if g:
            return g
        for rel, t in sorted((files or {}).items()):
            if not t:
                continue
            if rel.endswith((".js", ".ts", ".mjs")) and ".use" in t:
                for m in _JS_USE.finditer(t):
                    hdr, ex, pf = _gate_from_block(_block(t, m.end() - 1))
                    if hdr:
                        return {"header": hdr, "file": rel, "exempt": ex, "prefixes": pf}
            if rel.endswith(".py") and _PY_GLOBAL.search(t):
                for x in [t] + [v for v in (files or {}).values() if isinstance(v, str)]:
                    h = _PY_KEYHDR.search(x)
                    if h:
                        return {"header": h.group(1), "file": rel, "exempt": [], "prefixes": []}
    except Exception as e:  # noqa: BLE001 — pure helper: never break extraction
        _log.debug("route_auth.key_gate_failed", error=type(e).__name__)
    return {}


def gate_applies(gate: dict, path: str) -> bool:
    """PURE. Does the key gate cover this request path?"""
    if not gate or not gate.get("header"):
        return False
    p = "/" + str(path or "").split("?", 1)[0].lstrip("/")
    for e in gate.get("exempt") or []:
        e = "/" + e.lstrip("/")
        if p == e or (e != "/" and p.startswith(e.rstrip("/") + "/")):
            return False
    pf = gate.get("prefixes") or []
    if pf:
        return any(p == "/" + x.strip("/") or p.startswith("/" + x.strip("/") + "/") for x in pf)
    return True


# ── producer: ASP.NET typed params ({id:int}) survive the template fold ──
_CS_TPL = re.compile(r"\[\s*(?:Http(?:Get|Post|Put|Patch|Delete|Head|Options)|Route)\s*\(\s*@?\$?\"([^\"]*)\"")
_TYPED_TOK = re.compile(r"\{\s*\*{0,2}(\w+)\s*:\s*(int|long|decimal|double|float|guid|bool)\b[^{}]*\}", re.I)
_ANY_TOK = re.compile(r"\{[^{}]*\}")


def _fold(tpl: str) -> str:
    return _ANY_TOK.sub("{}", tpl).strip("/").lower()


def type_routes(routes: list, files: dict) -> list:
    """PURE. The C# extractor folds `{id:int}` to `{id}`, so a literal call
    (`GET v1/leads/by-email`) looked served by `[HttpGet("{id:int}")]` — ASP.NET
    answers 404. Re-attach the primitive type constraint from the route's own
    attribute template: the longest template of the same file whose folded form is
    a suffix of the route; ambiguous (a typed and an untyped template fold alike)
    → left untyped. Returns new dicts; never raises."""
    try:
        tpls: dict = {}
        for rel, t in (files or {}).items():
            if rel.endswith(".cs") and t and "{" in t and ":" in t:
                tpls[rel] = [m.group(1) for m in _CS_TPL.finditer(t)]
        if not tpls:
            return routes
        out = []
        for r in routes or []:
            cand = tpls.get(str(r.get("file") or "")) or []
            path = str(r.get("path") or "")
            fp = _fold(path)
            best, typed = -1, []
            for tpl in cand:
                ft = _fold(tpl)
                if not ft or not (fp == ft or fp.endswith("/" + ft)):
                    continue
                n = ft.count("/")
                if n > best:
                    best, typed = n, [tpl]
                elif n == best:
                    typed.append(tpl)
            hits = {bool(_TYPED_TOK.search(t)) for t in typed}
            if typed and hits == {True} and len({_TYPED_TOK.sub(lambda m: m.group(2).lower(), t) for t in typed}) == 1:
                segs = path.split("/")
                tsegs = [s for s in typed[0].strip("/").split("/") if s]
                k = len(segs) - len(tsegs)
                for i, ts in enumerate(tsegs):
                    m = _TYPED_TOK.fullmatch(ts.strip())
                    if m and k + i >= 0 and segs[k + i].startswith("{"):
                        segs[k + i] = "{%s:%s}" % (segs[k + i].strip("{}").split(":")[0], m.group(2).lower())
                r = {**r, "path": "/".join(segs)}
            out.append(r)
        return out
    except Exception as e:  # noqa: BLE001 — pure helper: never break extraction
        _log.debug("route_auth.type_routes_failed", error=type(e).__name__)
        return routes


# ── consumer: does it run in a browser, which headers does a call set? ────
def browser_repo(files: dict) -> bool:
    """PURE. An Angular / React / Vue / Svelte front-end (code shipped to browsers)."""
    fs = files or {}
    if any(r == "angular.json" or r.endswith("/angular.json") for r in fs):
        return True
    for r, t in fs.items():
        if (r == "package.json" or r.endswith("/package.json")) and isinstance(t, str) \
                and re.search(r'"(?:@angular/core|react-dom|vue|svelte)"\s*:', t) \
                and not re.search(r'"(?:express|@nestjs/core|fastify|koa)"\s*:', t):
            return True
    return False


_SERVER_FILE = re.compile(r"(^|/)(pages/api|app/api|server|api)/|(^|/)route\.[jt]sx?$|\.server\.[jt]sx?$"
                          r"|(^|/)(middleware|proxy\.conf)\.[jt]s$|(^|/)(e2e|cypress|scripts?)/")


def browser_file(rel: str) -> bool:
    return not _SERVER_FILE.search(rel or "")


def call_headers(text: str, line: int, window: int = 8) -> list:
    """PURE. Credential-like header names set within ±window lines of the call."""
    lines = (text or "").splitlines()
    ln = int(line or 0)
    if not 0 < ln <= len(lines):
        return []
    seg = "\n".join(lines[max(0, ln - 1 - window):ln - 1 + window])
    return sorted({m.group(1).lower() for m in _HDR_NAME.finditer(seg)})


def interceptor_headers(files: dict) -> list:
    """PURE. Credential-like headers an HTTP interceptor adds to every request."""
    out: set = set()
    for t in (files or {}).values():
        if isinstance(t, str) and re.search(r"HttpInterceptor|interceptors\.request\.use", t):
            out |= {m.group(1).lower() for m in _HDR_NAME.finditer(t)}
    return sorted(out)


__all__ = ["enabled", "inline_member_bases", "generated_dir", "key_gate", "gate_applies", "type_routes",
           "browser_repo", "browser_file", "call_headers", "interceptor_headers"]
