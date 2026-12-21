"""initiatives/inventory_store.py — DB access for the Phase 2a inventory.

Tenant-scoped like initiatives/store.py: EVERY query filters tenant_id
explicitly (R9.3 — the prod app role bypasses RLS). Callers gate on
initiatives.flag before calling anything here (R9.2).

Tables: initiative_inventory_runs (alembic 091, one versioned report per run),
initiative_code_links (089 + 091 health columns), contract_registry (read),
projects (read).
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

LINK_SOURCE = "inventory"


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def _json(v: Any):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


def _load(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            log.debug("inventory_json_parse_failed", raw=v[:80])
            return None
    return v


# ── tenant reads (non-atlas) ─────────────────────────────────────────────

def tenant_projects(tenant_id: str) -> list[dict]:
    """The tenant's repos (projects rows) with their GitHub repo mapping."""
    return _db().fetch_all(
        "SELECT id, name, workspace_id, repos FROM projects WHERE tenant_id = %s ORDER BY name",
        (tenant_id,))


def contract_consumers(tenant_id: str) -> list[dict]:
    """Locked http contracts with consumers (cross-spec registry), one tenant."""
    try:
        rows = _db().fetch_all(
            "SELECT method, path, producer_project_id, consumers FROM contract_registry "
            "WHERE tenant_id = %s AND type IN ('http_api', 'frontend_service', 'webhook', "
            "'generated_client')", (tenant_id,))
    except Exception as e:  # registry missing/locked → no signal, never fail the sweep
        log.info("inventory_contract_registry_unavailable", error=str(e)[:200])
        return []
    out = []
    for r in rows:
        cons = _load(r.get("consumers")) or []
        if isinstance(cons, dict):
            cons = list(cons.values())
        if cons:
            out.append({"method": (r.get("method") or "").upper(), "path": r.get("path") or "",
                        "producer_project_id": r.get("producer_project_id") or "",
                        "consumers": len(cons)})
    return out


# ── runs ─────────────────────────────────────────────────────────────────

def start_run(*, tenant_id: str, initiative_id: str, trigger: str, job_id: str = "",
              requested_by: str = "", params: Optional[dict] = None) -> dict:
    """Create the next version's run row (status running). Versions are dense
    per initiative; the UNIQUE (initiative_id, version) guards concurrent starts."""
    from security.secret_redactor import redact_obj as _redact_obj
    with _db().get_cursor() as cur:
        cur.execute("SELECT id FROM initiatives WHERE id = %s AND tenant_id = %s FOR UPDATE",
                    (initiative_id, tenant_id))
        if not cur.fetchone():
            raise ValueError("project not found")
        cur.execute("SELECT COALESCE(MAX(version), 0) AS v FROM initiative_inventory_runs "
                    "WHERE tenant_id = %s AND initiative_id = %s", (tenant_id, initiative_id))
        v = int((cur.fetchone() or {}).get("v") or 0) + 1
        cur.execute(
            "INSERT INTO initiative_inventory_runs (initiative_id, tenant_id, version, status, "
            "trigger, job_id, requested_by, params_json) VALUES (%s, %s, %s, 'running', %s, %s, "
            "%s, %s) RETURNING id, version",
            (initiative_id, tenant_id, v, trigger, job_id or None, requested_by or None,
             _json(_redact_obj(params or {}))))
        row = dict(cur.fetchone())
    return row


def finish_run(*, tenant_id: str, run_id: int, status: str, report: dict, summary: dict,
               diff: dict, stats: dict, repos: list, error: str = "") -> None:
    # Secret redaction (2026-10-26): inventory reports quote atlas/code facts.
    from security.secret_redactor import redact_obj, redact_text
    report, summary, diff = redact_obj(report), redact_obj(summary), redact_obj(diff)
    error = redact_text(error or "")
    _db().execute(
        "UPDATE initiative_inventory_runs SET status = %s, report_json = %s, summary_json = %s, "
        "diff_json = %s, stats_json = %s, repos_json = %s, error = %s, finished_at = now() "
        "WHERE id = %s AND tenant_id = %s",
        (status, _json(report), _json(summary), _json(diff), _json(stats), _json(repos),
         (error or None) and error[:2000], int(run_id), tenant_id))


def fail_run(*, tenant_id: str, run_id: int, error: str) -> None:
    from security.secret_redactor import redact_text
    error = redact_text(error or "")
    _db().execute(
        "UPDATE initiative_inventory_runs SET status = 'failed', error = %s, finished_at = now() "
        "WHERE id = %s AND tenant_id = %s AND status = 'running'",
        (error[:2000], int(run_id), tenant_id))


def cancel_running(tenant_id: str, initiative_id: str, error: str) -> int:
    """Phase 4 open item: a cancelled sweep's run row → failed with the reason."""
    from security.secret_redactor import redact_text
    error = redact_text(error or "")
    return _db().execute(
        "UPDATE initiative_inventory_runs SET status = 'failed', error = %s, finished_at = now() "
        "WHERE tenant_id = %s AND initiative_id = %s AND status = 'running'",
        (error[:2000], tenant_id, initiative_id))


