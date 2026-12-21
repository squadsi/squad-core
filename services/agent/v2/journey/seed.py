"""v2/journey/seed.py — PURE, stdlib-only: synthetic, domain-shaped seed data for the
throwaway local stack. NEVER production data or secrets: every value is generated here.

How (general, from the LIVE schema of the local DB — not from a hand-written script):
  1. the schema is created from the project's own ORM (EF Core: Database.Migrate() —
     so data migrations such as catalogue rows run too — and EnsureCreated() from the
     current model when the migration chain does not apply on an empty DB);
  2. the runner introspects the empty schema (columns, types, nullability, defaults,
     identity, primary keys, foreign keys);
  3. plan() picks the domain ROLES by name + reference counts:
       tenant   — the entity most other tables point at (academy / tenant / organization
                  / company / workspace / school / store / shop / account …);
       user     — the identity / users table; membership — the table joining tenant and
                  user (role = owner);
       products — tenant-owned sellable entities (course / product / plan / offer /
                  program / package / event …) and their price rows (price / amount,
                  currency, not free);
       satellites — one row per tenant-level settings table the app needs to render
                  (website / site / domain / theme / settings / profile / brand);
     and writes INSERTs that fill every NOT NULL column without a default by its type
     and name (names in Arabic + English, emails @squad.local, host = localhost,
     flags published/active = 1, deleted/blocked = 0, dates = now);
  4. the recipe stores the role mapping so the next run reuses it (and an owner can
     correct it once).
This module is copied into the sandbox run dir with stack_journey.py, so it imports
nothing outside the standard library.
"""
from __future__ import annotations

import json
import re
import sys


def debug(msg):
    """stdlib note (seed.py also runs inside the sandbox runner)."""
    sys.stderr.write("seed: %s\n" % msg)


TENANT_ID, USER_ID = 7, 11
MEMBER_ID = 12            # sq-journey-reach-actors: the seeded member / end-user of the tenant
MEMBER_EMAIL, MEMBER_NAME = "member@squad.local", "Squad Member"
PRODUCT_IDS = (501, 502)
PRICES = (49, 199)
SAT_BASE = 900

_TENANT_RX = re.compile(r"(?i)academ|tenant|organi[sz]ation|compan|workspace|school|store\b|stores|shop|merchant|"
                        r"^accounts?$|team|^orgs?$|institut|business|brand")
_USER_RX = re.compile(r"(?i)^(aspnetusers|users?|app_?users?|accounts?|members?|profiles?)$|(^|_)users?$")
_PRODUCT_RX = re.compile(r"(?i)course|product|plan(?!s?_?step)|offer|package|program|event|ticket|service|book|"
                         r"membership|subscription_?plan|item")
_PRICE_COL = re.compile(r"(?i)^(price|amount|unit_?price|price_?amount|cost|fee)$")
_SAT_RX = re.compile(r"(?i)website|(^|_)site(s)?$|domain|theme|setting|config|profile|brand|appearance")
_MEMBER_RX = re.compile(r"(?i)trainee|student|learner|customer|client|subscriber|enrol|participant|attendee|patient|"
                        r"pupil|member(?!ship)")
_ROLE_COL = re.compile(r"(?i)^(role|role_?id|user_?type|member_?type|account_?type|user_?role)$")
_NAME_COL = re.compile(r"(?i)^(name|title|display_?name|full_?name|label|academy_?name|site_?name)$")


def _core(table: str) -> str:
    """'ACA_DEF_Academies' → 'academ'; 'users' → 'user' (for matching '<core>Id' columns)."""
    t = table.split(".")[-1]
    t = re.sub(r"^[A-Z]{2,4}_[A-Z]{2,4}_", "", t)          # ACA_DEF_ style prefixes
    t = re.sub(r"(?i)^(tbl_?|t_)", "", t)
    t = t.lower()
    if t.endswith("ies") and len(t) > 5:
        return t[:-3] + "y"
    if t.endswith(("sses", "xes", "ches", "shes", "zes")) and len(t) > 5:
        return t[:-2]
    if t.endswith("s") and not t.endswith("ss") and len(t) > 3:
        return t[:-1]
    return t


def _fk_name_core(col: str) -> str:
    m = re.match(r"(?i)^(.+?)_?id$", col)
    return m.group(1).lower() if m and col.lower() != "id" else ""


def _matches(core: str, fkcore: str) -> bool:
    if not core or not fkcore:
        return False
    a, b = core.rstrip("y"), fkcore.rstrip("y")
    return a.startswith(b) or b.startswith(a)


def tables_of(columns: list) -> dict:
    out: dict = {}
    for c in columns:
        out.setdefault(c["t"], []).append(c)
    return out


def detect_roles(columns: list, pks: dict, fks: list, single_tenant: bool = False) -> dict:
    """PURE. {tenant, user, membership, products:[{table, price:{table,col,fk}}], satellites:[...]}
    single_tenant: a schema with no tenant /
    academy / company table (one product = one owner, e.g. an ASP.NET Identity LMS) still gets its
    product and member tables — without a tenant column — instead of nothing."""
    tabs = tables_of(columns)
    cols = {t: {c["c"].lower(): c for c in cs} for t, cs in tabs.items()}
    # reference counts: real FKs + '<core>Id' naming
    refs = {t: 0 for t in tabs}
    for f in fks:
        if f["rt"] in refs:
            refs[f["rt"]] += 1
    for t in tabs:
        core = _core(t)
        for t2, cs in cols.items():
            if t2 != t and any(_matches(core, _fk_name_core(c)) for c in cs):
                refs[t] += 1
    tenant = max((t for t in tabs if _TENANT_RX.search(_core(t)) and not _USER_RX.match(t.split(".")[-1])),
                 key=lambda t: (refs[t], -len(t)), default="")
    tcore = _core(tenant) if tenant else ""

    def tenant_col(t):
        for cname, c in cols[t].items():
            if _matches(tcore, _fk_name_core(c["c"])) and c["c"].lower() != "id":
                return c["c"]
        for f in fks:
            if f["t"] == t and f["rt"] == tenant:
                return f["c"]
        return ""
    user = ""
    for t in sorted(tabs, key=lambda t: (t.lower() != "aspnetusers", len(t))):
        if _USER_RX.match(t.split(".")[-1]):
            user = t
            break
    membership = ""
    if tenant:
        for t in sorted(tabs, key=len):
            if t in (tenant, user):
                continue
            names = set(cols[t])
            if tenant_col(t) and ("userid" in names or "user_id" in names) and len(names) <= 12:
                membership = t
                break
    products = []
    if tenant or single_tenant:
        for t in sorted(tabs, key=lambda t: (-refs[t], len(t))):
            if t in (tenant, user, membership) or (tenant and not tenant_col(t)) or not _PRODUCT_RX.search(_core(t)):
                continue
            if any(_PRICE_COL.match(c) for c in cols[t]) is False and not _price_table(t, cols, tabs):
                continue
            products.append({"table": t, "tenant_col": tenant_col(t), "price": _price_table(t, cols, tabs)})
            if len(products) >= 2:
                break
    sats = []
    if tenant:
        for t in sorted(tabs):
            if t in (tenant, user, membership) or any(p["table"] == t for p in products):
                continue
            if _SAT_RX.search(t.split(".")[-1]) and tenant_col(t) and len(sats) < 6:
                sats.append({"table": t, "tenant_col": tenant_col(t), "parent": ""})
        # second level: a settings table hanging off a satellite (theme.siteId → website)
        for t in sorted(tabs):
            if t in (tenant, user, membership) or any(s["table"] == t for s in sats):
                continue
            if not _SAT_RX.search(t.split(".")[-1]):
                continue
            for s in list(sats):
                sc = _core(s["table"])
                fk = next((c["c"] for c in cols[t].values() if _matches(sc, _fk_name_core(c["c"]))
                           or (sc.endswith("site") and _fk_name_core(c["c"]) == "site")), "")
                if fk:
                    sats.append({"table": t, "tenant_col": "", "parent": s["table"], "parent_col": fk})
                    break
    # sq-journey-reach-actors: where a user's role lives (membership row, else the user row) and the
    # tenant-owned end-user tables (student / trainee / customer … rows pointing at a user)
    role_col = ""
    for t in [membership, user]:
        if t and not role_col:
            role_col = next((c["c"] for c in tabs[t] if _ROLE_COL.match(c["c"])), "")
            role_tab = t if role_col else ""
    member_tables = []
    if tenant or single_tenant:
        for t in sorted(tabs, key=len):
            if t in (tenant, user, membership) or any(p["table"] == t for p in products):
                continue
            names = set(cols[t])
            ucol = next((c["c"] for c in tabs[t] if c["c"].lower() in ("userid", "user_id")), "")
            if ucol and (tenant_col(t) or not tenant) and _MEMBER_RX.search(_core(t)) and len(names) <= 20 and not _TXN_TABLE.search(t):
                member_tables.append({"table": t, "tenant_col": tenant_col(t), "user_col": ucol})
                if len(member_tables) >= 2:
                    break
    return {"tenant": tenant, "tenant_core": tcore, "user": user, "membership": membership,
            "products": products, "satellites": sats, "role_col": role_col,
            "role_table": role_tab if role_col else "", "member_tables": member_tables}


