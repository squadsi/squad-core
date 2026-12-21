"""v2/contracts/route_targets.py — WHICH service a consumer HTTP call goes to
(route-truth target resolver, 2026-11-01, Acme contract-compliance "unknown").

route_truth bound a consumer FILE to a producer only by path overlap ("the
sibling that serves most of its paths"). Real clients rarely say where they go
in the path — the BASE does:

  .NET   services.AddHttpClient(AiClient.HttpClientName, (sp, c) => {
             var baseUrl = cfg["AiService:BaseUrl"]; c.BaseAddress = new Uri(baseUrl); });
         class AiClient { ... _factory.CreateClient(HttpClientName) ...
                          Post<TReq, TRes>("ai/funnel/generate", ...) }      (wrapper helper)
         services.AddHttpClient<IDyte, DyteService>(c => c.BaseAddress = new Uri(opts.BaseUrl))
         $"{_opts.Value.BaseUrl}/x" with IOptions<T> + Configure<T>(GetSection("S"))
         appsettings.json  { "AiService": { "BaseUrl": "https://ai.acme.com" } }
  Angular this.http.get(`${environment.aiUrl}/x`) + environments/environment.prod.ts

PURE string work over {relpath: text}; never raises:

  * config_urls(files)       -> {"aiservice:baseurl": url}   appsettings*.json (Production >
                                base > Staging > others > Development/Local), .env, compose
                                (ASP.NET 'A__B' = 'A:B')
  * env_members(files)       -> {"aiurl": url}               Angular/Vite environment*.ts
  * cs_world(files)          -> consts, option sections, AddHttpClient registrations
  * cs_file_base(rel, text, world)  -> the client base of one C# consumer file
  * cs_head_base(head, text, world) -> the base of an interpolated head '{_opts.BaseUrl}'
  * ts_line_base(line, text, envm)  -> the base of one TS call line
  * wrapper_helpers(text)    -> {"Post": ("POST", 0)}        helper(verb fixed, path param)

A base is {"url": "https://h/p"?, "key": "AiService:BaseUrl"?, "how": "..."}.
Binding a base to a sibling project happens in route_truth.judge (service_bind).
"""
from __future__ import annotations

import json
import re

from observability.logging import get_logger

_log = get_logger("squadcode.route_targets")

_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)


def is_config_file(rel: str) -> bool:
    base = (rel or "").rsplit("/", 1)[-1].lower()
    return bool(re.fullmatch(r"appsettings(\.[\w-]+)?\.json", base)
                or base == ".env" or base.startswith(".env.")
                or re.fullmatch(r"docker-compose(\.[\w-]+)?\.ya?ml", base))


def _rank(rel: str) -> int:
    low = (rel or "").lower()
    if re.search(r"\.(prod|production)\b", low):
        return 0
    base = low.rsplit("/", 1)[-1]
    if base in ("appsettings.json", ".env", "docker-compose.yml", "docker-compose.yaml",
                "environment.ts"):
        return 1
    if "staging" in low:
        return 2
    if re.search(r"(develop|\.dev\b|local|test)", low):
        return 4
    return 3


def _strip_json(t: str) -> str:
    t = re.sub(r"(?m)^\s*//.*$", "", t or "")
    t = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", t)


def _flatten(obj, prefix: str, out: dict) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, f"{prefix}:{k}" if prefix else str(k), out)
    elif isinstance(obj, str) and _URL.match(obj.strip()):
        out[prefix.lower()] = obj.strip()