def get_run(tenant_id: str, initiative_id: str, version: Optional[int] = None,
            *, finished: bool = True) -> Optional[dict]:
    """A run (latest finished by default) with its JSON decoded."""
    sql = ("SELECT * FROM initiative_inventory_runs WHERE tenant_id = %s AND initiative_id = %s")
    args: list = [tenant_id, initiative_id]
    if version is not None:
        sql += " AND version = %s"
        args.append(int(version))
    elif finished:
        sql += " AND status IN ('done', 'partial')"
    sql += " ORDER BY version DESC LIMIT 1"
    row = _db().fetch_one(sql, tuple(args))
    if row:
        for k in ("params_json", "repos_json", "summary_json", "report_json", "diff_json",
                  "stats_json"):
            row[k] = _load(row.get(k))
    return row


def list_runs(tenant_id: str, initiative_id: str, limit: int = 20) -> list[dict]:
    return _db().fetch_all(
        "SELECT id, version, status, trigger, started_at, finished_at, summary_json, stats_json "
        "FROM initiative_inventory_runs WHERE tenant_id = %s AND initiative_id = %s "
        "ORDER BY version DESC LIMIT %s", (tenant_id, initiative_id, int(limit)))


def running_run(tenant_id: str, initiative_id: str) -> Optional[dict]:
    return _db().fetch_one(
        "SELECT id, version, started_at, job_id FROM initiative_inventory_runs "
        "WHERE tenant_id = %s AND initiative_id = %s AND status = 'running' "
        "AND started_at > now() - interval '2 hours' ORDER BY version DESC LIMIT 1",
        (tenant_id, initiative_id))


# ── code links (R1.6 / R4.7 — proposed until the owner confirms in 2b) ────

_UPSERT = (
    "INSERT INTO initiative_code_links (initiative_id, tenant_id, atlas_key, project_id, "
    "repo_name, item_kind, item_name, file_path, source, status, confidence, evidence_json, "
    "health, health_signals, line_start, inventory_run_id) VALUES "
    "(%s, %s, %s, %s, %s, %s, %s, %s, 'inventory', 'proposed', %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (initiative_id, atlas_key) DO UPDATE SET "
    "confidence = EXCLUDED.confidence, evidence_json = EXCLUDED.evidence_json, "
    "health = EXCLUDED.health, health_signals = EXCLUDED.health_signals, "
    "line_start = EXCLUDED.line_start, inventory_run_id = EXCLUDED.inventory_run_id, "
    "atlas_state = 'live', stale_since = NULL, atlas_checked_at = now(), updated_at = now() "
    "WHERE initiative_code_links.tenant_id = EXCLUDED.tenant_id "
    "AND initiative_code_links.source = 'inventory'"
)


def link_rows(tenant_id: str, initiative_id: str, run_id: int, items: Iterable[dict]) -> list:
    rows = []
    for it in items:
        ev = {"evidence": (it.get("evidence") or [])[:5], "providers": it.get("providers") or [],
              "role": it.get("role"), "level": it.get("level"),
              "jev": {"verdict": it.get("verdict"), "confidence": it.get("relevance_confidence"),
                      "outcome": it.get("jev_outcome")},
              "health_confidence": it.get("health_confidence"),
              "last_commit": it.get("last_commit")}
        rows.append((initiative_id, tenant_id, it["key"], it["project_id"], it.get("repo"),
                     it.get("item_kind") or "file", (it.get("item_name") or it["file"])[:500],
                     it.get("file") or "", float(it["relevance"]), _json(ev),
                     it.get("health"), _json(it.get("signals") or []), it.get("line"),
                     int(run_id)))
    return rows


def persist_links(*, tenant_id: str, initiative_id: str, run_id: int,
                  items: list[dict]) -> dict:
    """Upsert the run's RELEVANT items; human rows (manual/spec) and the
    lifecycle status (confirmed/rejected), health_override and note (Phase 2b
    owner corrections) are never overwritten. Stale inventory proposals (not
    seen by this run) are removed — never a human-set row (R4.6)."""
    rows = link_rows(tenant_id, initiative_id, run_id, items)
    with _db().get_cursor() as cur:
        for r in rows:
            cur.execute(_UPSERT, r)
        cur.execute(
            "DELETE FROM initiative_code_links WHERE tenant_id = %s AND initiative_id = %s "
            "AND source = 'inventory' AND status = 'proposed' AND human_set IS NOT TRUE "
            "AND (inventory_run_id IS NULL OR inventory_run_id <> %s)",
            (tenant_id, initiative_id, int(run_id)))
        removed = cur.rowcount or 0
    return {"upserted": len(rows), "removed_stale": removed}


def set_status(tenant_id: str, initiative_id: str, *, to: str,
               only_from: Iterable[str]) -> int:
    return _db().execute(
        "UPDATE initiatives SET status = %s, updated_at = now() "
        "WHERE id = %s AND tenant_id = %s AND status = ANY(%s)",
        (to, initiative_id, tenant_id, list(only_from)))