_TXN_TABLE = re.compile(r"(?i)cart|basket|order|invoice|payment|transaction|checkout|refund|coupon|receipt|"
                        r"purchase|subscription|wallet|ledger|_CAR_|_ORD_|_PAY_|_TRA_")


def _price_table(product: str, cols: dict, tabs: dict) -> dict:
    """{table, col, fk} of the price rows of a product table, or {} (price on the row itself)."""
    pc = _core(product)
    if any(_PRICE_COL.match(c) for c in cols[product]):
        return {"table": product, "col": next(c["c"] for c in cols[product].values() if _PRICE_COL.match(c["c"])), "fk": ""}
    for t in sorted(tabs, key=len):
        if t == product or _TXN_TABLE.search(t):     # a cart / order line is not the product's price
            continue
        pcol = next((c["c"] for c in cols[t].values() if _PRICE_COL.match(c["c"])), "")
        fk = next((c["c"] for c in cols[t].values() if _matches(pc, _fk_name_core(c["c"]))), "")
        if pcol and fk:
            return {"table": t, "col": pcol, "fk": fk}
    return {}


# ── values ───────────────────────────────────────────────────────────────────
def _q(engine: str, name: str) -> str:
    parts = name.split(".")
    if engine == "sqlserver":
        return ".".join(f"[{p}]" for p in parts)
    return ".".join('"%s"' % p for p in parts)


def _lit(engine: str, v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return ("1" if v else "0") if engine == "sqlserver" else ("TRUE" if v else "FALSE")
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, _Raw):
        return v.sql
    s = str(v).replace("'", "''")
    return ("N'%s'" % s) if engine == "sqlserver" else ("'%s'" % s)


class _Raw:
    def __init__(self, sql: str):
        self.sql = sql


def _now(engine):
    return _Raw("SYSUTCDATETIME()" if engine == "sqlserver" else "NOW()")


def _value(engine: str, c: dict, role: str, ctx: dict):
    """Synthetic value for a column (None = leave NULL / default)."""
    n, ty = c["c"], (c.get("ty") or "").lower()
    ln = n.lower()
    is_bool = ty in ("bit", "boolean", "bool")
    is_num = ty in ("int", "bigint", "smallint", "tinyint", "integer", "numeric", "decimal", "money", "float",
                    "real", "double precision", "smallmoney")
    is_str = ty in ("nvarchar", "varchar", "nchar", "char", "text", "ntext", "character varying", "citext",
                    "character")
    is_date = "date" in ty or "time" in ty
    req = c.get("n") in ("NO", False, 0) and not c.get("d")
    if ctx.get("fk", {}).get(ln) is not None:
        return ctx["fk"][ln]
    if is_bool:
        if re.search(r"(?i)publish|active|enabled|visible|confirmed|approved|verified|public|live|open", n):
            return True
        if re.search(r"(?i)free|deleted|blocked|archiv|disabled|hidden|draft|locked|banned|test", n):
            return False
        return False if req else None
    if _PRICE_COL.match(n) and is_num:
        return ctx.get("price", 0)
    if re.search(r"(?i)currency", n) and is_str:
        return "usd"
    if is_str and _NAME_COL.match(n):
        return ctx.get("name") or "Squad test"
    if is_str and re.search(r"(?i)e?mail", n):
        return ctx.get("email") or "owner@squad.local"
    if is_str and re.search(r"(?i)^normalized(email|username)$", n):
        return (ctx.get("email") or "owner@squad.local").upper()
    if is_str and re.search(r"(?i)user_?name$", n):
        return ctx.get("email") or "owner@squad.local"
    if is_str and re.search(r"(?i)domain|host|subdomain", n):
        return ctx.get("host") or "localhost"
    if is_str and re.search(r"(?i)slug", n):
        return ctx.get("slug") or "squad-test"
    if is_str and re.search(r"(?i)description|summary|about|bio", n):
        return ctx.get("description") or "بيانات اختبار من Squad — Squad test data"
    if is_str and re.search(r"(?i)lang(uage)?$|locale|culture", n):
        return "ar"
    if is_str and re.search(r"(?i)color", n):
        return "#1d4ed8"
    if is_str and re.search(r"(?i)font", n):
        return "Cairo"
    if is_str and re.search(r"(?i)phone|mobile", n):
        return "+10000000000"
    if is_str and re.search(r"(?i)stamp$|^id$", n):
        return ctx.get("str_id") or "squad-local-0000"
    if not req:
        return None
    if is_str:
        return ""
    if is_num:
        return 0
    if is_date:
        return _now(engine)
    if ty in ("uniqueidentifier", "uuid"):
        return _Raw("NEWID()" if engine == "sqlserver" else "gen_random_uuid()")
    if ty in ("varbinary", "binary", "image", "bytea", "rowversion", "timestamp"):
        return None if ty in ("rowversion", "timestamp") else _Raw("0x" if engine == "sqlserver" else "'\\x'::bytea")
    if ty in ("json", "jsonb"):
        return "{}"
    return ""