def config_urls(files: dict) -> dict:
    """{config key (lower, ':'-joined): URL} — the best-ranked file wins."""
    best: dict = {}
    for rel, text in (files or {}).items():
        if not is_config_file(rel) or not text:
            continue
        r = _rank(rel)
        found: dict = {}
        try:
            if rel.lower().endswith(".json"):
                try:
                    _flatten(json.loads(_strip_json(text)), "", found)
                except ValueError as e:
                    _log.debug("route_targets.json_relaxed", file=rel[-80:], error=type(e).__name__)
                    for m in re.finditer(r'"([\w.-]+)"\s*:\s*"([a-z][a-z0-9+.-]*://[^"]+)"', text, re.I):
                        found.setdefault(m.group(1).lower(), m.group(2))
            else:
                for m in re.finditer(r"(?m)^[ \t-]*(?:export[ \t]+)?([A-Za-z_][\w.:]*)[ \t]*[=:][ \t]*"
                                     r"[\"']?([a-z][a-z0-9+.-]*://[^\s\"']+)", text, re.I):
                    found.setdefault(m.group(1).replace("__", ":").lower(), m.group(2))
        except Exception as e:  # noqa: BLE001
            _log.debug("route_targets.config_parse_failed", file=rel[-80:], error=type(e).__name__)
            continue
        for k, v in found.items():
            if k not in best or r < best[k][0]:
                best[k] = (r, v)
    return {k: v for k, (_r, v) in best.items()}


def config_lookup(cfg: dict, key: str) -> str:
    """URL of a config key; also accepts the leaf alone when it is unique."""
    k = (key or "").strip().lower()
    if not k:
        return ""
    if k in (cfg or {}):
        return cfg[k]
    leaf = [v for kk, v in (cfg or {}).items() if kk.endswith(":" + k)]
    return leaf[0] if len(set(leaf)) == 1 else ""


def env_members(files: dict) -> dict:
    """{member (lower): URL} from front-end environment*.ts files."""
    best: dict = {}
    for rel, text in (files or {}).items():
        base = rel.rsplit("/", 1)[-1].lower()
        if not re.fullmatch(r"environment(\.[\w-]+)?\.ts", base) or not text:
            continue
        r = _rank(rel)
        for m in re.finditer(r"""\b([A-Za-z_$][\w$]*)\s*:\s*['"`]([a-z][a-z0-9+.-]*://[^'"`\s]+)""", text, re.I):
            k = m.group(1).lower()
            if k not in best or r < best[k][0]:
                best[k] = (r, m.group(2))
    return {k: v for k, (_r, v) in best.items()}


# ── C# ───────────────────────────────────────────────────────────────────

_CLASS = re.compile(r"\b(?:class|record|struct|interface)\s+([A-Za-z_]\w*)")
_CONST = re.compile(r"\b(?:const|static\s+readonly|static)\s+string\??\s+(\w+)\s*"
                    r"(?:\{\s*get;\s*(?:(?:private\s+)?set;\s*)?\}\s*)?=\s*@?\"([^\"]*)\"\s*;")
# static string X = Configuration.GetSection("Links:Api").Value;  (a computed constant)
_CONST_EXPR = re.compile(r"\bstatic\s+(?:readonly\s+)?string\??\s+(\w+)\s*"
                         r"(?:\{\s*get;\s*(?:(?:private\s+)?set;\s*)?\}\s*)?=\s*(?!@?\")([^;]{1,300});")
_STR = re.compile(r'^\$?@?"((?:[^"\\]|\\.)*)"$')


