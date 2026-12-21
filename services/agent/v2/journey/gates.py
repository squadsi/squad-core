"""v2/journey/gates.py — the seeded owner passes the access gates the back's own code reads
(sq-draft r4, owner 2026-11-20).

Live on c25dd11c, spec_22aec792 (Example superagent#57 + v1API#452 + Studyportal#256, the Advisor) walked
1/2: the owner's GET /api/advisor/options -> 403 {"code": "FORBIDDEN"}; mainapp#7's Panel page logged the
injected login out after GET /api/users/test -> 401. The back's gates (AdvisorAccessGuard, testLogin) read:

  * the token's claims BY POSITION — Constants.getClaimFromRequest: identity.Claims.ElementAt(1) = user id,
    (3) = group, (5) = company … in the order the back's own generateJwtToken writes them (name, iden, sub,
    group, departmentId, companyId, bsuper, bown). The locally minted token put sub / iat / nbf / exp first
    and only the claims it could name a value for, so ElementAt(1) was "iat" and (5) the issuer.
  * a config allow-list — Advisor:AllowedCompanyIds (default 215): the seeded owner's company is not in it.
  * a permission row — isUserPermitted(userId, ["Admin", "Business", …], …): a MAS_DEF_Modules row named
    "Admin" + a MAS_DEF_Permissions row of the user; the seed had neither.

journey-access-gates (default on; =off -> as before), all read from the back's code, never a tenant value:
  1. claim_order(): a back that reads claims by position gets its token's claims in its own generator's
     order, first, each valued from the seeded user row's field the generator reads (user.userId -> 11,
     user.companyId -> the seeded company …); the standard fields (sub, iat, nbf, exp, iss, aud) follow.
  2. role_values(): a role-like user field the token carries (groupId) gets the value the code compares it
     with most often among those no access check of the code refuses ('if (groupId == 5 || groupId == 6)
     return null;' -> never 5 or 6).
  3. allow_list_keys(): config keys the code reads that allow-list tenants (AllowedCompanyIds,
     ENABLED_ACADEMY_IDS, TenantWhitelist …) are set to the seeded tenant's id in the throwaway config.
  4. grants(): the names the code's permission checks ask for (string arrays named *module* / *permission*
     / *feature* …) become rows of the schema's module table, and the OWNER (never the member) gets a
     permission row of the top level (the permission-level enum's Super / Full / Admin / All member) for each.

PURE / stdlib only (ships to CodeBuild with the rest of v2/journey); the flag is read agent-side.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import os
import re
import sys
import time
from typing import Optional

_SKIP_DIRS = {"node_modules", ".git", "bin", "obj", "dist", "build", "Migrations", "migrations", "wwwroot",
              "__pycache__", ".venv", "venv"}


def debug(msg: str) -> None:
    sys.stderr.write("gates: %s\n" % msg)


def on() -> bool:
    """journey-access-gates (default on). Agent side only (the flag store is absent on CodeBuild)."""
    return True


def texts(root: str, exts: tuple = (".cs",), limit: int = 4000) -> dict:
    """{relpath: text} of the back's sources (tests, builds, migrations skipped)."""
    out: dict = {}
    if not root or not os.path.isdir(root):
        return out
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in fns:
            if not f.endswith(exts) or re.search(r"(?i)(\.|_)(test|spec)s?\.\w+$|\.d\.ts$", f):
                continue
            rel = os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/")
            if re.search(r"(?i)(^|/)tests?(/|$)|\.tests?/", rel):
                continue
            try:
                with open(os.path.join(dp, f), encoding="utf-8", errors="replace") as fh:
                    out[rel] = fh.read(600_000)
            except OSError as e:
                debug("ignored %s (texts)" % type(e).__name__)
            if len(out) >= limit:
                return out
    return out


def _strip_comments(t: str) -> str:
    t = re.sub(r"/\*.*?\*/", " ", t, flags=re.S)
    return re.sub(r"(?m)^\s*//[^\n]*$", "", t)