def _insert(engine: str, table: str, columns: list, pk: list, ident: bool, row_ctx: dict, role: str,
            rec: dict | None = None) -> list:
    """rec (sq-draft r4): filled with {column: value} of the row (the owner's token reads its fields)."""
    names, vals = [], []
    for c in columns:
        if c.get("comp") or (c.get("ty") or "").lower() in ("rowversion", "timestamp"):
            continue
        if c["c"] in pk and row_ctx.get("id") is not None:
            v = row_ctx["id"]
        elif c.get("i") and _GATE_STATE["fk_ident"] and (row_ctx.get("fk") or {}).get(c["c"].lower()) is not None:
            # sq-draft r4: an identity column the seed must set (AspNetUsers.userId — the id the token and the
            # permission rows carry) gets its value explicitly instead of the database's next number
            v = row_ctx["fk"][c["c"].lower()]
            ident = True
        elif c.get("i"):           # identity without an explicit id: the database numbers it
            continue
        else:
            v = _value(engine, c, role, row_ctx)
        if v is None:
            continue
        if rec is not None and not isinstance(v, _Raw):
            rec[c["c"]] = v
        names.append(_q(engine, c["c"]))
        vals.append(_lit(engine, v))
    q = f"INSERT INTO {_q(engine, table)} ({', '.join(names)}) " + \
        ("OVERRIDING SYSTEM VALUE " if engine == "postgres" and ident else "") + f"VALUES ({', '.join(vals)})"
    out = []
    if engine == "sqlserver":
        out.append(f"ALTER TABLE {_q(engine, table)} NOCHECK CONSTRAINT ALL")
        if ident:
            # sq-draft r4: the seed runs on ONE connection — an insert that fails must not leave IDENTITY_INSERT on
            # (SQL Server allows it for one table per session: every later identity insert would fail too)
            out.append(f"SET IDENTITY_INSERT {_q(engine, table)} ON; BEGIN TRY {q}; END TRY BEGIN CATCH "
                       f"SET IDENTITY_INSERT {_q(engine, table)} OFF; THROW; END CATCH; SET IDENTITY_INSERT {_q(engine, table)} OFF")
        else:
            out.append(q)
    else:
        out.append(f"ALTER TABLE {_q(engine, table)} DISABLE TRIGGER ALL")
        out.append(q)
    return out


def _role_value(actor: dict, col: dict):
    """The value a role column gets for an actor ({"name", "value"} from actors.py): the code's
    value when the column's type fits it, else the name for a text column; None = leave it."""
    if not actor:
        return None
    ty = (col or {}).get("ty", "").lower()
    is_str = ty in ("nvarchar", "varchar", "nchar", "char", "text", "character varying", "citext", "character")
    v = actor.get("value")
    if is_str:
        return str(v) if isinstance(v, str) else str(actor.get("name") or v)
    if isinstance(v, int):
        return v
    return None


def no_tenant_reason(columns: list, roles: dict) -> str:
    """PURE. The seed failure said only "no tenant / owner entity found in the schema" — now it says
    what the introspection saw (tables, schemas, the user table) so a run can be read from its record."""
    tabs = tables_of(columns)
    schemas = sorted({(c.get("s") or "") for c in columns if c.get("s")} | {t.split(".")[0] for t in tabs if "." in t})
    return ("no tenant / owner entity found in the schema (%d tables%s; user table: %s)"
            % (len(tabs), (" in schemas " + ", ".join(schemas[:6])) if schemas else "",
               (roles or {}).get("user") or "none"))


# ── sq-draft r4: the owner passes the gates the back's code reads ──────────────
MODULE_BASE, GRANT_BASE, LINK_BASE = 1200, 1400, 1100
_GATE_STATE = {"fk_ident": False}      # set per plan(): identity columns with a seed value are inserted explicitly
_INT_TY = ("int", "bigint", "smallint", "tinyint", "integer", "numeric")
_PERM_RX = re.compile(r"(?i)permission|privilege|grant|access_?right|user_?right")
_MODULE_RX = re.compile(r"(?i)module|feature|screen|menu|resource|page|right|section|area")
_LEVEL_COL = re.compile(r"(?i)^(permission|level|access|right|privilege|permission_?level|access_?level|perm)$")


def _is_int(c: dict) -> bool:
    return (c.get("ty") or "").lower() in _INT_TY


def _jsonable(row: dict) -> dict:
    return {k: v for k, v in (row or {}).items() if v is None or isinstance(v, (str, int, float, bool))}


def _fk_target(fks: list, table: str, col: str) -> str:
    return next((f["rt"] for f in fks or [] if f.get("t") == table and str(f.get("c")).lower() == col.lower()), "")


def _grants(engine: str, tabs: dict, pks: dict, fks: list, grants: dict, user_table: str, ident, seed: dict) -> list:
    """The module rows the code's permission checks name + the OWNER's permission row (top level) for each.
    Permission table: a permission / privilege / grant table with a user column and a column that points
    (FK, else '<module>Id' naming) at a table with a name column."""
    names = [str(n) for n in grants.get("names") or [] if str(n).strip()]
    if not names:
        return []
    best = None
    for t in sorted(tabs, key=len):
        if not _PERM_RX.search(_core(t)) or t == user_table:
            continue
        cols = {c["c"].lower(): c for c in tabs[t]}
        ucol = next((c["c"] for c in tabs[t] if c["c"].lower() in ("userid", "user_id")), "")
        if not ucol:
            continue
        for c in tabs[t]:
            if c["c"] == ucol or c["c"] in (pks.get(t) or []):
                continue
            core = _fk_name_core(c["c"])
            target = _fk_target(fks, t, c["c"]) or next(
                (m for m in tabs if m not in (t, user_table) and core and _matches(_core(m), core)), "")
            if not target or target not in tabs or not _MODULE_RX.search(_core(target)):
                continue
            ncol = next((x["c"] for x in tabs[target] if _NAME_COL.match(x["c"])), "")
            if not ncol:
                continue
            lcol = next((x["c"] for x in tabs[t] if _LEVEL_COL.match(x["c"]) and x["c"] not in (ucol, c["c"])), "")
            best = (t, ucol, c["c"], target, lcol, cols)
            break
        if best:
            break
    if not best:
        return []
    pt, ucol, mcol, mt, lcol, pcols = best
    uval = USER_ID if _is_int(pcols[ucol.lower()]) else "u-%d" % USER_ID
    level = grants.get("level")
    st: list = []
    for i, n in enumerate(dict.fromkeys(names)):
        mid = MODULE_BASE + i
        st += _insert(engine, mt, tabs[mt], pks.get(mt) or [], ident(mt), {"id": mid, "name": n, "fk": {}}, "module")
        fk = {ucol.lower(): uval, mcol.lower(): mid}
        if lcol and level is not None:
            fk[lcol.lower()] = level
        row = {"fk": fk, "id": GRANT_BASE + i}       # an identity key needs its explicit value under IDENTITY_INSERT
        st += _insert(engine, pt, tabs[pt], pks.get(pt) or [], ident(pt), row, "grant")
    seed["grants"] = {"table": pt, "modules": mt, "count": len(dict.fromkeys(names)), "level": level}
    return st


def _linked_prices(engine: str, tabs: dict, pks: dict, fks: list, seed: dict, ident) -> list:
    """A priced record a seeded product links to through a join table (course ↔ extension package): one per
    product, so a list the journey reads for the product is not empty."""
    prods = seed.get("products") or []
    ptabs = list(dict.fromkeys(p["table"] for p in prods))
    st: list = []
    found = 0
    done: set = set()
    for pt in ptabs:
        pc = _core(pt)
        for j in sorted(tabs, key=lambda t: (len(tabs[t]), t)):
            if j in ptabs or j in done or len(tabs[j]) > 6 or _TXN_TABLE.search(j) or j.endswith("_Log"):
                continue
            jcol = next((c["c"] for c in tabs[j] if _fk_target(fks, j, c["c"]) == pt
                         or (_matches(pc, _fk_name_core(c["c"])) and c["c"].lower() != "id")), "")
            if not jcol:
                continue
            for c in tabs[j]:
                x = _fk_target(fks, j, c["c"])
                if c["c"] == jcol or not x or x == pt or x not in tabs or _TXN_TABLE.search(x):
                    continue
                pcol = next((y["c"] for y in tabs[x] if _PRICE_COL.match(y["c"])), "")
                if not pcol:
                    continue
                seeded_x = [q["id"] for q in prods if q["table"] == x]     # x is itself a seeded product table
                for k, p in enumerate([q for q in prods if q["table"] == pt][:2]):
                    if seeded_x:
                        xid = seeded_x[k % len(seeded_x)]
                    else:
                        xid = LINK_BASE + found * 10 + k
                        st += _insert(engine, x, tabs[x], pks.get(x) or [], ident(x),
                                      {"id": xid, "name": "تمديد ٣٠ يومًا — 30-day extension", "price": PRICES[0],
                                       "fk": {}}, "linked")
                    jrow = {"fk": {jcol.lower(): p["id"], c["c"].lower(): xid}, "id": LINK_BASE + 500 + found * 10 + k}
                    st += _insert(engine, j, tabs[j], pks.get(j) or [], ident(j), jrow, "link")
                    seed.setdefault("linked", []).append({"table": x, "id": xid, "via": j, "product": p["id"],
                                                          "price": PRICES[0]})
                found += 1
                done.add(j)
                break
            if found >= 12:      # every priced join of the product (which one a journey reads is not known here)
                return st
    return st


