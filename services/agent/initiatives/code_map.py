"""initiatives/code_map.py — the project's code map (R1.6 / R4.7) and its freshness.

initiative_code_links IS the code map: one row per (project, atlas item),
keyed by the STABLE atlas key (code_links.atlas_key — independent of atlas row
ids and line numbers), M:N across projects (the same file/endpoint/table may
belong to several projects of a tenant).

  * code_list(...)          what does project P own (status / health / stale)
  * projects_touching(...)  which projects touch X (repo + path / atlas key)
  * refresh_after_reindex() after every atlas reindex of a repo: re-resolve the
                            repo's links against the fresh atlas — present →
                            atlas_state live; a symbol that moved to another
                            file of the repo (unique match) → re-pointed;
                            gone → atlas_state stale (+ stale_since), NEVER
                            deleted (a human decision must not vanish).

Tenant-scoped (every query filters tenant_id first, R9.3). Gated on
projects by the callers (indexer hook: flag.is_active).
"""
from __future__ import annotations

from typing import Optional

from initiatives.code_links import atlas_key
from observability.logging import get_logger

log = get_logger(__name__)

ACTIVE_STATUSES = ("inventory_review", "planning", "executing")
_MAX_LINKS = 20_000


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


# ── reads ─────────────────────────────────────────────────────────────────

def code_list(tenant_id: str, initiative_id: str, *, include_rejected: bool = False,
              limit: int = 2000) -> list[dict]:
    sql = ("SELECT atlas_key, project_id, repo_name, item_kind, item_name, file_path, "
           "line_start, source, status, confidence, health, health_override, note, human_set, "
           "atlas_state, stale_since, decision_id FROM initiative_code_links "
           "WHERE tenant_id = %s AND initiative_id = %s")
    if not include_rejected:
        sql += " AND status <> 'rejected'"
    sql += " ORDER BY repo_name, file_path, line_start NULLS FIRST, item_name LIMIT %s"
    return _db().fetch_all(sql, (tenant_id, initiative_id, int(limit)))


def code_summary(rows: list[dict]) -> dict:
    out = {"total": len(rows), "by_status": {}, "by_repo": {}, "stale": 0, "human_set": 0,
           "health": {}}
    for r in rows:
        out["by_status"][r.get("status")] = out["by_status"].get(r.get("status"), 0) + 1
        out["by_repo"][r.get("repo_name")] = out["by_repo"].get(r.get("repo_name"), 0) + 1
        h = r.get("health_override") or r.get("health") or "uncertain"
        out["health"][h] = out["health"].get(h, 0) + 1
        out["stale"] += int(r.get("atlas_state") == "stale")
        out["human_set"] += int(bool(r.get("human_set")))
    return out


def projects_touching(tenant_id: str, *, path: str = "", repo: str = "", key: str = "",
                      limit: int = 200) -> list[dict]:
    """Which projects (initiatives) of the tenant own this item / file?"""
    clauses, args = ["l.tenant_id = %s", "l.status <> 'rejected'"], [tenant_id]
    if key:
        clauses.append("l.atlas_key = %s")
        args.append(key)
    if path:
        clauses.append("(l.file_path = %s OR l.file_path LIKE %s)")
        args += [path.strip().lstrip("./"), "%" + path.strip().lstrip("./")
                 .replace("%", "").replace("_", "\\_")]
    if repo:
        clauses.append("(l.repo_name = %s OR l.project_id = %s)")
        args += [repo, repo]
    if len(clauses) == 2:
        return []
    args.append(int(limit))
    return _db().fetch_all(
        "SELECT i.id AS initiative_id, i.name, i.status, l.atlas_key, l.repo_name, l.file_path, "
        "l.item_kind, l.item_name, l.status AS link_status, l.atlas_state "
        "FROM initiative_code_links l JOIN initiatives i ON i.id = l.initiative_id "
        "AND i.tenant_id = l.tenant_id WHERE " + " AND ".join(clauses)
        + " ORDER BY i.name, l.file_path LIMIT %s", tuple(args))


# ── freshness after an atlas reindex ─────────────────────────────────────

def _link_key(row: dict) -> str:
    return atlas_key(project_id=row["project_id"], repo_name=row.get("repo_name") or "",
                     kind=row["item_kind"], name=row["item_name"],
                     file_path=row.get("file_path") or "")