def _short(name: str) -> str:
    """ACA.Services.AiClient.AiClient.HttpClientName -> AiClient.HttpClientName"""
    parts = [p for p in (name or "").strip().split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def _balanced(text: str, open_idx: int, limit: int = 4000) -> str:
    depth = 0
    end = min(len(text), open_idx + limit)
    for i in range(open_idx, end):
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
    return text[open_idx + 1:end]


def split_args(argtext: str) -> list:
    """Top-level comma split of an argument list (quotes and brackets respected)."""
    out, depth, cur, q = [], 0, [], ""
    s = argtext or ""
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            cur.append(c)
            if c == "\\" and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 2
                continue
            if c == q:
                q = ""
        elif c in "\"'`":
            q = c
            cur.append(c)
        elif c in "([{<":
            depth += 1
            cur.append(c)
        elif c in ")]}>":
            depth -= 1
            cur.append(c)
        elif c == "," and depth <= 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _cs_str_value(tok: str, consts: dict) -> str:
    tok = (tok or "").strip()
    m = _STR.match(tok)
    if m:
        return m.group(1)
    m = re.fullmatch(r"nameof\(\s*([\w.]+)\s*\)", tok)
    if m:
        return m.group(1).rsplit(".", 1)[-1]
    if re.fullmatch(r"[A-Za-z_][\w.]*", tok):
        return consts.get(tok) or consts.get(_short(tok)) or ""
    return ""


def _section_of(expr: str, consts: dict) -> str:
    m = re.search(r"GetSection\(\s*([^()]+?)\s*\)", expr or "") or \
        re.search(r"BindConfiguration\(\s*([^()]+?)\s*\)", expr or "")
    return _cs_str_value(m.group(1), consts) if m else ""


def cs_world(files: dict) -> dict:
    """Repo-wide C# knowledge: consts, option sections, HttpClient registrations."""
    consts: dict = {}
    sections: dict = {}
    exprs: dict = {}
    regs: list = []
    for rel, text in (files or {}).items():
        if not rel.endswith(".cs") or not text:
            continue
        classes = [(m.start(), m.group(1)) for m in _CLASS.finditer(text)]
        for m in _CONST.finditer(text):
            owner = ""
            for pos, name in classes:
                if pos < m.start():
                    owner = name
            consts.setdefault(m.group(1), m.group(2))
            if owner:
                consts[f"{owner}.{m.group(1)}"] = m.group(2)
                if m.group(1) == "SectionName":
                    sections.setdefault(owner, m.group(2))
        for m in _CONST_EXPR.finditer(text):
            owner = ""
            for pos, name in classes:
                if pos < m.start():
                    owner = name
            if owner:
                exprs[f"{owner}.{m.group(1)}"] = m.group(2).strip()
    for rel, text in (files or {}).items():
        if not rel.endswith(".cs") or not text:
            continue
        try:
            for m in re.finditer(r"(?:Configure|AddOptions)<\s*([\w.]+)\s*>\s*\(([^;]{0,300})", text):
                sec = _section_of(m.group(2), consts)
                if sec:
                    sections[m.group(1).rsplit(".", 1)[-1]] = sec
            if "AddHttpClient" not in text:
                continue
            for m in re.finditer(r"\bAddHttpClient\s*(?:<\s*([\w.]+)\s*(?:,\s*([\w.]+))?\s*>)?\s*\(", text):
                body = _balanced(text, m.end() - 1)
                pre = text[max(0, m.start() - 2500):m.start()]
                reg = {"file": rel, "types": [t.rsplit(".", 1)[-1] for t in (m.group(1), m.group(2)) if t],
                       "name": "", "base": None}
                args = split_args(body)
                if args and "=>" not in args[0]:
                    reg["name"] = _cs_str_value(args[0], consts)
                bm = re.search(r"BaseAddress\s*=\s*(?:new\s+(?:System\.)?Uri\s*\(\s*)?([^;]+?)\s*\)?\s*(?:;|$)",
                               body)
                if bm:
                    reg["base"] = _cs_expr_base(bm.group(1), body, pre, consts, sections, 0)
                regs.append(reg)
        except Exception as e:  # noqa: BLE001
            _log.debug("route_targets.world_failed", file=rel[-80:], error=type(e).__name__)
    consts["\x00exprs"] = exprs           # computed static strings (resolved lazily)
    return {"consts": consts, "sections": sections, "regs": regs}


_CFG_KEY = (
    re.compile(r"\[\s*\"([^\"]+)\"\s*\]"),                       # cfg["A:B"]
    re.compile(r"GetValue<\s*string\??\s*>\(\s*\"([^\"]+)\""),     # GetValue<string>("A:B")
    re.compile(r"GetConnectionString\(\s*\"([^\"]+)\""),
)


def _cs_expr_base(expr: str, body: str, pre: str, consts: dict, sections: dict, depth: int):
    """Base of a BaseAddress / URL-head expression -> {url?, key?, how} | None."""
    e = (expr or "").strip()
    fallback = ""
    fm = re.search(r"\?\?\s*@?\"([a-z][a-z0-9+.-]*://[^\"]+)\"", e, re.I)
    if fm:
        fallback = fm.group(1)                       # cfg["A"] ?? "https://..." -> default
    e = re.sub(r"\s*\?\?.*$", "", e).strip()        # cfg["A"] ?? "fallback" -> cfg["A"]
    if fallback:
        b = _cs_expr_base(e, body, pre, consts, sections, depth)
        if b and b.get("key") and not b.get("url"):
            return {**b, "default_url": fallback}
        return b or {"url": fallback, "how": "literal default"}
    e = re.sub(r"!$", "", e).strip()
    while e.endswith(")") and e.count(")") > e.count("("):
        e = e[:-1].strip()
    m = _STR.match(e)
    if m:
        v = m.group(1)
        if _URL.match(v):
            return {"url": v, "how": "literal base"}
        hm = re.match(r"^\{([^{}]+)\}", v)
        if hm and depth < 3:
            return _cs_expr_base(hm.group(1), body, pre, consts, sections, depth + 1)
        return None
    gm = re.search(r"GetSection\(\s*([^()]+?)\s*\)\s*(?:\[\s*\"([^\"]+)\"\s*\]|\.Value)", e)
    if gm:
        sec = _cs_str_value(gm.group(1), consts)
        key = f"{sec}:{gm.group(2)}" if gm.group(2) else sec
        if key:
            return {"key": key, "how": "config " + key}
    for rx in _CFG_KEY:
        km = rx.search(e)
        if km:
            return {"key": km.group(1), "how": "config " + km.group(1)}
    if not re.fullmatch(r"[A-Za-z_][\w.]*", e) or depth >= 3:
        return None
    v = consts.get(e) or consts.get(_short(e))
    if v and _URL.match(v):
        return {"url": v, "how": "const " + e}
    cx = (consts.get("\x00exprs") or {}).get(_short(e))
    if cx:
        b = _cs_expr_base(cx, body, pre, consts, sections, depth + 1)
        if b:
            return {**b, "how": f"{_short(e)} = {b.get('how')}"}
    root, _, rest = e.partition(".")
    member = rest.rsplit(".", 1)[-1] if rest else ""
    scope = (pre or "") + "\n" + (body or "")
    am = None
    for am in re.finditer(r"(?<![\w.])" + re.escape(root) + r"\s*=\s*(?![=>])([^;]+);", scope):
        pass
    if am is not None:
        rhs = am.group(1)
        if not member:
            return _cs_expr_base(rhs, body, pre, consts, sections, depth + 1)
        sec = _section_of(rhs, consts)
        tm = re.search(r"(?:IOptions(?:Monitor|Snapshot)?<\s*([\w.]+)\s*>|Get<\s*([\w.]+)\s*>)", rhs)
        t = (tm.group(1) or tm.group(2)).rsplit(".", 1)[-1] if tm else ""
        sec = sec or sections.get(t, "")
        if sec:
            return {"key": f"{sec}:{member}", "how": f"options {sec}:{member}"}
    if member:
        tm = re.search(r"(?:IOptions(?:Monitor|Snapshot)?<\s*([\w.]+)\s*>|\b([A-Z]\w*))\??\s+"
                       + re.escape(root) + r"\b", scope)
        if tm:
            t = (tm.group(1) or tm.group(2) or "").rsplit(".", 1)[-1]
            sec = sections.get(t, "")
            if sec:
                return {"key": f"{sec}:{member}", "how": f"options {sec}:{member}"}
    return None


def cs_head_base(head: str, text: str, world: dict):
    """Base of an interpolated URL head inside a consumer file: '{_opts.Value.BaseUrl}',
    '{_baseUrl}', '{_config["Ai:BaseUrl"]}'."""
    try:
        h = (head or "").strip()
        h = re.sub(r"\.Value\b", "", h)
        h = re.sub(r"\.(?:TrimEnd|TrimStart|Trim|ToString)\([^()]*\)", "", h)
        if re.fullmatch(r"[\w.!?]+", h):
            h = re.sub(r"[!?]", "", h)
        return _cs_expr_base(h, text, "", world.get("consts") or {}, world.get("sections") or {}, 0)
    except Exception as e:  # noqa: BLE001
        _log.debug("route_targets.head_failed", error=type(e).__name__)
        return None


def cs_file_base(rel: str, text: str, world: dict):
    """The HttpClient base of a C# consumer file: its typed-client registration, or
    the named client it creates. None when unknown or ambiguous (>1 distinct)."""
    try:
        consts = dict(world.get("consts") or {})
        for m in _CONST.finditer(text or ""):
            consts[m.group(1)] = m.group(2)
        classes = {m.group(1) for m in _CLASS.finditer(text or "")}
        regs = world.get("regs") or []
        found = [r for r in regs if r.get("types") and set(r["types"]) & classes]
        for m in re.finditer(r"CreateClient\(\s*([^()]*?)\s*\)", text or ""):
            name = _cs_str_value(m.group(1), consts) if m.group(1) else ""
            for r in regs:
                if r.get("name") and r["name"] == name and r not in found:
                    found.append(r)
        with_base = [r for r in found if r.get("base")]
        uniq = {json.dumps(r["base"], sort_keys=True) for r in with_base}
        if len(uniq) == 1:
            r = with_base[0]
            b = dict(r["base"])
            who = r.get("name") or "/".join(r.get("types") or [])
            b["how"] = f"HttpClient '{who}' -> {b.get('how')}"
            return b
        if found and not with_base:
            who = found[0].get("name") or "/".join(found[0].get("types") or [])
            return {"none": True, "how": f"HttpClient '{who}' has no BaseAddress"}
        return None
    except Exception as e:  # noqa: BLE001
        _log.debug("route_targets.file_base_failed", error=type(e).__name__)
        return None


_SIG = re.compile(r"(?m)^[ \t]*(?:(?:public|private|protected|internal|static|async|virtual|override|sealed)\s+)*"
                  r"[\w<>\[\],.? ]+?\s+(\w+)\s*(?:<[^<>()]*>)?\s*\(([^()]*)\)\s*(?:where[^{=]*)?(?:\{|=>)")
_KEYWORDS = frozenset({"if", "while", "for", "foreach", "switch", "using", "catch", "lock", "return",
                       "nameof", "typeof", "new", "await"})


def wrapper_helpers(text: str) -> dict:
    """{helper name: (VERB, path param index)} — a method that takes the PATH as a
    string parameter and sends it with a FIXED verb (HttpMethod.X, path / XAsync(path))."""
    out: dict = {}
    if "HttpMethod." not in (text or "") and "Async" not in (text or ""):
        return out
    sigs = list(_SIG.finditer(text or ""))
    for i, m in enumerate(sigs):
        name = m.group(1)
        if name in _KEYWORDS:
            continue
        params = split_args(m.group(2))
        body = (text or "")[m.end(): sigs[i + 1].start() if i + 1 < len(sigs) else m.end() + 3000]
        for idx, p in enumerate(params):
            pm = re.match(r"^(?:string\??|Uri\??)\s+(\w+)", p.strip())
            if not pm:
                continue
            pn = re.escape(pm.group(1))
            pre = r"(?:new\s+Uri\s*\(\s*)?(?:\$\"(?:\{[^{}]+\}/?)?\{)?"
            vm = re.search(r"HttpMethod\.(Get|Post|Put|Patch|Delete)\s*,\s*" + pre + pn + r"\b", body) or \
                re.search(r"\.(Get|Post|Put|Patch|Delete)(?:FromJson|AsJson|String|Stream|ByteArray)?Async"
                          r"(?:<[^>()]*>)?\s*\(\s*" + pre + pn + r"\b", body)
            if vm:
                out[name] = (vm.group(1).upper(), idx)
                break
    return out


# ── TS ───────────────────────────────────────────────────────────────────

_BARE_ARG_RE = re.compile(r"\.(?:get|post|put|patch|delete|request)\s*(?:<[^>()]*>)?\s*\(\s*(?:this\.)?([A-Za-z_$][\w$]*)\s*[,)]")


def _bare_arg_def(line: str, text: str) -> str:
    """The expression a bare call argument is defined as in this file ('' = none / ambiguous / flag off)."""
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415
    bm = _BARE_ARG_RE.search(line or "")
    if not (bm and _ps.enabled()):
        return ""
    n = re.escape(bm.group(1))
    defs = re.findall(r"\bget\s+" + n + r"\s*\(\s*\)[^{]{0,60}\{\s*return\s+([^;]{1,300});", text or "") + \
        re.findall(r"\b(?:const|let|var)\s+" + n + r"\b[^=\n]{0,60}=\s*([^;\n]{1,300})", text or "") + \
        re.findall(r"(?m)^\s*(?:(?:private|public|protected|readonly)\s+)*" + n + r"\s*(?::[^=\n(]{1,60})?=\s*([^;\n]{1,300})",
                   text or "")
    return defs[0] if len(set(d.strip() for d in defs)) == 1 else ""


def ts_line_base(line: str, text: str, envm: dict, _depth: int = 0):
    """Base of one TS call line: an absolute literal, 'environment.X', or a
    'this.X' / const alias of one (followed inside the file)."""
    try:
        s = line or ""
        am = re.search(r"""['"`]([a-z][a-z0-9+.-]*://[^'"`\s$]+)""", s, re.I)
        if am:
            return {"url": am.group(1), "how": "literal URL"}
        em = re.search(r"\benvironment\s*(?:\.\s*([A-Za-z_$][\w$]*)|\[\s*['\"](\w+)['\"]\s*\])", s)
        if em:
            mem = (em.group(1) or em.group(2) or "")
            v = (envm or {}).get(mem.lower(), "")
            return ({"url": v, "how": f"environment.{mem}"} if v
                    else {"key": "environment." + mem, "how": f"environment.{mem}"})
        if _depth >= 2:
            return None
        hm = re.search(r"\$\{\s*(?:this\.)?([A-Za-z_$][\w$]*)", s) or \
            re.search(r"\(\s*(?:this\.)?([A-Za-z_$][\w$]*)\s*\+", s) or \
            (re.search(r"^\s*\(?\s*(?:this\.)?([A-Za-z_$][\w$]*)\s*(?:\.replace\(|\+)", s) if _depth else None)
        if hm:
            name = hm.group(1)
            dm = re.search(r"\b" + re.escape(name) + r"\b[^=;\n]{0,80}?(?:=|return)\s*\(?\s*"
                           r"(environment\s*(?:\.\s*[A-Za-z_$][\w$]*|\[\s*['\"]\w+['\"]\s*\])"
                           r"|['\"`][a-z][a-z0-9+.-]*://[^'\"`\s]+)", text or "", re.I)
            if dm:
                return ts_line_base(dm.group(1), "", envm, _depth + 1)
        if not _depth:   # http.get(url) / http.post(this.xUrl, …) -> follow url's definition
            expr = _bare_arg_def(s, text)
            if expr:
                return ts_line_base(expr, text, envm, 1)
        return None
    except Exception as e:  # noqa: BLE001
        _log.debug("route_targets.ts_base_failed", error=type(e).__name__)
        return None


# ── host helpers ─────────────────────────────────────────────────────────

def host_of(url: str) -> str:
    u = (url or "").split("://", 1)[-1]
    return u.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].lower()


