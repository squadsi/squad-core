"""api/ops_v2/search.py — ⌘K global search (GET /api/admin/v2/search?q=).

Fans out by what was typed (IA.md): an id prefix (spec_ / ini_ / job_ /
tenant_) goes straight to that object; a phone fragment (≥ 3 digits) searches
identities, users and the inbound WAL (last 30 days) and returns MASKED
numbers with an opaque triage key; free text matches tenant, person, project
and spec titles. Results carry inline status badges ("no reply") so search
doubles as triage. Every group is bounded (LIMIT 6) and time-boxed.
"""
from __future__ import annotations

import re

from api.ops_v2 import _common as c

LIMIT = 6
_DIGITS = re.compile(r"\D+")
_PHONEISH = re.compile(r"[\d\s+()-]+")


def classify(q: str) -> dict:
    """Pure: what the operator typed → which groups to query."""
    s = (q or "").strip()
    low = s.lower()
    digits = _DIGITS.sub("", s)
    kinds = []
    for prefix, kind in (("spec_", "spec_id"), ("ini_", "project_id"), ("job_", "job_id"),
                         ("tenant_", "tenant_id"), ("t_", "tenant_id")):
        if low.startswith(prefix):
            kinds.append(kind)
            break
    phone_like = len(digits) >= 3 and bool(_PHONEISH.fullmatch(s))
    if phone_like:
        kinds.append("phone")
    if not kinds:
        kinds.append("text")
    return {"q": s, "digits": digits, "kinds": list(dict.fromkeys(kinds))}


def _like(s: str) -> str:
    """ILIKE pattern with %, _ and \\ escaped (Postgres default escape is \\)."""
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _tenants(s: str) -> list[dict]:
    return [{"type": "tenant", "id": r["id"], "label": r["name"], "sub": r.get("plan") or "",
             "href": "/projects"} for r in c.rows(   # squad-core: one install, no tenant page
        "SELECT id, name, plan FROM tenants WHERE name ILIKE %s OR id ILIKE %s ORDER BY name LIMIT %s",
        (_like(s), _like(s), LIMIT), timeout_ms=2000)]


def _people_text(s: str) -> list[dict]:
    out = [{"type": "person", "id": r["id"], "label": r.get("name") or r["id"],
            "sub": r.get("tenant_name") or "", "href": f"/outbox?key=user:{r['id']}"}
           for r in c.rows(
        "SELECT u.id, u.name, t.name AS tenant_name FROM users u LEFT JOIN tenants t ON t.id = u.tenant_id "
        "WHERE u.name ILIKE %s OR u.email ILIKE %s LIMIT %s", (_like(s), _like(s), LIMIT), timeout_ms=2000)]
    out += [{"type": "identity", "id": str(r["id"]), "label": r.get("display") or r["channel"],
             "sub": f"{r['channel']} · {r.get('tenant_name') or ''}",
             "href": f"/outbox?key=ident:{r['id']}"} for r in c.rows(
        "SELECT ci.id, ci.display, ci.channel, t.name AS tenant_name FROM channel_identities ci "
        "LEFT JOIN tenants t ON t.id = ci.tenant_id WHERE ci.display ILIKE %s LIMIT %s",
        (_like(s), LIMIT), timeout_ms=2000)]
    return out[:LIMIT * 2]


def _phones(digits: str) -> list[dict]:
    frag = _like(digits)
    out = []
    for r in c.rows(
        "SELECT phone, channel, MAX(id) AS last_id, MAX(received_at) AS last_at, "
        "COUNT(*) FILTER (WHERE processed_at IS NULL AND received_at < NOW() - INTERVAL '3 minutes') AS unprocessed "
        "FROM inbound_messages WHERE received_at > NOW() - INTERVAL '30 days' AND phone LIKE %s "
        "GROUP BY phone, channel ORDER BY MAX(received_at) DESC LIMIT %s", (frag, LIMIT), timeout_ms=3000):
        out.append({"type": "phone", "id": f"msg:{r['last_id']}", "label": c.mask_phone(r["phone"]),
                    "sub": f"{r['channel']} · last message", "at": c.jsonable(r.get("last_at")),
                    "badge": ("no reply" if int(r.get("unprocessed") or 0) else None),
                    "href": f"/outbox?key=msg:{r['last_id']}"})
    for r in c.rows(
        "SELECT u.id, u.name, u.phone, t.name AS tenant_name FROM users u LEFT JOIN tenants t ON t.id = u.tenant_id "
        "WHERE u.phone LIKE %s LIMIT %s", (frag, LIMIT), timeout_ms=2000):
        out.append({"type": "person", "id": r["id"], "label": r.get("name") or c.mask_phone(r["phone"]),
                    "sub": f"{c.mask_phone(r['phone'])} · {r.get('tenant_name') or ''}",
                    "href": f"/outbox?key=user:{r['id']}"})
    return out