# ── sq-draft r5: the member's own records (enrollment incl. an EXPIRED one, its department / unit) ──────────
ENROLL_BASE, UNIT_ID = 1600, 970
_END_COL = re.compile(r"(?i)until|expir|(^|_)end|end(s|ed)?_?(at|on|date)?$|to_?end|valid_?to|due|deadline|finish")
_START_COL = re.compile(r"(?i)start|enrol|join|begin|purchas|created|added|subscribed")
_ON_FLAG = re.compile(r"(?i)assign|enrol|active|paid|valid|approved|confirmed|access|granted|subscribed")
_EXPIRED_FLAG = re.compile(r"(?i)expired|cancel|revoked|ended")
_UNIT_RX = re.compile(r"(?i)department|team|branch|division|section|cohort|batch|(^|_)unit")
_DATE_TY = ("date", "time")
# an enrollment may sit in a training / purchase table (MAS_TRA_Courses) — only money-movement tables are skipped
_NOT_ENROLL = re.compile(r"(?i)cart|basket|invoice|payment|checkout|refund|coupon|receipt|wallet|ledger|_CAR_|_PAY_")


def _days(engine: str, n: int):
    return _Raw(("DATEADD(day, %d, SYSUTCDATETIME())" % n) if engine == "sqlserver" else ("NOW() + INTERVAL '%d days'" % n))


def _target_of(tabs: dict, fks: list, table: str, col: str, skip: tuple = ()) -> str:
    """The table a column points at: its FK, else '<core>Id' naming."""
    t = _fk_target(fks, table, col)
    if t:
        return t
    core = _fk_name_core(col)
    if not core:
        return ""
    # the table core, else its last name segment ('MAS_B2B_Departments' → 'department': a digit in the prefix
    # keeps _core from stripping it, and AspNetUsers.departmentId has no FK — mainapp#7, sq-draft r5)
    return next((m for m in sorted(tabs, key=len) if m not in skip and m != table and _matches(_core(m), core)), "") \
        or next((m for m in sorted(tabs, key=len) if m not in skip and m != table
                 and _matches(_core(m.split(".")[-1].split("_")[-1]), core)), "")


def member_unit(tabs: dict, fks: list, user_table: str, pk: list, taken: set) -> dict:
    """PURE. {"col", "table"} — the user row's department / team / branch column (an int pointing at such a table),
    so a member that belongs to a unit of the tenant can be read by the code that asks for its unit."""
    for c in tabs.get(user_table, []):
        if c["c"] in pk or c["c"].lower() in taken or not _is_int(c) or not _fk_name_core(c["c"]):
            continue
        t = _target_of(tabs, fks, user_table, c["c"], (user_table,))
        if t and t in tabs and _UNIT_RX.search(_core(t)) and _UNIT_RX.search(c["c"]):
            return {"col": c["c"], "table": t}
    return {}


def _unit_row(engine: str, tabs: dict, pks: dict, unit: dict, ident) -> list:
    t = unit["table"]
    fk = {c["c"].lower(): TENANT_ID for c in tabs[t]
          if _is_int(c) and _fk_name_core(c["c"]) and _TENANT_RX.search(_fk_name_core(c["c"]))}
    return _insert(engine, t, tabs[t], pks.get(t) or [], ident(t),
                   {"id": UNIT_ID, "name": "قسم الاختبار — Squad test department", "fk": fk}, "unit")


def tenant_parents(tabs: dict, pks: dict, fks: list, seed: dict, tcore: str = "", skip: tuple = ()) -> list:
    """PURE. sq-draft r6: tables the owner's tenant column points at through a real FK
    other than the seeded tenant / user tables — [{"table", "col"}]. spec_22aec792: MAS_B2B_ADV_Sessions.companyId →
    MAS_B2B_Subscription.Id; the owner's company 7 had no subscription row, so the back's own insert of the chat
    session failed its FK (500) although the owner passed every gate."""
    core = str(seed.get("owner_tenant_core") or tcore or "")
    col = str(seed.get("owner_tenant_col") or "").lower()
    if not core and not col:
        return []
    out: list = []
    for f in fks or []:
        c, rt = str(f.get("c") or ""), str(f.get("rt") or "")
        if not rt or rt not in tabs or rt in skip or any(x["table"] == rt for x in out):
            continue
        if not (c.lower() == col or (core and _fk_name_core(c) == core)):
            continue
        ref = str(f.get("rc") or "") or ((pks.get(rt) or [""])[0])
        if not ref:
            continue
        out.append({"table": rt, "col": ref})
        if len(out) >= 6:
            break
    return out


def _tenant_parent_rows(engine: str, tabs: dict, pks: dict, parents: list, ident) -> list:
    st: list = []
    for p in parents:
        t = p["table"]
        pk = pks.get(t) or []
        fk = {c["c"].lower(): TENANT_ID for c in tabs[t]
              if _is_int(c) and c["c"] not in pk and _fk_name_core(c["c"]) and _TENANT_RX.search(_fk_name_core(c["c"]))}
        if p["col"] not in pk:
            fk[p["col"].lower()] = TENANT_ID
        st += _insert(engine, t, tabs[t], pk, ident(t) if p["col"] in pk else False,
                      {"id": TENANT_ID if p["col"] in pk else None, "name": "أكاديمية الاختبار — Squad Test", "fk": fk},
                      "tenant")
    return st