def reg_domain(host: str) -> str:
    h = (host or "").lower()
    if re.fullmatch(r"[\d.]+", h):
        return h
    parts = [p for p in h.split(".") if p]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "net", "org", "gov", "edu", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_private_host(host: str) -> bool:
    h = (host or "").lower()
    return (h in ("localhost", "0.0.0.0") or h.endswith((".local", ".internal", ".svc", ".cluster.local"))
            or bool(re.match(r"^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)", h))
            or "." not in h)


def is_link_local(host: str) -> bool:
    return (host or "").startswith("169.254.")


def base_path(url: str) -> str:
    u = (url or "").split("://", 1)[-1]
    p = "/" + u.split("/", 1)[1] if "/" in u else "/"
    return p.split("?", 1)[0]


def join_base(url: str, rel_path: str, rel_is_rooted: bool) -> str:
    """HttpClient semantics: '/x' ignores the base path; 'x' resolves against it
    (a base path without a trailing '/' drops its last segment, RFC 3986)."""
    if rel_is_rooted:
        return rel_path
    bp = base_path(url)
    if not bp.endswith("/"):
        bp = bp.rsplit("/", 1)[0] + "/"
    bp = bp.strip("/")
    return ("/" + bp + "/" + rel_path.lstrip("/")) if bp else "/" + rel_path.lstrip("/")


__all__ = ["config_urls", "config_lookup", "env_members", "cs_world", "cs_file_base", "cs_head_base",
           "wrapper_helpers", "ts_line_base", "host_of", "reg_domain", "is_private_host",
           "is_link_local", "join_base", "is_config_file", "split_args"]