def _specs(s: str, by_id: bool) -> list[dict]:
    if by_id:
        rs = c.rows("SELECT s.id, s.state, left(s.user_message, 80) AS title, t.name AS tenant_name "
                    "FROM specs s LEFT JOIN tenants t ON t.id = s.tenant_id WHERE s.id LIKE %s "
                    "ORDER BY s.created_at DESC LIMIT %s", (s.replace("%", "") + "%", LIMIT), timeout_ms=2000)
    else:
        rs = c.rows("SELECT s.id, s.state, left(s.user_message, 80) AS title, t.name AS tenant_name "
                    "FROM specs s LEFT JOIN tenants t ON t.id = s.tenant_id "
                    "WHERE s.created_at > NOW() - INTERVAL '30 days' AND s.user_message ILIKE %s "
                    "ORDER BY s.created_at DESC LIMIT %s", (_like(s), LIMIT), timeout_ms=3000)
    return [{"type": "spec", "id": r["id"], "label": r.get("title") or r["id"],
             "sub": f"{r.get('tenant_name') or ''} · {r['id']}", "badge": r.get("state"),
             "href": f"/specs/{r['id']}"} for r in rs]


def _projects(s: str, by_id: bool) -> list[dict]:
    # squad-core: a project is a row of `projects` (repos + contract), not a hosted initiative
    where = "p.id LIKE %s" if by_id else "(p.name ILIKE %s OR p.id ILIKE %s)"
    args = (s.replace("%", "") + "%",) if by_id else (_like(s), _like(s))
    return [{"type": "project", "id": r["id"], "label": r["name"], "sub": r["id"],
             "badge": None, "href": f"/projects/{r['id']}"} for r in c.rows(
        f"SELECT p.id, p.name FROM projects p WHERE {where} ORDER BY p.name LIMIT %s",
        (*args, LIMIT), timeout_ms=2000)]


def _jobs(s: str) -> list[dict]:
    return [{"type": "job", "id": r["id"], "label": r["job_type"], "sub": r["id"], "badge": r["status"],
             "href": f"/jobs?q={r['id']}"} for r in c.rows(
        "SELECT id, job_type, status FROM jobs WHERE id LIKE %s ORDER BY created_at DESC LIMIT %s",
        (s.replace("%", "") + "%", LIMIT), timeout_ms=2000)]


def search(q: str) -> dict:
    cl = classify(q)
    s = cl["q"]
    groups: dict[str, object] = {}
    if len(s) < 2:
        return {"q": s, "kinds": cl["kinds"], "groups": []}
    k = cl["kinds"]
    if "spec_id" in k:
        groups["Specs"] = c.section("specs", lambda: _specs(s, True))
    if "project_id" in k:
        groups["Projects"] = c.section("projects", lambda: _projects(s, True))
    if "job_id" in k:
        groups["Jobs"] = c.section("jobs", lambda: _jobs(s))
    if "tenant_id" in k:
        groups["Tenants"] = c.section("tenants", lambda: _tenants(s))
    if "phone" in k:
        groups["People & phones"] = c.section("phones", lambda: _phones(cl["digits"]))
    if "text" in k:
        groups.setdefault("Tenants", c.section("tenants", lambda: _tenants(s)))
        groups["People"] = c.section("people", lambda: _people_text(s))
        groups.setdefault("Projects", c.section("projects", lambda: _projects(s, False)))
        if len(s) >= 3:
            groups.setdefault("Specs", c.section("specs", lambda: _specs(s, False)))
    out = []
    for name, items in groups.items():
        if isinstance(items, dict):
            out.append({"group": name, "items": [], "error": items.get("error")})
        elif items:
            out.append({"group": name, "items": items})
    return {"q": s, "kinds": k, "groups": out}