# ── 1. claims read by position ───────────────────────────────────────────────
_POSITIONAL = re.compile(r"\.ElementAt\(\s*\d+\s*\)\s*\.Value|Claims\s*(?:\.ToArray\(\s*\)|\.ToList\(\s*\))\s*\[\s*\d+\s*\]")
_NEW_CLAIM = re.compile(r'new\s+Claim\s*\(\s*(?:"([^"]+)"|ClaimTypes\.(\w+))\s*,\s*([^;{}]{1,200}?)\)(?=\s*[,}\)])')


def positional(srcs: dict) -> bool:
    """The back reads the token's claims by index (Claims.ElementAt(3).Value, Claims.ToArray()[1])."""
    return any("Claim" in t and _POSITIONAL.search(_strip_comments(t)) for t in srcs.values())


def _field_of(expr: str) -> str:
    """'user.userId.ToString ()' -> 'userId'; 'user.Email' -> 'Email'; 'b2bSuper' -> ''."""
    m = re.match(r"\s*\(?\s*\w+\s*\.\s*([A-Za-z_]\w*)", expr or "")
    return m.group(1) if m and m.group(1) not in ("ToString", "Value") else ""


def claim_order(srcs: dict) -> list:
    """[{"name", "field"}] — the claims of the back's own token generator, in its order (the longest run of
    consecutive 'new Claim("x", user.Field)' entries of one initializer), when the back reads claims by
    position; [] otherwise (claims read by name need no order)."""
    if not positional(srcs):
        return []
    best: list = []
    for rel in sorted(srcs):
        t = _strip_comments(srcs[rel])
        if "new Claim" not in t:
            continue
        run: list = []
        prev_end = -1
        for m in _NEW_CLAIM.finditer(t):
            if prev_end < 0 or not re.fullmatch(r"[\s,]*", t[prev_end:m.start()]):
                if len(run) > len(best):
                    best = run
                run = []
            run.append({"name": m.group(1) or m.group(2), "field": _field_of(m.group(3))})
            prev_end = m.end() + 1          # past the Claim's closing parenthesis
        if len(run) > len(best):
            best = run
    return best if len(best) >= 3 else []


# ── 2. role-like user fields: a value no access check refuses ────────────────
_ROLE_FIELD = re.compile(r"(?i)group|role|type|level|kind|tier")
_REFUSE = re.compile(r"if\s*\(([^;{]{0,240}?)\)\s*(?:\{\s*)?return\s+(?:null\b|Forbid\b|Unauthorized\b|StatusCode\(\s*40[13]|"
                     r"new\s+ForbidResult|false\b)")


def role_values(srcs: dict, fields: list) -> dict:
    """{field: int} for the role-like fields (groupId, roleId, userType …): the value the code compares the
    field with most often ('groupId == 4') among those no access check refuses ('if (groupId == 5) return
    null;'). A field the code never compares with a number gets nothing."""
    out: dict = {}
    for f in fields or []:
        if not f or not _ROLE_FIELD.search(f):
            continue
        rx = re.compile(r"\b%s\s*==\s*(\d+)" % re.escape(f))
        cnt: collections.Counter = collections.Counter()
        refused: set = set()
        for t in srcs.values():
            if f not in t:
                continue
            t = _strip_comments(t)
            cnt.update(rx.findall(t))
            for m in _REFUSE.finditer(t):
                refused |= set(rx.findall(m.group(1)))
        ok = [n for n, _c in cnt.most_common() if n not in refused and int(n) > 0]
        if ok:
            out[f] = int(ok[0])
    return out


# ── 3. config allow-lists of tenants ─────────────────────────────────────────
_TENANT_WORD = r"(?:compan|academ|tenant|organi[sz]ation|org(?:s|id|_)|school|workspace|account|store|merchant|client)"
_ALLOW_KEY = re.compile(r"(?i)^(?:allow(?:ed)?|white_?(?:list(?:ed)?)?|permitted|enabled|beta|pilot)_?\w*?%s\w*$|"
                        r"^\w*?%s\w*?(?:allow|white|permit)\w*$" % (_TENANT_WORD, _TENANT_WORD))
