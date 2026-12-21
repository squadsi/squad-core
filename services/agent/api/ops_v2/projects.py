"""api/ops_v2/projects.py — Projects list + Project detail (squad-core).

A squad-core project is a row of `projects`: its repositories, its contract
(default branch, the tools that need an approval, the API contracts it
produces — contract_registry), the tools Squad may use on it, and the
requests (specs) whose todos target it. Spend is the ledger (costs) booked
to the project, directly (costs.project_id) or through a request's todos.

Each section of a payload fails on its own ({"error": ...}) — the page shows
an explicit error, never zeros.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

from api.ops_v2 import _common as c

RECENT_PER_PROJECT = 5
SPEND_DAYS = 30

# The project a ledger row belongs to: the row's own project, else the first
# project of its request's todos. Shared with the cost explorer.
PROJECT_OF_COST_SQL = (
    "COALESCE(NULLIF(c.project_id, ''), (SELECT t.project_ids->>0 FROM todos t "
    "WHERE t.spec_id = c.spec_id AND jsonb_typeof(t.project_ids) = 'array' "
    "AND jsonb_array_length(t.project_ids) > 0 ORDER BY t.order_idx LIMIT 1))"
)


def safe_url(url: Any) -> str:
    """A repo URL without credentials (user:token@host → host)."""
    s = str(url or "").strip()
    if "://" not in s:
        return s.split("@", 1)[-1] if "@" in s.split(":", 1)[0] else s
    try:
        p = urlsplit(s)
        host = p.hostname or ""
        if p.port:
            host = f"{host}:{p.port}"
    except ValueError as e:
        c.log.debug("ops_v2.projects.bad_repo_url", error=type(e).__name__)
        return ""
    return urlunsplit((p.scheme, host, p.path, "", ""))


def repos_of(raw: Any, status: Optional[dict] = None) -> list[dict]:
    """projects.repos (name → url | {url, ...}) → [{name, url, branch, status, files}]."""
    status = status or {}
    out = []
    for name, val in (raw.items() if isinstance(raw, dict) else []):
        v = val if isinstance(val, dict) else {"url": val}
        st = status.get(name) or {}
        state = st.get("status")
        out.append({"name": name, "url": safe_url(v.get("url") or v.get("clone_url") or ""),
                    "branch": v.get("branch") or v.get("default_branch") or None,
                    "status": "ready" if state == "indexed" else (state or None),
                    "files": int(st.get("files_indexed") or 0) or None,
                    "indexed_at": st.get("indexed_at")})
    return sorted(out, key=lambda r: r["name"])


def group_recent(rows: list[dict], per: int = RECENT_PER_PROJECT) -> dict:
    """[{pid, id, ...}] newest first → pid → {count, recent[:per]}."""
    out: dict[str, dict] = {}
    for r in rows:
        b = out.setdefault(r["pid"], {"count": 0, "recent": []})
        b["count"] += 1
        if len(b["recent"]) < per:
            b["recent"].append({k: v for k, v in r.items() if k != "pid"})
    return out


def _projects(pid: Optional[str] = None, tenant_id: Optional[str] = None) -> list[dict]:
    where, args = [], []
    if pid:
        where.append("id = %s")
        args.append(pid)
    if tenant_id:
        where.append("tenant_id = %s")
        args.append(tenant_id)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    return c.rows("SELECT id, tenant_id, name, repos, allowed_tools, requires_approval, default_branch, "
                  f"created_at FROM projects {w} ORDER BY name", tuple(args))


def _repo_status(ids: list[str]) -> dict:
    out: dict[str, dict] = {}
    for r in c.rows("SELECT project_id, repo_name, status, files_indexed, indexed_at FROM repo_status "
                    "WHERE project_id = ANY(%s)", (ids,)):
        out.setdefault(r["project_id"], {})[r["repo_name"]] = r
    return out


def _contracts(ids: list[str], limit: int = 500) -> dict:
    out: dict[str, list] = {}
    for r in c.rows("SELECT producer_project_id AS pid, contract_id, type, method, path, status, updated_at "
                    "FROM contract_registry WHERE producer_project_id = ANY(%s) "
                    "ORDER BY updated_at DESC LIMIT %s", (ids, limit)):
        out.setdefault(r.pop("pid"), []).append(r)
    return out


_REPOS_PREFIX = re.compile(r"^Repos:[^\n]*\n+")


def request_title(text: Any) -> str:
    """The request as the user typed it (without the CLI's "Repos: …" scope line)."""
    return _REPOS_PREFIX.sub("", str(text or "")).strip()[:140]


def _requests(ids: list[str], limit: int = 500) -> list[dict]:
    return [{**r, "title": request_title(r.get("title"))} for r in c.rows(
        "SELECT x.pid, s.id, s.ref_code, left(s.user_message, 400) AS title, s.state, s.created_at "
        "FROM (SELECT DISTINCT t.spec_id, p.pid FROM todos t "
        "      CROSS JOIN LATERAL jsonb_array_elements_text("
        "        CASE WHEN jsonb_typeof(t.project_ids) = 'array' THEN t.project_ids ELSE '[]'::jsonb END) AS p(pid) "
        "      WHERE p.pid = ANY(%s)) x "
        "JOIN specs s ON s.id = x.spec_id ORDER BY s.created_at DESC LIMIT %s", (ids, limit))]


def _spend(ids: list[str], days: int = SPEND_DAYS) -> dict:
    return {r["pid"]: {"usd": c.usd(r["micros"]), "calls": int(r["calls"] or 0)} for r in c.rows(
        "SELECT pid, SUM(m)::bigint AS micros, COUNT(*) AS calls FROM ("
        f"  SELECT {PROJECT_OF_COST_SQL} AS pid, {c.MICROS_SQL} AS m FROM costs c "
        "  WHERE c.ts > NOW() - make_interval(days => %s)) x "
        "WHERE pid = ANY(%s) GROUP BY pid", (int(days), ids), timeout_ms=10000)}


def _ok(v: Any) -> bool:
    return not (isinstance(v, dict) and "error" in v)


def _errors(**parts: Any) -> dict:
    return {k: v["error"] for k, v in parts.items() if not _ok(v)}


def shape(p: dict, status: dict, contracts: list, requests: dict, spend: dict) -> dict:
    """One project row (pure)."""
    tools = list(p.get("allowed_tools") or [])
    return {"id": p["id"], "name": p.get("name") or p["id"],
            "repos": repos_of(p.get("repos"), status),
            "contract": {"default_branch": p.get("default_branch") or "main",
                         "requires_approval": list(p.get("requires_approval") or []),
                         "api_contracts": len(contracts),
                         "contracts": contracts[:3]},
            "allowed_tools": tools, "all_tools": not tools,
            "requests": requests.get("count", 0), "recent_requests": requests.get("recent", []),
            "spend_30d_usd": spend.get("usd", 0.0), "spend_30d_calls": spend.get("calls", 0),
            "created_at": p.get("created_at")}


def projects_list(tenant_id: Optional[str] = None) -> dict:
    projs = _projects(tenant_id=(tenant_id or "").strip() or None)
    ids = [p["id"] for p in projs]
    status = c.section("repo_status", lambda: _repo_status(ids)) if ids else {}
    contracts = c.section("contracts", lambda: _contracts(ids)) if ids else {}
    reqs = c.section("requests", lambda: _requests(ids)) if ids else []
    spend = c.section("spend", lambda: _spend(ids)) if ids else {}
    grouped = group_recent(reqs) if _ok(reqs) else {}
    rows = [shape(p, (status if _ok(status) else {}).get(p["id"]) or {},
                  (contracts if _ok(contracts) else {}).get(p["id"]) or [],
                  grouped.get(p["id"]) or {}, (spend if _ok(spend) else {}).get(p["id"]) or {})
            for p in projs]
    return c.jsonable({"projects": rows, "spend_days": SPEND_DAYS,
                       "errors": _errors(repo_status=status, contracts=contracts, requests=reqs, spend=spend)})


_DIM_SQL = {"stage": "COALESCE(NULLIF(c.stage, ''), c.metadata->>'stage', '')",
            "model": "COALESCE(NULLIF(c.model, ''), c.kind)"}


def _breakdown(pid: str, dim: str, days: int = SPEND_DAYS) -> list[dict]:
    return [{"key": r["k"] or "(none)", "usd": c.usd(r["micros"]), "calls": int(r["calls"] or 0)} for r in c.rows(
        f"SELECT {_DIM_SQL[dim]} AS k, SUM({c.MICROS_SQL})::bigint AS micros, COUNT(*) AS calls FROM costs c "
        f"WHERE c.ts > NOW() - make_interval(days => %s) AND {PROJECT_OF_COST_SQL} = %s "
        "GROUP BY 1 ORDER BY 2 DESC NULLS LAST LIMIT 20", (int(days), pid), timeout_ms=10000)]


def _prs(spec_ids: list[str]) -> dict:
    out: dict[str, list] = {}
    for r in c.rows("SELECT DISTINCT t.spec_id, m.pr_url FROM todos t JOIN milestones m ON m.todo_id = t.id "
                    "WHERE t.spec_id = ANY(%s) AND COALESCE(m.pr_url, '') <> ''", (spec_ids,)):
        out.setdefault(r["spec_id"], []).append(r["pr_url"])
    return out


def project_detail(project_id: str) -> dict:
    found = _projects(pid=project_id)
    if not found:
        raise HTTPException(status_code=404, detail="project not found")
    p = found[0]
    ids = [p["id"]]
    status = c.section("repo_status", lambda: _repo_status(ids))
    contracts = c.section("contracts", lambda: _contracts(ids, limit=100))
    reqs = c.section("requests", lambda: _requests(ids, limit=30))
    spend = c.section("spend", lambda: _spend(ids))
    grouped = group_recent(reqs, per=30) if _ok(reqs) else {}
    mine = (contracts if _ok(contracts) else {}).get(p["id"]) or []
    row = shape(p, (status if _ok(status) else {}).get(p["id"]) or {}, mine,
                grouped.get(p["id"]) or {}, (spend if _ok(spend) else {}).get(p["id"]) or {})
    row["contract"]["contracts"] = mine
    sids = [r["id"] for r in row["recent_requests"]]
    prs = c.section("prs", lambda: _prs(sids)) if sids else {}
    for r in row["recent_requests"]:
        r["prs"] = sorted((prs if _ok(prs) else {}).get(r["id"]) or [])
    return c.jsonable({"project": row, "spend_days": SPEND_DAYS,
                       "by_stage": c.section("by_stage", lambda: _breakdown(p["id"], "stage")),
                       "by_model": c.section("by_model", lambda: _breakdown(p["id"], "model")),
                       "errors": _errors(repo_status=status, contracts=contracts, requests=reqs,
                                         spend=spend, prs=prs)})