def resolve(links: list[dict], nodes: list[dict], moved: Optional[dict] = None) -> dict:
    """Pure: which links are live / moved / stale given the fresh atlas nodes
    of their files. moved = {(kind, name): [file_path, ...]} for symbols that
    are no longer in their file."""
    present: set = set()
    files = set()
    for n in nodes:
        fp = n.get("file_path") or ""
        files.add((n.get("repo_name") or "", fp))
        present.add((n.get("repo_name") or "", (n.get("kind") or "").lower(), fp,
                     n.get("name") or ""))
    live, stale, repoint = [], [], []
    for r in links:
        repo, fp = r.get("repo_name") or "", r.get("file_path") or ""
        if r["item_kind"] == "file":
            ok = (repo, fp) in files
        else:
            ok = (repo, r["item_kind"].lower(), fp, r["item_name"]) in present
        if ok:
            live.append(r["id"])
            continue
        cands = (moved or {}).get((r["item_kind"].lower(), r["item_name"])) or []
        if r["item_kind"] != "file" and len(cands) == 1 and cands[0] != fp:
            repoint.append((r, cands[0]))
        else:
            stale.append(r["id"])
    return {"live": live, "stale": stale, "repoint": repoint}


def refresh_after_reindex(*, tenant_id: str, project_id: str, repo_name: str = "") -> dict:
    """Re-resolve one repo's links against the fresh atlas. Never raises."""
    out = {"links": 0, "live": 0, "stale": 0, "moved": 0}
    try:
        from initiatives import flag  # noqa: PLC0415
        if not tenant_id or not flag.is_active(tenant_id):
            return out
        sql = ("SELECT id, atlas_key, project_id, repo_name, item_kind, item_name, file_path, "
               "initiative_id FROM initiative_code_links WHERE tenant_id = %s AND project_id = %s")
        args: list = [tenant_id, project_id]
        if repo_name:
            sql += " AND (repo_name = %s OR repo_name IS NULL)"
            args.append(repo_name)
        links = _db().fetch_all(sql + " LIMIT %s", (*args, _MAX_LINKS))
        out["links"] = len(links)
        if not links:
            return out
        files = sorted({r.get("file_path") or "" for r in links})
        from atlas.db import tenant_cursor  # noqa: PLC0415
        with tenant_cursor(tenant_id) as cur:
            cur.execute("SELECT repo_name, kind, name, file_path FROM project_atlas "
                        "WHERE tenant_id = %s AND project_id = %s AND file_path = ANY(%s)",
                        (tenant_id, project_id, files))
            nodes = [dict(r) for r in (cur.fetchall() or [])]
            pre = resolve(links, nodes)
            lost = {(r["item_kind"].lower(), r["item_name"]) for r in links
                    if r["id"] in set(pre["stale"]) and r["item_kind"] != "file"}
            moved: dict = {}
            if lost:
                cur.execute("SELECT kind, name, file_path FROM project_atlas WHERE tenant_id = %s "
                            "AND project_id = %s AND name = ANY(%s) LIMIT 5000",
                            (tenant_id, project_id, sorted({n for _k, n in lost})))
                for r in cur.fetchall() or []:
                    k = ((r["kind"] or "").lower(), r["name"])
                    if k in lost and r["file_path"] not in moved.setdefault(k, []):
                        moved[k].append(r["file_path"])
        res = resolve(links, nodes, moved)
        with _db().get_cursor() as cur:
            if res["live"]:
                cur.execute("UPDATE initiative_code_links SET atlas_state = 'live', "
                            "stale_since = NULL, atlas_checked_at = now() WHERE tenant_id = %s "
                            "AND id = ANY(%s)", (tenant_id, res["live"]))
            if res["stale"]:
                cur.execute("UPDATE initiative_code_links SET atlas_state = 'stale', "
                            "stale_since = COALESCE(stale_since, now()), atlas_checked_at = now() "
                            "WHERE tenant_id = %s AND id = ANY(%s)", (tenant_id, res["stale"]))
            for r, new_fp in res["repoint"]:
                nk = _link_key(dict(r, file_path=new_fp))
                cur.execute("UPDATE initiative_code_links SET file_path = %s, atlas_key = %s, "
                            "atlas_state = 'live', stale_since = NULL, atlas_checked_at = now() "
                            "WHERE tenant_id = %s AND id = %s AND NOT EXISTS (SELECT 1 FROM "
                            "initiative_code_links x WHERE x.initiative_id = %s "
                            "AND x.atlas_key = %s)",
                            (new_fp, nk, tenant_id, r["id"], r["initiative_id"], nk))
                out["moved"] += cur.rowcount or 0
        out.update(live=len(res["live"]), stale=len(res["stale"]))
        log.info("code_map_refreshed", tenant_id=tenant_id, project_id=project_id,
                 repo_name=repo_name, **out)
        if res["stale"]:  # Phase 3e / R6.4: decisions about vanished code → ask the A
            from initiatives import memory  # noqa: PLC0415
            gone = {r["id"]: r["atlas_key"] for r in links}
            memory.schedule_stale(tenant_id, [gone[i] for i in res["stale"] if i in gone],
                                  reason="is no longer in the code (atlas re-index)")
    except Exception as e:  # freshness is best-effort; never break an index pass
        log.warning("code_map_refresh_failed", tenant_id=tenant_id, project_id=project_id,
                    error=str(e)[:300])
    return out
