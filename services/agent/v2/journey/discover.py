"""v2/journey/discover.py — PURE stack discovery from code → the per-project
"test stack recipe" (created once, stored with the project, reused; refreshed when the
fingerprint of the stack-defining files changes).

What it reads (never runs anything):
  * which repo is the BACK (.NET web project / Node server / Next.js) and which is the
    FRONT (Angular / React / Next) — v2/goal_run/stack.classify, extended for Next;
  * the DATABASE ENGINE and where the schema comes from: EF Core UseSqlServer /
    UseNpgsql / UseMySql (+ the DbContext class, its project and its migrations),
    Prisma provider, TypeORM / Sequelize / knex / pg dependencies;
  * the connection-string key the back reads (GetConnectionString("X"), DATABASE_URL);
  * other services sharing that DB at startup (Hangfire storage → needs the DB, no
    extra container);
  * the AUTH scheme: JWT HMAC — the config key of the signing secret, the issuer /
    audience keys and the claim names the code reads (so a local token can be minted
    for a synthetic owner);
  * how the front stores its token (localStorage / sessionStorage key + wrapper);
  * the front build (Angular configuration, the API base keys to point at the local
    back) and the routes it declares.

Supported in this increment: .NET + SQL Server (+ Postgres) + Angular (Acme
shape) and Node/Next + Postgres (discovery + plan). Anything else →
recipe["runnable"] = False with the exact reason (shown as "journey not run: …").
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from typing import Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey")


RECIPE_VERSION = 1

_SKIP_DIRS = {"node_modules", "bin", "obj", ".git", "dist", "build", ".next", "out", "coverage",
              ".angular", "packages", "wwwroot"}


def _read(p: str, limit: int = 600_000) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        log.debug("journey.ignored", at="discover.py:43", error=sys.exc_info()[0].__name__)
        return ""


def _walk(root: str, rx: str, depth: int = 6, skip_tests: bool = True) -> list:
    out = []
    base = root.rstrip(os.sep).count(os.sep)
    pat = re.compile(rx)
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS and not d.startswith("."))
        if dp.count(os.sep) - base >= depth:
            dns[:] = []
        for f in sorted(fns):
            if pat.fullmatch(f):
                p = os.path.join(dp, f)
                if skip_tests and re.search(r"(?i)(^|[/\\])[^/\\]*tests?[^/\\]*[/\\]", os.path.relpath(p, root)):
                    continue
                out.append(p)
    return out


def _json(p: str) -> dict:
    txt = re.sub(r"^\s*//.*$", "", _read(p), flags=re.M)
    try:
        d = json.loads(txt or "{}")
    except ValueError:
        log.debug("journey.ignored", at="discover.py:68", error=sys.exc_info()[0].__name__)
        return {}
    return d if isinstance(d, dict) else {}


# ── repo classification ──────────────────────────────────────────────────────
def classify(root: str) -> dict:
    """{kind: front|back|fullstack|other, framework, …} of one checkout."""
    from v2.goal_run import stack  # noqa: PLC0415
    pkg = _json(os.path.join(root, "package.json"))
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    if "next" in deps:
        return {"kind": "fullstack", "framework": "next", "node_engine": (pkg.get("engines") or {}).get("node")}
    c = stack.classify(root)
    if c.get("kind") == "back" and c.get("framework") == "dotnet":
        c["project_dir"] = os.path.dirname(c["project"])
    return c


# ── database ─────────────────────────────────────────────────────────────────
_EF_USE = re.compile(r"\.Use(SqlServer|Npgsql|MySql|Sqlite)\s*\(")
_CONN_KEY = re.compile(r'GetConnectionString\(\s*"([A-Za-z0-9_]+)"\s*\)')
_CTX_CLASS = re.compile(r"\bclass\s+(\w+)\s*(?:<[^>]*>)?\s*:\s*((?:Identity|ApiAuthorization)?DbContext\b[^\{\n]*)")
_NS = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)
_MIGRATION_ATTR = re.compile(r"\[Migration\(\s*\"(\d{8,})_?(\w*)\"\s*\)\]")
_ENGINE_OF = {"SqlServer": "sqlserver", "Npgsql": "postgres", "MySql": "mysql", "Sqlite": "sqlite"}


def _dotnet_db(root: str) -> dict:
    cs_files = _walk(root, r".+\.cs", 7)
    engine, conn_key, uses = "", "", []
    for p in cs_files:
        t = _read(p, 300_000)
        for m in _EF_USE.finditer(t):
            line = t[max(0, t.rfind("\n", 0, m.start())):t.find("\n", m.end())]
            if line.strip().startswith("//"):
                continue
            uses.append(_ENGINE_OF[m.group(1)])
            km = _CONN_KEY.search(t[m.start(): m.start() + 300])
            if km and not conn_key:
                conn_key = km.group(1)
    if uses:
        engine = max(set(uses), key=uses.count)
    ctxs = []
    for p in cs_files:
        t = _read(p, 300_000)
        if "DbContext" not in t:
            continue
        for m in _CTX_CLASS.finditer(t):
            name = m.group(1)
            if re.search(r"(?i)test|fake|design", name):
                continue
            ns = (_NS.search(t) or [None, ""])[1] if _NS.search(t) else ""
            has_opts_ctor = bool(re.search(r"\b%s\s*\(\s*DbContextOptions(?:<\s*%s\s*>)?\s+\w+" % (name, name), t))
            proj = _owning_csproj(root, p)
            ctxs.append({"class": name, "namespace": ns, "file": os.path.relpath(p, root),
                         "project": proj, "identity": m.group(2).startswith("Identity"),
                         "options_ctor": has_opts_ctor})
    ctx = None
    if ctxs:
        # the context the back registers (AddDbContext<X>) wins; else the one with an options ctor
        reg = set()
        for p in cs_files:
            reg |= set(re.findall(r"AddDbContext(?:Pool)?<\s*(\w+)\s*>", _read(p, 300_000)))
        ranked = sorted(ctxs, key=lambda c: (c["class"] not in reg, not c["options_ctor"], c["file"]))
        ctx = ranked[0]
    migrations = []
    for p in cs_files:
        if os.sep + "Migrations" + os.sep in p or "/Migrations/" in p:
            m = _MIGRATION_ATTR.search(_read(p, 4000))
            if m:
                migrations.append(m.group(1))
    hangfire = any("UseSqlServerStorage" in _read(p, 300_000) or "UsePostgreSqlStorage" in _read(p, 300_000)
                   for p in cs_files if p.endswith("Program.cs") or p.endswith("Startup.cs"))
    return {"engine": engine, "conn_key": conn_key or "DefaultConnection", "orm": "efcore" if ctx else "",
            "context": ctx, "migrations": len(migrations),
            "latest_migration": max(migrations) if migrations else "",
            "schema_source": ("efcore_model" if ctx else ""), "shares_db": ["hangfire"] if hangfire else []}


def _owning_csproj(root: str, file: str) -> str:
    d = os.path.dirname(file)
    while d.startswith(root):
        hits = [f for f in os.listdir(d) if f.endswith(".csproj")] if os.path.isdir(d) else []
        if hits:
            return os.path.relpath(os.path.join(d, sorted(hits)[0]), root)
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd
    return ""


def _node_db(root: str) -> dict:
    pkg = _json(os.path.join(root, "package.json"))
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    prisma = ""
    for p in [os.path.join(root, "prisma", "schema.prisma")] + _walk(root, r"schema\.prisma", 4):
        if os.path.isfile(p):
            prisma = p
            break
    engine, orm, src = "", "", ""
    if prisma:
        m = re.search(r'datasource\s+\w+\s*\{[^}]*provider\s*=\s*"(\w+)"', _read(prisma), re.S)
        engine = {"postgresql": "postgres", "postgres": "postgres", "mysql": "mysql", "sqlite": "sqlite",
                  "sqlserver": "sqlserver"}.get((m.group(1) if m else "").lower(), "")
        orm, src = "prisma", os.path.relpath(prisma, root)
    elif "typeorm" in deps:
        orm = "typeorm"
    elif "sequelize" in deps:
        orm = "sequelize"
    elif "drizzle-orm" in deps:
        orm = "drizzle"
    elif "knex" in deps:
        orm = "knex"
    if not engine:
        if "pg" in deps or "postgres" in deps or "@neondatabase/serverless" in deps:
            engine = "postgres"
        elif "mysql2" in deps or "mysql" in deps:
            engine = "mysql"
        elif "mssql" in deps or "tedious" in deps:
            engine = "sqlserver"
    env_txt = "\n".join(_read(os.path.join(root, n)) for n in (".env.example", ".env.sample", ".env.local.example", ".env"))
    conn_key = "DATABASE_URL" if ("DATABASE_URL" in env_txt or prisma) else ""
    migrations = len(_walk(os.path.join(root, "prisma", "migrations"), r"migration\.sql", 3)) if prisma else 0
    return {"engine": engine, "orm": orm, "conn_key": conn_key, "schema_source": src or orm,
            "migrations": migrations, "context": None, "shares_db": []}


# ── auth ─────────────────────────────────────────────────────────────────────
_CFG_EXPR = re.compile(r'(?:GetSection\(\s*"([\w:]+)"\s*\)\s*\.Value|\[\s*"([\w:]+)"\s*\]|GetValue<\w+>\(\s*"([\w:]+)"\s*\))')


def _cfg_key(expr: str) -> str:
    m = _CFG_EXPR.search(expr or "")
    return next((g for g in (m.groups() if m else ()) if g), "")


def _dotnet_auth(root: str) -> dict:
    out = {"scheme": "", "secret_key": "", "issuer_key": "", "audience_key": "", "claims": []}
    for p in _walk(root, r".+\.cs", 6):
        t = _read(p, 400_000)
        if "SymmetricSecurityKey" not in t and "AddJwtBearer" not in t:
            continue
        if "AddJwtBearer" in t:
            out["scheme"] = "jwt_hmac" if "SymmetricSecurityKey" in t else (out["scheme"] or "jwt_external")
        for m in re.finditer(r"SymmetricSecurityKey\(\s*Encoding\.\w+\.GetBytes\(\s*([^;]{1,200}?)\)\s*\)", t):
            expr = m.group(1)
            line_start = t.rfind("\n", 0, m.start())
            if t[line_start:m.start()].strip().startswith("//"):
                continue
            key = _cfg_key(expr)
            if not key:
                var = re.match(r"\s*(\w+)\s*$", expr)
                if var:
                    am = re.search(r"\b%s\s*=\s*([^;]{1,200});" % re.escape(var.group(1)), t)
                    key = _cfg_key(am.group(1)) if am else ""
            if key and not out["secret_key"]:
                out["secret_key"] = key
        for fld, k in (("ValidIssuer", "issuer_key"), ("ValidAudience", "audience_key")):
            m = re.search(fld + r"\s*=\s*([^,\n]{1,200})", t)
            if m and not out[k]:
                out[k] = _cfg_key(m.group(1))
    from v2.goal_run import stack  # noqa: PLC0415
    names = list(stack.claim_names(root))
    for p in _walk(root, r".+\.cs", 6):
        t = _read(p, 400_000)
        if "Claim" not in t:
            continue
        for m in re.finditer(r"\b\w*Claim\w*\s*\(([^()]{0,200})\)", t):
            for lit in re.findall(r'"([A-Za-z][A-Za-z0-9_:/.\-]{1,60})"', m.group(1)):
                if lit not in names and not lit.startswith("http"):
                    names.append(lit)
    out["claims"] = names[:30]
    vals = plan_claim_values(root, out["claims"])
    if vals:
        out["claim_values"] = vals
    try:        # sq-draft r4 a back that reads its claims by position
        from v2.journey import gates as _gates  # noqa: PLC0415
        if _gates.on():
            order = _gates.claim_order(_gates.texts(root))
            if order:
                out["claim_order"] = order
    except Exception as e:  # noqa: BLE001 — optional evidence
        log.debug("journey.ignored", at="discover.py:claim_order", error=type(e).__name__)
    return out


# sq-e2e-followalong r8 (acmeapp#135 rerun f18): POST /v1/websites/webpage → HTTP 403 — its policy
# (SubscriptionFeatureRequirement) reads the token's "subscription" claim and fails when it is missing; the locally
# minted owner token carried only the tenant / user / e-mail / name claims. A claim the back reads that names a plan
# (subscription / plan / package / tier / edition / license) is minted with the top member of the code's plan enum
# (enum SubscriptionPackage { …, BusinessSubscription = 7 } → "BusinessSubscription"). .
_PLAN_WORD = re.compile(r"(?i)subscription|plan|package|tier|edition|licen[cs]e")
_PLAN_ENUM = re.compile(r"\benum\s+(\w*(?:Subscription|Plan|Package|Tier|Edition|Licen[cs]e)\w*)\s*(?::\s*\w+\s*)?\{([^{}]*)\}")


def plan_claim_values(root: str, claim_names: list) -> dict:
    """{claim name: plan value} for the plan-like claims the back reads ({} when none / no plan enum / flag off)."""
    want = [n for n in claim_names or [] if _PLAN_WORD.search(str(n).split("/")[-1])]
    if not want:
        return {}
    enums: list = []
    for p in _walk(root, r".+\.cs", 7):
        t = _read(p, 400_000)
        if "enum " not in t:
            continue
        for m in _PLAN_ENUM.finditer(t):
            members = [x.split("=")[0].strip() for x in re.sub(r"//[^\n]*|\[[^\]]*\]", "", m.group(2)).split(",")]
            members = [x for x in members if re.match(r"^[A-Za-z_]\w*$", x)]
            if members:
                enums.append((m.group(1), members))
    if not enums:
        return {}
    out: dict = {}
    for n in want:
        stem = _PLAN_WORD.search(str(n).split("/")[-1]).group(0).lower()
        name, members = next(((e, ms) for e, ms in enums if stem in e.lower()), enums[0])
        out[n] = members[-1]
    return out


def _node_auth(root: str) -> dict:
    out = {"scheme": "", "secret_key": "", "issuer_key": "", "audience_key": "", "claims": []}
    for p in _walk(root, r".+\.(ts|js|mjs|tsx)", 6):
        t = _read(p, 200_000)
        m = re.search(r"jwt\.verify\(\s*[\w.]+\s*,\s*process\.env\.(\w+)", t) or \
            re.search(r"jwtVerify\([^)]*process\.env\.(\w+)", t)
        if m:
            out.update(scheme="jwt_hmac", secret_key=m.group(1))
            break
        if "NEXTAUTH_SECRET" in t or "AUTH_SECRET" in t:
            out.update(scheme="nextauth", secret_key="NEXTAUTH_SECRET" if "NEXTAUTH_SECRET" in t else "AUTH_SECRET")
    return out


# ── front ────────────────────────────────────────────────────────────────────
_SET_TOKEN = re.compile(r"(localStorage|sessionStorage)\.setItem\(\s*(['\"])([^'\"]+)\2\s*,\s*"
                        r"(JSON\.stringify\(\s*\{\s*(\w+)\s*:\s*([\w.]+)\s*\}\s*\)|([\w.]+))")


_TOKEN_NAME = re.compile(r"(?i)token|jwt|\btk\b")
_TOKEN_PROP = re.compile(r"(?i)^(tk|token|jwt|access_?token|jwt_?token|id_?token)$")


def object_token_prop(text: str, var: str) -> str:
    """PURE. sq-draft r3: setItem('sv', JSON.stringify(sv)) with const sv = { tk: user.jwtToken, rt: … } in
    the same file → 'tk' (the object's field that holds the token); '' when var is no such object."""
    if not var or not re.match(r"^[A-Za-z_]\w*$", var):
        return ""
    for m in re.finditer(r"\b(?:const|let|var)\s+%s\s*(?::\s*[\w<>\[\]]+\s*)?=\s*\{([^{}]{0,600})\}" % re.escape(var), text):
        for pm in re.finditer(r"(\w+)\s*:\s*([\w.$?!]+)", m.group(1)):
            if _TOKEN_PROP.match(pm.group(1)) or _TOKEN_NAME.search(pm.group(2).split(".")[-1]):
                return pm.group(1)
    return ""


def _object_wrap_on() -> bool:
    """journey-login-object (default on) — see object_token_prop / session_storage."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store absent (CodeBuild) → default on
        log.debug("journey.ignored", at="discover._object_wrap_on", error=type(e).__name__)
        return True


def token_storage(front_root: str) -> Optional[dict]:
    """Where the front keeps its login token: {kind, key, wrap} (wrap = JSON field of a
    stored object, '' = the raw token). Prefers a setItem whose value is a token-named
    expression (login code / spec fixtures), then goal_run's getItem heuristic.
    sq-draft r3: a stored object built a line above —
    setItem('sv', JSON.stringify(sv)) with const sv = { tk: user.jwtToken } (Example Panel) — is read too."""
    best = None
    objects = _object_wrap_on()
    for p in _walk(os.path.join(front_root, "src"), r".+\.(ts|tsx|js|jsx)", 9, skip_tests=False):
        t = _read(p, 200_000)
        if "setItem" not in t:
            continue
        for m in _SET_TOKEN.finditer(t):
            val = (m.group(6) or m.group(7) or "")
            if re.search(r"(?i)token|jwt|\btk\b", val.split(".")[-1]) or (m.group(5) and re.search(r"(?i)^(tk|token|jwt|access_?token)$", m.group(5))):
                cand = {"kind": m.group(1), "key": m.group(3), "wrap": m.group(5) or ""}
                if best is None or (cand["wrap"] and not best["wrap"]):
                    best = cand
            elif objects and not best:
                sm = re.match(r"JSON\.stringify\(\s*([A-Za-z_]\w*)\s*\)", t[m.start(4):m.start(4) + 120])
                prop = object_token_prop(t, sm.group(1)) if sm else ""
                if prop:
                    best = {"kind": m.group(1), "key": m.group(3), "wrap": prop}
    if best:
        return best
    from v2.goal_run import stack  # noqa: PLC0415
    s = stack.token_storage(front_root)
    return {**s, "wrap": ""} if s else None


_GET_ITEM = re.compile(r"(\w+)\s*=\s*(localStorage|sessionStorage)\.getItem\(\s*['\"]([^'\"]+)['\"]\s*\)")
# sq-draft r3: const profile: any = JSON.parse(localStorage.getItem('mprofile')) — parsed where it is read
_PARSE_ITEM = re.compile(r"(\w+)\s*(?::\s*[\w<>\[\]]+\s*)?=\s*JSON\.parse\(\s*(localStorage|sessionStorage)\.getItem\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\)")


def session_storage(front_root: str, token_key: str = "") -> list:
    """The OTHER stored items the route guards read besides the token (a logged-in user
    object such as {user_id, role}): [{kind, key, props, roles}] — props = the fields the
    guard reads, roles = the role names it admits (in source order). PURE over the files."""
    out: dict = {}
    for p in _walk(os.path.join(front_root, "src"), r".+\.(ts|tsx|js|jsx)", 9):
        if re.search(r"\.(spec|test)\.", p) or not re.search(r"(?i)guard|auth", os.path.basename(p)):
            continue
        t = _read(p, 200_000)
        objects = _object_wrap_on()
        if "canActivate" not in t and "Guard" not in t and "redirect" not in t.lower() \
                and not (objects and "/login" in t):
            continue
        found = [(m.group(1), m.group(2), m.group(3), False) for m in _GET_ITEM.finditer(t)]
        if objects:
            found += [(m.group(1), m.group(2), m.group(3), True) for m in _PARSE_ITEM.finditer(t)]
        for var, kind, key, parsed in found:
            if key == token_key:
                continue
            if parsed:
                obj = var
            else:
                pm = re.search(r"(\w+)\s*=\s*[^;\n]*JSON\.parse\(\s*%s\s*\)" % re.escape(var), t)
                obj = pm.group(1) if pm else ""
            if not obj:
                continue
            props = list(dict.fromkeys(re.findall(r"\b%s\??\.(\w+)" % re.escape(obj), t)))
            roles = re.findall(r"\b%s\??\.role\s*===?\s*['\"]([^'\"]+)['\"]" % re.escape(obj), t)
            if props:
                e = out.setdefault(key, {"kind": kind, "key": key, "props": [], "roles": []})
                e["props"] = list(dict.fromkeys(e["props"] + props))[:20]
                e["roles"] = list(dict.fromkeys(e["roles"] + roles))[:10]
    return list(out.values())[:4]


def session_values(items: list, claims: dict, name: str = "Owner") -> list:
    """PURE. The stored session items for the seeded owner: each guard-read prop from the
    minted token's claims (same name, or same name without _ / case), role = the first
    owner-like role the guard admits."""
    norm = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in (claims or {}).items()}
    out = []
    for it in items or []:
        v: dict = {}
        for p in it.get("props") or []:
            k = re.sub(r"[^a-z0-9]", "", p.lower())
            if p == "role" or k == "role":
                rs = it.get("roles") or []
                v[p] = next((r for r in rs if re.search(r"(?i)owner|admin", r)), rs[0] if rs else "Owner")
            elif p in (claims or {}):
                v[p] = claims[p]
            elif k in norm:
                v[p] = norm[k]
            elif k in ("name", "fullname", "username", "displayname"):
                v[p] = name
            if k in ("name", "fullname", "username", "displayname") and not v.get(p) and _object_wrap_on():
                v[p] = name     # sq-draft r3: a front that checks profile.name (Example Panel) needs one
        if v:
            out.append({"kind": it.get("kind") or "localStorage", "key": it["key"], "value": json.dumps(v)})
    return out


def front_routes(front_root: str, limit: int = 400) -> list:
    """Every page path the app declares (Angular/React Router), with :params kept."""
    paths: list = []
    for p in _walk(os.path.join(front_root, "src"), r".+\.(ts|tsx|js|jsx)", 9):
        if re.search(r"\.(spec|test)\.", p):
            continue
        t = _read(p, 200_000)
        if "Routes" not in t and "<Route" not in t and "createBrowserRouter" not in t and "path:" not in t:
            continue
        for m in re.finditer(r"\bpath\s*[:=]\s*\{?\s*['\"]([^'\"]*)['\"]", t):
            raw = m.group(1).strip("/")
            if "*" in raw or raw in paths:
                continue
            paths.append(raw)
    return paths[:limit]


def angular_build(front_root: str) -> dict:
    ng = _json(os.path.join(front_root, "angular.json"))
    projects = ng.get("projects") or {}
    name = ng.get("defaultProject") or next(iter(projects), "")
    confs = ((projects.get(name) or {}).get("architect") or {}).get("build", {}).get("configurations", {}) or {}
    # a client-side (non-SSR) development build serves as static files behind our proxy
    pick = next((c for c in confs if "csr" in c.lower() and "dev" in c.lower()), "") or \
        next((c for c in confs if c.lower() in ("development", "dev")), "") or next(iter(confs), "")
    return {"project": name, "configuration": pick, "configurations": sorted(confs)[:20]}


def ui_labels(front_root: str, text: str, langs: tuple = ("ar", "en"), limit: int = 160) -> dict:
    """The front's visible label texts (i18n JSON: assets/i18n/<lang>.json, locales/…)
    whose KEY shares a word with the request — the derivation needs the words the UI
    really shows to point at a control (#3 rendered-control check)."""
    kw = {w.lower().rstrip("s") for w in re.findall(r"[A-Za-z]{4,}", text or "")}
    out: dict = {}
    files = [p for p in _walk(os.path.join(front_root, "src"), r"(ar|en)(-w+)?.json", 6, skip_tests=False)
             + _walk(os.path.join(front_root, "public"), r"(ar|en)(-w+)?.json", 6, skip_tests=False)
             if re.search(r"(?i)i18n|locale|lang|translations", p)]

    def walk(v, path, lang):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, path + [str(k)], lang)
        elif isinstance(v, str) and len(out) < limit:
            key = ".".join(path)
            words = {w.lower().rstrip("s") for w in re.split(r"[^A-Za-z]+", key) if len(w) >= 4}
            if words & kw and len(v) <= 120:
                out[f"{lang}:{key}"] = v
    for lang in langs:
        for p in files:
            if os.path.basename(p).startswith(lang):
                walk(_json(p), [], lang)
    return out


# ── recipe ───────────────────────────────────────────────────────────────────
def fingerprint(repos: dict) -> str:
    """Hash of the stack-defining files (csproj, package.json, angular.json, DbContext,
    Program.cs, appsettings, migrations list) → the recipe is refreshed when it moves."""
    h = hashlib.sha256()
    for name in sorted(repos):
        root = repos[name]
        files = (_walk(root, r".+\.csproj|package\.json|angular\.json|Program\.cs|Startup\.cs|schema\.prisma|"
                       r"appsettings\.json", 4))
        for p in files:
            h.update(os.path.relpath(p, root).encode())
            h.update(hashlib.sha256(_read(p).encode()).digest())
        h.update(str(len(_walk(root, r"\d{8,}.*\.cs", 7))).encode())
    return h.hexdigest()[:16]


_MEM_MB = {"sqlserver": 2048, "postgres": 512, "mysql": 768, "sqlite": 0}
_DB_IMAGE = {"sqlserver": "mcr.microsoft.com/mssql/server:2022-latest", "postgres": "postgres:16-alpine",
             "mysql": "mysql:8.4"}


def discover(repos: dict, prefer: Optional[list] = None) -> dict:
    """repos = {name: absolute checkout dir} → the test stack recipe (JSON-able).
    prefer = repo names the request's PRs touch: among several fronts (app, landing, admin …)
    the one the PR changed is the one walked. PURE (reads files only)."""
    info = {n: classify(d) for n, d in repos.items()}
    backs = [n for n, i in info.items() if i.get("kind") in ("back", "fullstack")]
    fronts = [n for n, i in info.items() if i.get("kind") in ("front", "fullstack")]
    rec: dict = {"version": RECIPE_VERSION, "fingerprint": fingerprint(repos), "repos": info,
                 "runnable": False, "reason": ""}
    if not backs:
        rec["reason"] = f"no back end found in {sorted(info)} (supported: .NET web projects, Node servers, Next.js)"
        return rec
    # the back that owns a database wins (a pure proxy / BFF is not the system of record)
    cands = []
    for n in backs:
        d = repos[n]
        fw = info[n].get("framework")
        db = _dotnet_db(d) if fw == "dotnet" else _node_db(d)
        auth = _dotnet_auth(d) if fw == "dotnet" else _node_auth(d)
        cands.append((not db.get("engine"), n, db, auth))
    cands.sort(key=lambda c: (c[0], c[1]))
    _, back, db, auth = cands[0]
    bi = info[back]
    rec["back"] = {"repo": back, "framework": bi.get("framework"), "project": bi.get("project", ""),
                   "project_dir": bi.get("project_dir", ""), "auth": auth}
    rec["db"] = {**db, "image": _DB_IMAGE.get(db.get("engine") or "", ""), "mem_mb": _MEM_MB.get(db.get("engine") or "", 0)}
    front = next((f for f in fronts if f != back and f in (prefer or [])), "") or \
        next((f for f in fronts if f != back), fronts[0] if fronts else "")
    if front:
        fi = info[front]
        fr = repos[front]
        from v2.goal_run import stack  # noqa: PLC0415
        ts = token_storage(fr) if fi.get("framework") != "next" else None
        rec["front_session"] = session_storage(fr, (ts or {}).get("key", "")) if ts else []
        rec["front"] = {"repo": front, "framework": fi.get("framework"),
                        "token_storage": token_storage(fr) if fi.get("framework") != "next" else None,
                        "env_files": stack.front_env_files(fr),
                        "api_keys": {rel: list(stack.api_keys(_read(os.path.join(fr, rel))).keys())
                                     for rel in stack.front_env_files(fr)},
                        "routes": front_routes(fr),
                        **({"angular": angular_build(fr)} if fi.get("framework") == "angular" else {})}
    else:
        rec["front"] = None
    # what this increment can run end to end
    eng, fw = db.get("engine"), bi.get("framework")
    if fw == "dotnet" and eng in ("sqlserver", "postgres") and db.get("context") and db["context"].get("options_ctor"):
        rec["runnable"] = True
    elif fw in ("node", "next") and eng == "postgres" and db.get("orm") == "prisma":
        rec["runnable"] = True
    else:
        why = []
        if not eng:
            why.append("no database engine found in the code")
        elif eng not in ("sqlserver", "postgres"):
            why.append(f"database engine '{eng}' is not supported yet (SQL Server, Postgres)")
        if fw == "dotnet" and not db.get("context"):
            why.append("no EF Core DbContext found")
        elif fw == "dotnet" and not (db.get("context") or {}).get("options_ctor"):
            why.append(f"DbContext {db['context']['class']} has no DbContextOptions constructor")
        if fw in ("node", "next") and db.get("orm") != "prisma":
            why.append(f"Node ORM '{db.get('orm') or 'none'}' is not supported yet (Prisma)")
        rec["reason"] = "; ".join(why) or f"stack {fw}+{eng} is not supported yet"
    if auth.get("scheme") not in ("jwt_hmac", "nextauth", ""):
        rec["auth_note"] = "the back validates tokens from an external issuer — the owner journey runs with a local signing key override"
    # resource need (MB) — checked against the sandbox before anything starts
    front_mb = 4096 if (rec.get("front") or {}).get("framework") == "angular" else 2048
    rec["resources"] = {"db_mb": rec["db"]["mem_mb"], "back_mb": 1536 if fw == "dotnet" else 768,
                        "front_build_mb": front_mb if front else 0, "browser_mb": 512}
    return rec


__all__ = ["discover", "classify", "ui_labels", "fingerprint", "token_storage", "session_storage", "session_values", "front_routes", "angular_build",
           "RECIPE_VERSION"]