def _member_records(engine: str, tabs: dict, pks: dict, fks: list, seed: dict, ident, user_table: str) -> list:
    """The member's enrollment rows: a table with a column pointing at the member (its member-table row, e.g. the
    trainee, else its user) AND one pointing at a seeded product table → two rows: the first product with its access
    EXPIRED (end / until dates 30 days ago), the second active (30 days ahead). A journey about renewing / extending
    an expired product then reads real records instead of an empty answer."""
    mem = seed.get("member") or {}
    if not mem:
        return []
    holders = [(t, 960 + k) for k, t in enumerate(mem.get("tables") or [])]
    if user_table:
        holders.append((user_table, mem.get("user_key", MEMBER_ID)))
    prods: dict = {}
    for p in seed.get("products") or []:
        prods.setdefault(p["table"], []).append(p["id"])
    skip = set(prods) | {h for h, _ in holders} | {user_table}
    st: list = []
    n = 0

    def rank(t):        # an enrollment-looking table first: a valid-until / end date, an assigned / active flag
        cs = tabs[t]
        dates = [c for c in cs if any(x in (c.get("ty") or "").lower() for x in _DATE_TY)]
        return (not any(_END_COL.search(c["c"]) for c in dates),
                not any(_ON_FLAG.search(c["c"]) for c in cs if (c.get("ty") or "").lower() in ("bit", "boolean", "bool")),
                len(cs), t)
    for j in sorted(tabs, key=rank):
        if j in skip or _NOT_ENROLL.search(j) or j.endswith("_Log") or _PERM_RX.search(_core(j)):
            continue
        cols = tabs[j]
        hcol = hval = pcol = ptab = ""
        for c in cols:
            if c["c"] in (pks.get(j) or []):
                continue
            tgt = _target_of(tabs, fks, j, c["c"])
            if not hcol:
                hv = next((v for h, v in holders if h == tgt), None)
                if hv is not None:
                    hcol, hval = c["c"], hv
                    continue
            if not pcol and tgt in prods:
                pcol, ptab = c["c"], tgt
        if not (hcol and pcol) or not any("date" in (c.get("ty") or "").lower() or "time" in (c.get("ty") or "").lower()
                                          for c in cols):
            continue        # an enrollment carries dates (when it started / until when it is valid)
        ids = prods[ptab]
        for k, (state, pid) in enumerate(((("expired", ids[0]),) + ((("active", ids[1]),) if len(ids) > 1 else ()))):
            fk: dict = {hcol.lower(): hval, pcol.lower(): pid}
            for c in cols:
                ty, ln = (c.get("ty") or "").lower(), c["c"].lower()
                if ln in fk or c["c"] in (pks.get(j) or []):
                    continue
                if any(x in ty for x in _DATE_TY):
                    if _END_COL.search(c["c"]):
                        fk[ln] = _days(engine, -30 if state == "expired" else 30)
                    elif _START_COL.search(c["c"]):
                        fk[ln] = _days(engine, -60)
                elif ty in ("bit", "boolean", "bool"):
                    if _EXPIRED_FLAG.search(c["c"]):
                        fk[ln] = state == "expired"
                    elif _ON_FLAG.search(c["c"]):
                        fk[ln] = True
            st += _insert(engine, j, cols, pks.get(j) or [], ident(j), {"id": ENROLL_BASE + n * 10 + k, "fk": fk},
                          "enrollment")
            seed.setdefault("member_records", []).append({"table": j, "product": pid, "state": state,
                                                          "holder": hcol})
            seed.setdefault("member_%s_product_id" % state, pid)
        n += 1
        if n >= 4:
            break
    return st