_CFG_READ = re.compile(r'GetSection\(\s*"([\w:.\-]+)"\s*\)|(?:[Cc]onfig\w*|_config\w*)\s*\[\s*"([\w:.\-]+)"\s*\]|'
                       r'GetValue<[^>]+>\(\s*"([\w:.\-]+)"|process\.env\.([A-Za-z_]\w*)|'
                       r"(?:os\.getenv|os\.environ\.get)\(\s*[\"']([A-Za-z_]\w*)[\"']|os\.environ\[\s*[\"']([A-Za-z_]\w*)[\"']")


def allow_list_keys(srcs: dict) -> list:
    """Config keys the code reads whose last segment allow-lists tenants (Advisor:AllowedCompanyIds,
    ENABLED_ACADEMY_IDS, TenantWhitelist …)."""
    keys: list = []
    for t in srcs.values():
        for m in _CFG_READ.finditer(t):
            k = next((g for g in m.groups() if g), "")
            last = re.split(r"[:.]", k)[-1] if k else ""
            if last and _ALLOW_KEY.search(last) and k not in keys:
                keys.append(k)
    return keys[:12]


def allow_env(keys: list, value, kind: str = "dotnet") -> dict:
    """Env entries that put value in each allow-list: .NET gets the scalar (Split(',') readers) and element 0
    (GetChildren() / Get<int[]>() readers); Node / Python get the variable."""
    env: dict = {}
    for k in keys or []:
        if kind == "dotnet":
            base = k.replace(":", "__")
            env[base] = str(value)
            env[base + "__0"] = str(value)
        elif re.fullmatch(r"[A-Za-z_]\w*", k):
            env[k] = str(value)
    return env


# ── 4. permission grants for the owner ───────────────────────────────────────
_NAME_ARRAY = re.compile(r"\b(\w*(?:module|permission|feature|screen|menu|resource|privilege)\w*)\s*=\s*"
                         r"new\s*(?:string\s*)?\[\s*\]\s*\{([^{}]{0,4000})\}", re.I)
_LEVEL_ENUM = re.compile(r"\benum\s+(\w*(?:Permission|Access|Privilege)\w*)\s*(?::\s*\w+\s*)?\{([^{}]*)\}")
_TOP = re.compile(r"(?i)^(super\w*|full\w*|admin\w*|all|owner|manage\w*)$")
_LOW = re.compile(r"(?i)restrict|none|deny|denied|block|no_?access|forbid")


def _enum_members(body: str) -> list:
    out, nxt = [], 0
    for part in re.sub(r"//[^\n]*|\[[^\]]*\]", "", body).split(","):
        m = re.match(r"\s*([A-Za-z_]\w*)\s*(?:=\s*(-?\d+))?\s*$", part)
        if not m:
            continue
        v = int(m.group(2)) if m.group(2) is not None else nxt
        out.append((m.group(1), v))
        nxt = v + 1
    return out


def grants(srcs: dict) -> dict:
    """{"names": [module names the code's permission checks ask for], "level": top permission level} or {}."""
    names: list = []
    for t in srcs.values():
        if "new" not in t:
            continue
        for m in _NAME_ARRAY.finditer(_strip_comments(t)):
            for lit in re.findall(r'"([^"\\]{1,80})"', m.group(2)):
                if lit not in names:
                    names.append(lit)
    if not names:
        return {}
    top, fallback = None, None
    for t in srcs.values():
        if "enum " not in t:
            continue
        for m in _LEVEL_ENUM.finditer(t):
            mem = _enum_members(m.group(2))
            hit = [v for n, v in mem if _TOP.match(n)]
            if hit and top is None:
                top = hit[0]
            ok = [v for n, v in mem if not _LOW.search(n)]
            if ok and fallback is None:
                fallback = max(ok)
    level = top if top is not None else fallback
    return {"names": names[:120], **({"level": level} if level is not None else {})}


# ── the plan the runner's seed reads ─────────────────────────────────────────
def seed_gates(srcs: dict, auth: Optional[dict] = None) -> dict:
    """{"tenant_cols": True, "owner_values": {field: value}, "grants": {...}} for seed.plan(gates=…)."""
    fields = [c.get("field") for c in (auth or {}).get("claim_order") or [] if c.get("field")]
    out: dict = {"tenant_cols": True}
    rv = role_values(srcs, fields)
    if rv:
        out["owner_values"] = rv
    g = grants(srcs)
    if g:
        out["grants"] = g
    return out