def plan(engine: str, columns: list, pks: dict, fks: list, roles: dict | None = None,
         owner_name: str = "أكاديمية الاختبار — Squad Test", actors: dict | None = None,
         single_tenant: bool = False, gates: dict | None = None) -> dict:
    """PURE. → {"roles", "statements": [sql...], "seed": {tenant_id, user_id, products, …}}
    actors (sq-journey-reach-actors, actors.from_code) = the owner / member roles of the code: a
    member user (MEMBER_ID) is seeded next to the owner with the member role (None = no member).
    gates: the owner passes the access gates the
    back's code reads — its tenant column filled in a one-owner schema, its role-like fields valued, the
    module permissions its checks ask for granted (owner only), priced records linked to the products."""
    gates = gates or {}
    _GATE_STATE["fk_ident"] = bool(gates)
    det = detect_roles(columns, pks, fks, single_tenant=single_tenant)
    roles = {**det, **(roles or {})} if roles else det
    tabs = tables_of(columns)
    st: list = []
    seed: dict = {"tenant_table": roles.get("tenant"), "user_table": roles.get("user")}
    solo = not roles.get("tenant") and single_tenant and bool(roles.get("user"))
    if not roles.get("tenant") and not solo:
        return {"roles": roles, "statements": [], "seed": seed,
                "error": no_tenant_reason(columns, roles) if single_tenant
                else "no tenant / owner entity found in the schema"}
    tcore = "" if solo else (roles.get("tenant_core") or _core(roles["tenant"]))

    def ident(t):
        return any(c.get("i") for c in tabs.get(t, []) if c["c"] in (pks.get(t) or []))

    def fkmap(t, extra=None):
        m = {}
        for c in tabs.get(t, []):
            core = _fk_name_core(c["c"])
            if _matches(tcore, core) and c["c"].lower() != "id":
                m[c["c"].lower()] = TENANT_ID
            elif core in ("user", "owner", "created_by", "createdby", "author", "instructor"):
                m[c["c"].lower()] = USER_ID if "int" in (c.get("ty") or "") or "num" in (c.get("ty") or "") \
                    else ("u-%d" % USER_ID if (c.get("ty") or "").lower() in ("nvarchar", "varchar", "text") else None)
        m.update(extra or {})
        return {k: v for k, v in m.items() if v is not None}
    if solo:      # one product = one owner: the owner is the first user (its role below), no tenant row
        seed["single_tenant"] = True
    else:
        t = roles["tenant"]
        st += _insert(engine, t, tabs[t], pks.get(t) or [], ident(t),
                      {"id": TENANT_ID, "name": owner_name, "fk": {}}, "tenant")
        seed["tenant_id"] = TENANT_ID
    role_col, role_tab = roles.get("role_col") or "", roles.get("role_table") or ""
    rcol = next((c for c in tabs.get(role_tab, []) if c["c"] == role_col), {}) if role_col else {}
    owner_role = _role_value((actors or {}).get("owner") or {}, rcol) if actors is not None else None
    member_role = _role_value((actors or {}).get("member") or {}, rcol) if actors is not None else None
    u = roles.get("user")
    if u:
        ucols = {c["c"].lower(): c for c in tabs[u]}
        pk = pks.get(u) or []
        pk_is_str = bool(pk) and (ucols.get(pk[0].lower(), {}).get("ty") or "").lower() in ("nvarchar", "varchar", "text", "character varying")
        extra = {}
        if "userid" in ucols and (pk and pk[0].lower() != "userid"):
            extra["userid"] = USER_ID            # domain id beside the identity key (AspNetUsers.userId)
        if role_tab == u and owner_role is not None:
            extra[role_col.lower()] = owner_role
        tenant_extra = {}
        if gates.get("tenant_cols") and solo:      # sq-draft r4: the owner's company / academy column (no tenant table)
            for c in tabs[u]:
                core = _fk_name_core(c["c"])
                if core and _TENANT_RX.search(core) and c["c"] not in pk and _is_int(c):
                    tenant_extra[c["c"].lower()] = TENANT_ID
                    seed.setdefault("owner_tenant_col", c["c"])
                    seed.setdefault("owner_tenant_core", core)
        extra.update({k: v for k, v in tenant_extra.items() if k not in extra})
        for k, v in (gates.get("owner_values") or {}).items():      # role-like fields its token carries
            if str(k).lower() in ucols and str(k).lower() not in extra:
                extra[str(k).lower()] = v
        owner_row: dict = {}
        st += _insert(engine, u, tabs[u], pk, ident(u),
                      {"id": ("u-%d" % USER_ID) if pk_is_str else USER_ID, "name": "Squad Owner",
                       "email": "owner@squad.local", "str_id": "squad-%d" % USER_ID,
                       "fk": fkmap(u, extra)}, "user", rec=owner_row)
        if gates:
            seed["owner_row"] = _jsonable(owner_row)
        seed["user_id"] = USER_ID
        seed["user_key"] = ("u-%d" % USER_ID) if pk_is_str else USER_ID
        if actors is not None:          # the member / end-user: its own login, same tenant
            mextra = {k: v for k, v in extra.items() if k != role_col.lower()
                      and k not in {str(x).lower() for x in (gates.get("owner_values") or {})}}
            if "userid" in mextra:
                mextra["userid"] = MEMBER_ID
            unit = member_unit(tabs, fks, u, pk, set(mextra)) if gates.get("member_records") else {}
            if unit:            # sq-draft r5: the member belongs to a department / unit of the tenant
                mextra[unit["col"].lower()] = UNIT_ID
            if role_tab == u and member_role is not None:
                mextra[role_col.lower()] = member_role
            member_row: dict = {}
            member_stmts = _insert(engine, u, tabs[u], pk, ident(u),
                                   {"id": ("u-%d" % MEMBER_ID) if pk_is_str else MEMBER_ID, "name": MEMBER_NAME,
                                    "email": MEMBER_EMAIL, "str_id": "squad-%d" % MEMBER_ID,
                                    "fk": fkmap(u, mextra)}, "user", rec=member_row)
            seed["member"] = {"user_id": MEMBER_ID, "user_key": ("u-%d" % MEMBER_ID) if pk_is_str else MEMBER_ID,
                              "email": MEMBER_EMAIL, "name": MEMBER_NAME,
                              "role": str(((actors or {}).get("member") or {}).get("name") or "member")}
            seed["member_user_id"] = MEMBER_ID
            if gates:
                seed["member"]["row"] = _jsonable(member_row)
            if unit:
                member_stmts = _unit_row(engine, tabs, pks, unit, ident) + member_stmts
                seed["member"]["unit"] = {**unit, "id": UNIT_ID}
    mb = roles.get("membership")
    if mb:
        orole = {role_col.lower(): owner_role} if role_tab == mb and owner_role is not None else {}
        mfk = fkmap(mb, {"userid": USER_ID, "user_id": USER_ID, "role": 1, "roleid": 1, **orole})
        st += _insert(engine, mb, tabs[mb], [p for p in (pks.get(mb) or []) if p.lower() not in mfk], False,
                      {"fk": mfk}, "membership")
    if u and actors is not None:
        st += member_stmts
        if mb:
            mrole = {role_col.lower(): member_role} if role_tab == mb and member_role is not None else {}
            mfk = fkmap(mb, {"userid": MEMBER_ID, "user_id": MEMBER_ID, **mrole})
            st += _insert(engine, mb, tabs[mb], [p for p in (pks.get(mb) or []) if p.lower() not in mfk], False,
                          {"fk": mfk}, "membership")
        for k, mt in enumerate(roles.get("member_tables") or []):
            t2 = mt["table"]
            tfk = fkmap(t2, {mt["user_col"].lower(): MEMBER_ID})
            st += _insert(engine, t2, tabs[t2], pks.get(t2) or [], ident(t2),
                          {"id": 960 + k, "name": MEMBER_NAME, "email": MEMBER_EMAIL, "fk": tfk}, "member")
            seed.setdefault("member", {}).setdefault("tables", []).append(t2)
    seed["products"] = []
    for i, p in enumerate(roles.get("products") or []):
        pt = p["table"]
        pid = PRODUCT_IDS[i % len(PRODUCT_IDS)] + 10 * (i // len(PRODUCT_IDS))
        names = ["دورة التصوير الاحترافي — Photography course", "برنامج الإرشاد المتقدم — Advanced mentoring"]
        for j in range(2):
            rid = pid + j
            price = PRICES[j]
            st += _insert(engine, pt, tabs[pt], pks.get(pt) or [], ident(pt),
                          {"id": rid, "name": names[j], "price": price, "fk": fkmap(pt)}, "product")
            pr = p.get("price") or {}
            if pr.get("table") and pr["table"] != pt:
                st += _insert(engine, pr["table"], tabs[pr["table"]],
                              [k for k in (pks.get(pr["table"]) or []) if k.lower() != pr["fk"].lower()],
                              False, {"price": price, "fk": {**fkmap(pr["table"]), pr["fk"].lower(): rid}}, "price")
            seed["products"].append({"table": pt, "id": rid, "price": price, "name": names[j]})
    if gates.get("linked_prices", True) and gates:     # sq-draft r4: priced records the products link to
        st += _linked_prices(engine, tabs, pks, fks, seed, ident)
    if gates.get("grants") and u:                       # sq-draft r4: the owner's module permissions
        st += _grants(engine, tabs, pks, fks, gates["grants"], u, ident, seed)
    if gates.get("allow_lists"):
        seed["allow_lists"] = list(gates["allow_lists"])[:12]
    if gates.get("tenant_parents"):                     # sq-draft r6: rows the owner's tenant column points at
        parents = tenant_parents(tabs, pks, fks, seed, tcore, skip=tuple(x for x in (roles.get("tenant"), u) if x))
        if parents:
            st += _tenant_parent_rows(engine, tabs, pks, parents, ident)
            seed["tenant_parents"] = ["%s.%s=%d" % (p["table"], p["col"], TENANT_ID) for p in parents]
    if gates.get("member_records") and u and actors is not None:     # sq-draft r5: the member's enrollments
        st += _member_records(engine, tabs, pks, fks, seed, ident, u)
    seed["satellites"] = []
    sat_ids: dict = {}
    for k, s in enumerate(roles.get("satellites") or []):
        stb = s["table"]
        sid = SAT_BASE + k
        extra = {}
        if s.get("parent") and s["parent"] in sat_ids:
            extra[s["parent_col"].lower()] = sat_ids[s["parent"]]
        st += _insert(engine, stb, tabs[stb], pks.get(stb) or [], ident(stb),
                      {"id": sid, "name": owner_name, "host": "localhost", "fk": fkmap(stb, extra)}, "satellite")
        sat_ids[stb] = sid
        seed["satellites"].append({"table": stb, "id": sid})
        # sq-e2e r7: {seed.website_id} / {seed.site_id} — a journey step can send the seeded row's id
        core = _core(stb)
        for alias in [core] + (["site"] if core.endswith("site") else []):
            if re.match(r"^[a-z]\w*$", alias):
                seed.setdefault(alias + "_id", sid)
    return {"roles": roles, "statements": st, "seed": seed}


def claims_for(claim_names: list, seed: dict, tenant_core: str = "", actor: str = "owner",
               values: dict | None = None) -> dict:
    """JWT claims for the synthetic owner (or, actor="member", the seeded member) from the claim
    names the back reads; values = code-derived values for other claims (the tenant's plan, sq-e2e r8)."""
    mem = (seed.get("member") or {}) if actor == "member" else {}
    uid = mem.get("user_id", MEMBER_ID) if actor == "member" else seed.get("user_id", USER_ID)
    out = {}
    for n in claim_names or []:
        ln = n.lower().replace("-", "_")
        last = ln.replace(":", "_").split("/")[-1]
        core = _fk_name_core(last)
        if tenant_core and _matches(tenant_core, core):
            out[n] = str(seed.get("tenant_id", TENANT_ID))
        elif core in ("user", "uid") or ln in ("user_id", "userid", "uid"):
            out[n] = str(uid)
        elif ln in ("email",) or last == "emailaddress":
            out[n] = MEMBER_EMAIL if actor == "member" else "owner@squad.local"
        elif ln in ("name",):
            out[n] = MEMBER_NAME if actor == "member" else "Squad Owner"
        elif actor == "member" and last in ("role", "roles", "user_role", "userrole") and mem.get("role"):
            out[n] = str(mem["role"])
        elif (values or {}).get(n):
            out[n] = str(values[n])
    return out


INTROSPECT = {
    "sqlserver": {
        "columns": (
            "SELECT c.TABLE_SCHEMA s, c.TABLE_NAME t, c.COLUMN_NAME c, c.DATA_TYPE ty, c.IS_NULLABLE n, "
            "CASE WHEN c.COLUMN_DEFAULT IS NULL THEN 0 ELSE 1 END d, "
            "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(c.TABLE_SCHEMA)+'.'+QUOTENAME(c.TABLE_NAME)), c.COLUMN_NAME, 'IsIdentity') i, "
            "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(c.TABLE_SCHEMA)+'.'+QUOTENAME(c.TABLE_NAME)), c.COLUMN_NAME, 'IsComputed') comp "
            "FROM INFORMATION_SCHEMA.COLUMNS c JOIN INFORMATION_SCHEMA.TABLES tb ON tb.TABLE_SCHEMA = c.TABLE_SCHEMA "
            "AND tb.TABLE_NAME = c.TABLE_NAME WHERE tb.TABLE_TYPE = 'BASE TABLE' AND c.TABLE_SCHEMA = 'dbo' "
            "ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION"),
        "pks": (
            "SELECT k.TABLE_NAME t, k.COLUMN_NAME c FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE k ON k.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "AND k.TABLE_SCHEMA = tc.TABLE_SCHEMA WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' AND tc.TABLE_SCHEMA = 'dbo'"),
        "fks": (
            "SELECT OBJECT_NAME(f.parent_object_id) t, COL_NAME(fc.parent_object_id, fc.parent_column_id) c, "
            "OBJECT_NAME(f.referenced_object_id) rt, COL_NAME(fc.referenced_object_id, fc.referenced_column_id) rc "
            "FROM sys.foreign_keys f JOIN sys.foreign_key_columns fc ON fc.constraint_object_id = f.object_id"),
    },
    "postgres": {
        "columns": (
            "SELECT c.table_schema s, c.table_name t, c.column_name c, c.data_type ty, c.is_nullable n, "
            "CASE WHEN c.column_default IS NULL THEN 0 ELSE 1 END d, "
            "CASE WHEN c.is_identity = 'YES' OR c.column_default LIKE 'nextval%' THEN 1 ELSE 0 END i, "
            "CASE WHEN c.is_generated = 'ALWAYS' THEN 1 ELSE 0 END comp "
            "FROM information_schema.columns c JOIN information_schema.tables tb ON tb.table_schema = c.table_schema "
            "AND tb.table_name = c.table_name WHERE tb.table_type = 'BASE TABLE' AND c.table_schema = 'public' "
            "ORDER BY c.table_name, c.ordinal_position"),
        "pks": (
            "SELECT k.table_name t, k.column_name c FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage k ON k.constraint_name = tc.constraint_name "
            "AND k.table_schema = tc.table_schema WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = 'public'"),
        "fks": (
            "SELECT kcu.table_name t, kcu.column_name c, ccu.table_name rt, ccu.column_name rc "
            "FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu "
            "ON tc.constraint_name = kcu.constraint_name JOIN information_schema.constraint_column_usage ccu "
            "ON ccu.constraint_name = tc.constraint_name WHERE tc.constraint_type = 'FOREIGN KEY'"),
    },
}


# sq-draft 2026-11-20: the same three reads over EVERY user schema;
# a table outside the default schema (dbo / public) is named "<schema>.<table>". Used only when the
# default-schema read finds no tenant table (a DbContext with HasDefaultSchema("x") put every table
# outside dbo, so the dbo-only read saw nothing).
_MS_T = "CASE WHEN {s} = 'dbo' THEN {t} ELSE {s} + '.' + {t} END"
_PG_T = "CASE WHEN {s} = 'public' THEN {t} ELSE {s} || '.' || {t} END"
INTROSPECT_ALL = {
    "sqlserver": {
        "columns": (
            "SELECT c.TABLE_SCHEMA s, " + _MS_T.format(s="c.TABLE_SCHEMA", t="c.TABLE_NAME") + " t, "
            "c.COLUMN_NAME c, c.DATA_TYPE ty, c.IS_NULLABLE n, "
            "CASE WHEN c.COLUMN_DEFAULT IS NULL THEN 0 ELSE 1 END d, "
            "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(c.TABLE_SCHEMA)+'.'+QUOTENAME(c.TABLE_NAME)), c.COLUMN_NAME, 'IsIdentity') i, "
            "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(c.TABLE_SCHEMA)+'.'+QUOTENAME(c.TABLE_NAME)), c.COLUMN_NAME, 'IsComputed') comp "
            "FROM INFORMATION_SCHEMA.COLUMNS c JOIN INFORMATION_SCHEMA.TABLES tb ON tb.TABLE_SCHEMA = c.TABLE_SCHEMA "
            "AND tb.TABLE_NAME = c.TABLE_NAME WHERE tb.TABLE_TYPE = 'BASE TABLE' "
            "AND c.TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest') AND c.TABLE_SCHEMA NOT LIKE 'db[_]%' "
            "ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION"),
        "pks": (
            "SELECT " + _MS_T.format(s="k.TABLE_SCHEMA", t="k.TABLE_NAME") + " t, k.COLUMN_NAME c "
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE k ON k.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "AND k.TABLE_SCHEMA = tc.TABLE_SCHEMA WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            "AND tc.TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest')"),
        "fks": (
            "SELECT " + _MS_T.format(s="OBJECT_SCHEMA_NAME(f.parent_object_id)", t="OBJECT_NAME(f.parent_object_id)") + " t, "
            "COL_NAME(fc.parent_object_id, fc.parent_column_id) c, "
            + _MS_T.format(s="OBJECT_SCHEMA_NAME(f.referenced_object_id)", t="OBJECT_NAME(f.referenced_object_id)") + " rt, "
            "COL_NAME(fc.referenced_object_id, fc.referenced_column_id) rc "
            "FROM sys.foreign_keys f JOIN sys.foreign_key_columns fc ON fc.constraint_object_id = f.object_id"),
    },
    "postgres": {
        "columns": (
            "SELECT c.table_schema s, " + _PG_T.format(s="c.table_schema", t="c.table_name") + " t, "
            "c.column_name c, c.data_type ty, c.is_nullable n, "
            "CASE WHEN c.column_default IS NULL THEN 0 ELSE 1 END d, "
            "CASE WHEN c.is_identity = 'YES' OR c.column_default LIKE 'nextval%' THEN 1 ELSE 0 END i, "
            "CASE WHEN c.is_generated = 'ALWAYS' THEN 1 ELSE 0 END comp "
            "FROM information_schema.columns c JOIN information_schema.tables tb ON tb.table_schema = c.table_schema "
            "AND tb.table_name = c.table_name WHERE tb.table_type = 'BASE TABLE' "
            "AND c.table_schema NOT IN ('pg_catalog', 'information_schema') AND left(c.table_schema, 3) <> 'pg_' "
            "ORDER BY c.table_schema, c.table_name, c.ordinal_position"),
        "pks": (
            "SELECT " + _PG_T.format(s="k.table_schema", t="k.table_name") + " t, k.column_name c "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage k ON k.constraint_name = tc.constraint_name "
            "AND k.table_schema = tc.table_schema WHERE tc.constraint_type = 'PRIMARY KEY' "
            "AND tc.table_schema NOT IN ('pg_catalog', 'information_schema')"),
        "fks": (
            "SELECT " + _PG_T.format(s="kcu.table_schema", t="kcu.table_name") + " t, kcu.column_name c, "
            + _PG_T.format(s="ccu.table_schema", t="ccu.table_name") + " rt, ccu.column_name rc "
            "FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu "
            "ON tc.constraint_name = kcu.constraint_name JOIN information_schema.constraint_column_usage ccu "
            "ON ccu.constraint_name = tc.constraint_name WHERE tc.constraint_type = 'FOREIGN KEY'"),
    },
}


def normalize(engine: str, columns: list, pks: list, fks: list) -> tuple:
    cols = [{**c, "i": int(c.get("i") or 0), "comp": int(c.get("comp") or 0), "d": int(c.get("d") or 0)} for c in columns]
    pkd: dict = {}
    for r in pks:
        pkd.setdefault(r["t"], []).append(r["c"])
    return cols, pkd, [dict(f) for f in fks]


# ── the .NET schema/seed tool (generated per project; never written into the repo) ──
def dotnet_tool(*, context_class: str, context_ns: str, data_csproj_rel: str, tfm: str, engine: str) -> dict:
    """{'tool.csproj', 'Program.cs'} source of the schema + SQL tool for an EF Core project."""
    use = {"sqlserver": "UseSqlServer", "postgres": "UseNpgsql"}[engine]
    conn_ns = {"sqlserver": "Microsoft.Data.SqlClient", "postgres": "Npgsql"}[engine]
    conn_cls = {"sqlserver": "SqlConnection", "postgres": "NpgsqlConnection"}[engine]
    cmd_cls = {"sqlserver": "SqlCommand", "postgres": "NpgsqlCommand"}[engine]
    csproj = (
        '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n    <OutputType>Exe</OutputType>\n'
        f'    <TargetFramework>{tfm}</TargetFramework>\n    <ImplicitUsings>enable</ImplicitUsings>\n'
        '    <Nullable>disable</Nullable>\n    <NoWarn>$(NoWarn);CS8632;NU1701;NU1608;NU1603;CS0618</NoWarn>\n'
        '    <TreatWarningsAsErrors>false</TreatWarningsAsErrors>\n  </PropertyGroup>\n'
        f'  <ItemGroup>\n    <ProjectReference Include="{data_csproj_rel}" />\n  </ItemGroup>\n</Project>\n')
    prog = (
        "// Squad journey tool — creates the throwaway DB schema from the project's own EF Core model\n"
        "// and runs SQL batches for the synthetic seed. Generated per run; never committed.\n"
        "using System.Text.Json;\nusing Microsoft.EntityFrameworkCore;\nusing Microsoft.EntityFrameworkCore.Infrastructure;\n"
        "using Microsoft.EntityFrameworkCore.Migrations;\nusing Microsoft.EntityFrameworkCore.Migrations.Operations;\n"
        f"using {conn_ns};\nusing {context_ns};\n\n"
        "var cs = Environment.GetEnvironmentVariable(\"SQJ_CONN\");\n"
        "var cmd = args.Length > 0 ? args[0] : \"\";\n"
        f"{context_class} Ctx() => new {context_class}(new DbContextOptionsBuilder<{context_class}>()"
        f".{use}(cs, o => o.CommandTimeout(900)).Options);\n"
        "if (cmd == \"create\") {\n"
        "    var mode = args.Length > 1 ? args[1] : \"migrate\";\n"
        "    if (mode == \"migrate\") {\n"
        "        try { using var db = Ctx(); db.Database.Migrate(); Console.WriteLine(\"SQJ schema=migrations\"); return 0; }\n"
        "        catch (Exception ex) {\n"
        "            var m = ex.GetBaseException().Message.Replace(\"\\n\", \" \");\n"
        "            Console.WriteLine(\"SQJ migrate_failed \" + (m.Length > 400 ? m.Substring(0, 400) : m));\n"
        "        }\n"
        "    }\n"
        "    using (var db = Ctx()) { db.Database.EnsureDeleted(); db.Database.EnsureCreated(); }\n"
        "    Console.WriteLine(\"SQJ schema=model\");\n"
        "    // the model has the schema but not the reference data the migrations ship (template\n"
        "    // catalogues, lookup rows): replay every migration's DATA operations, oldest first,\n"
        "    // each on its own — one that no longer fits the final schema is skipped and counted.\n"
        "    int dok = 0, dbad = 0;\n"
        "    try {\n"
        "        using var db = Ctx();\n"
        "        var asm = db.GetService<IMigrationsAssembly>(); var gen = db.GetService<IMigrationsSqlGenerator>();\n"
        "        var cn = db.Database.GetDbConnection(); cn.Open();\n"
        "        foreach (var kv in asm.Migrations.OrderBy(k => k.Key)) {\n"
        "            Migration mig;\n"
        "            try { mig = asm.CreateMigration(kv.Value, db.Database.ProviderName); } catch { dbad++; continue; }\n"
        "            foreach (var op in mig.UpOperations.Where(o => o is InsertDataOperation || o is UpdateDataOperation\n"
        "                     || o is DeleteDataOperation || (o is SqlOperation s && System.Text.RegularExpressions.Regex.IsMatch(\n"
        "                        s.Sql, @\"(?i)\\b(insert|update|merge|delete)\\b\")))) {\n"
        "                try {\n"
        "                    foreach (var mc in gen.Generate(new List<MigrationOperation> { op }, db.Model)) {\n"
        "                        using var c = cn.CreateCommand(); c.CommandText = mc.CommandText; c.CommandTimeout = 300;\n"
        "                        c.ExecuteNonQuery(); }\n"
        "                    dok++;\n"
        "                } catch { dbad++; }\n"
        "            }\n"
        "        }\n"
        "    } catch (Exception ex) { Console.WriteLine(\"SQJ data_replay_failed \" + ex.GetBaseException().Message.Split('\\n')[0]); }\n"
        "    Console.WriteLine($\"SQJ data_ops ok={dok} skipped={dbad}\");\n"
        "    return 0;\n}\n"
        "if (cmd == \"sql\") {\n"
        "    // args[1] = JSON file [{\"sql\": \"...\", \"query\": true|false, \"tag\": \"...\"}]\n"
        "    var items = JsonSerializer.Deserialize<List<Dictionary<string, JsonElement>>>(File.ReadAllText(args[1]));\n"
        f"    using var cn = new {conn_cls}(cs); cn.Open();\n"
        "    int fails = 0;\n"
        "    foreach (var it in items) {\n"
        "        var sql = it[\"sql\"].GetString(); var q = it.ContainsKey(\"query\") && it[\"query\"].GetBoolean();\n"
        "        var tag = it.ContainsKey(\"tag\") ? it[\"tag\"].GetString() : \"\";\n"
        "        try {\n"
        f"            using var c = new {cmd_cls}(sql, cn); c.CommandTimeout = 600;\n"
        "            if (!q) { var n = c.ExecuteNonQuery(); Console.WriteLine(JsonSerializer.Serialize(new { tag, ok = true, rows = n })); continue; }\n"
        "            using var rd = c.ExecuteReader(); var rows = new List<Dictionary<string, object>>();\n"
        "            while (rd.Read()) { var row = new Dictionary<string, object>();\n"
        "                for (int i = 0; i < rd.FieldCount; i++) row[rd.GetName(i)] = rd.IsDBNull(i) ? null : rd.GetValue(i);\n"
        "                rows.Add(row); }\n"
        "            Console.WriteLine(JsonSerializer.Serialize(new { tag, ok = true, rows }));\n"
        "        } catch (Exception ex) { fails++; var m = ex.GetBaseException().Message.Replace(\"\\n\", \" \");\n"
        "            Console.WriteLine(JsonSerializer.Serialize(new { tag, ok = false, error = m.Length > 300 ? m.Substring(0, 300) : m })); }\n"
        "    }\n    return fails == 0 ? 0 : 3;\n}\n"
        "Console.Error.WriteLine(\"usage: create [migrate|model] | sql <file.json>\");\nreturn 2;\n")
    return {"tool.csproj": csproj, "Program.cs": prog}


def parse_tool_lines(out: str) -> list:
    rows = []
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if ln.startswith("{") and '"tag"' in ln:
            try:
                rows.append(json.loads(ln))
            except ValueError:
                debug("ignored %s (seed.py:504)" % sys.exc_info()[0].__name__)
                continue
    return rows


__all__ = ["detect_roles", "plan", "claims_for", "INTROSPECT", "normalize", "dotnet_tool",
           "parse_tool_lines", "TENANT_ID", "USER_ID", "MEMBER_ID"]