# ── ordered token ────────────────────────────────────────────────────────────
def _str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "True" if v else "False"         # C# bool.ToString()
    return str(v)


def ordered_claims(order: list, row: Optional[dict], named: Optional[dict] = None) -> list:
    """[(name, value)] in the generator's order: the seeded row's value of the field the generator reads,
    else the named-claim value (seed.claims_for), else "" (the position must exist)."""
    low = {str(k).lower(): v for k, v in (row or {}).items()}
    named = named or {}
    out = []
    for c in order or []:
        n, f = c.get("name"), str(c.get("field") or "").lower()
        if not n:
            continue
        out.append((n, _str(low[f]) if f and low.get(f) is not None else _str(named.get(n, ""))))
    return out


def mint_ordered(secret: str, pairs: list, std: Optional[dict] = None, *, now: Optional[int] = None) -> str:
    """HS256 JWT whose payload starts with pairs IN ORDER, then sub (when absent), iat, nbf, exp, std."""
    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(now if now is not None else time.time())
    payload: dict = {}
    for k, v in pairs or []:
        payload.setdefault(k, v)
    payload.setdefault("sub", "1")
    for k, v in (("iat", now), ("nbf", now - 60), ("exp", now + 3600)):
        payload.setdefault(k, v)
    for k, v in (std or {}).items():
        payload.setdefault(k, v)
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(payload).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def owner_access(sd: dict) -> str:
    """The seed summary line the journey derivation reads: who the access gates let in (sq-draft r4 — the spec
    expected the seeded owner to be refused by 'Advisor:AllowedCompanyIds = 215' although its company was put in)."""
    bits = []
    if sd.get("allow_lists"):
        bits.append("the owner's tenant / company (id %s) IS in the allow-list(s) %s"
                    % (sd.get("tenant_id") or 7, ", ".join(sd["allow_lists"])))
    if (sd.get("grants") or {}).get("count"):
        bits.append("the owner holds every module permission the code checks; the member holds none")
    return "; ".join(bits)


def record_facts(ready: dict) -> dict:
    """What the seed did for the gates, for the journey record (names / ids only, never config values): the owner
    row's id / tenant / role fields, the grants, the linked rows, the product tables, the seed statements that
    failed (with the start of their SQL) — a 401 / 403 on the owner can then be read from the record."""
    sd = (ready or {}).get("seed") or {}
    row = sd.get("owner_row") or {}
    out: dict = {}
    if row:
        out["owner"] = {k: v for k, v in row.items()
                        if re.search(r"(?i)id$|group|role|type|admin|compan|academ|tenant", str(k)) and len(str(v)) <= 40}
    for k in ("grants", "owner_tenant_col"):
        if sd.get(k):
            out[k] = sd[k]
    if sd.get("linked"):
        out["linked"] = sorted({f"{x.get('via')}->{x.get('table')}" for x in sd["linked"]})[:12]
    if sd.get("products"):
        out["product_tables"] = sorted({str(p.get("table")) for p in sd["products"]})
    if sd.get("member_records"):        # sq-draft r5: the member's enrollments (one expired, one active)
        out["member_records"] = ["%s %s %s" % (x.get("table"), x.get("product"), x.get("state")) for x in sd["member_records"][:6]]
    if (sd.get("member") or {}).get("unit"):
        u = sd["member"]["unit"]
        out["member_unit"] = "%s.%s=%s" % (u.get("table"), u.get("col"), u.get("id"))
    if sd.get("tenant_parents"):        # sq-draft r6: rows the owner's tenant column points at
        out["tenant_parents"] = list(sd["tenant_parents"])[:6]
    if (sd.get("member") or {}).get("tables"):
        out["member_tables"] = list(sd["member"]["tables"])[:4]
    if (ready or {}).get("seed_failed"):
        out["seed_failed"] = [list(x)[:3] for x in ready["seed_failed"][:8]]
    return out


__all__ = ["on", "texts", "record_facts", "positional", "claim_order", "role_values", "allow_list_keys", "allow_env", "grants",
           "seed_gates", "ordered_claims", "mint_ordered"]
