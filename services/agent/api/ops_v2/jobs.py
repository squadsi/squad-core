"""api/ops_v2/jobs.py — Jobs & Queue from the Postgres durable queue.

Reads the `jobs` table (alembic 088: queue, status, attempts/max_attempts,
run_after, lease_owner/lease_expires_at, heartbeat_at) — NOT the old ARQ/Redis
view (GET /api/ops/jobs), which is no longer the source of truth. Payload and
checkpoint are never selected (they can carry customer data). Also: workers
(lease owners + heartbeat age), system_locks, and the durable inbound inbox.

Actions (audited first): retry a dead job (→ queued, attempts reset, run now),
discard a dead job (→ cancelled).
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from api.ops_v2 import _common as c

STATUSES = ("queued", "leased", "completed", "dead", "cancelled", "pending", "running", "failed")
RECURRING = ("initiative.tick", "initiative.escalate")


def _counts() -> list[dict]:
    return c.rows(
        "SELECT COALESCE(queue, '(legacy)') AS queue, status, COUNT(*) AS n FROM jobs "
        "WHERE status IN ('queued', 'leased', 'dead', 'pending', 'running') "
        "OR COALESCE(completed_at, created_at) > NOW() - INTERVAL '24 hours' GROUP BY 1, 2 ORDER BY 1, 2")


def _types() -> list[dict]:
    return c.rows(
        "SELECT job_type, "
        "COUNT(*) FILTER (WHERE status = 'queued' AND run_after <= NOW()) AS ready, "
        "COUNT(*) FILTER (WHERE status = 'queued' AND run_after > NOW()) AS scheduled, "
        "COUNT(*) FILTER (WHERE status = 'leased') AS running, "
        "COUNT(*) FILTER (WHERE status = 'dead') AS dead, "
        "COUNT(*) FILTER (WHERE status = 'completed' AND completed_at > NOW() - INTERVAL '24 hours') AS done_24h, "
        "MAX(completed_at) AS last_done FROM jobs WHERE queue = 'agent' AND (status IN ('queued', 'leased', 'dead') "
        "OR completed_at > NOW() - INTERVAL '24 hours') GROUP BY 1 ORDER BY 1")


def list_jobs(status: Optional[str], job_type: Optional[str], q: Optional[str], limit: int) -> list[dict]:
    where, args = ["j.queue = 'agent'"], []
    if status:
        if status not in STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        where.append("j.status = %s")
        args.append(status)
    if job_type:
        where.append("j.job_type = %s")
        args.append(job_type)
    if q:
        where.append("j.id LIKE %s")
        args.append(q.replace("%", "") + "%")
    args.append(max(1, min(int(limit or 100), 300)))
    return c.rows(
        "SELECT j.id, j.job_type, j.status, j.tenant_id, t.name AS tenant_name, j.attempts, j.max_attempts, "
        "j.mode, j.run_after, j.lease_owner, j.lease_expires_at, "
        "EXTRACT(EPOCH FROM (NOW() - j.heartbeat_at))::int AS heartbeat_age_s, "
        "j.created_at, j.started_at, j.completed_at, left(COALESCE(j.error, ''), 240) AS error, "
        "(j.job_type IN %s) AS recurring "
        "FROM jobs j LEFT JOIN tenants t ON t.id = j.tenant_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY COALESCE(j.completed_at, j.run_after, j.created_at) DESC LIMIT %s",
        (RECURRING, *args))


def _workers() -> list[dict]:
    return c.rows(
        "SELECT lease_owner, COUNT(*) AS jobs, MIN(EXTRACT(EPOCH FROM (NOW() - heartbeat_at)))::int AS freshest_hb_s, "
        "MAX(EXTRACT(EPOCH FROM (NOW() - heartbeat_at)))::int AS stalest_hb_s, "
        "COUNT(*) FILTER (WHERE lease_expires_at < NOW()) AS expired FROM jobs "
        "WHERE status = 'leased' GROUP BY 1 ORDER BY 2 DESC")


def _locks() -> list[dict]:
    return c.rows("SELECT name, holder, acquired_at, renewed_at, "
                  "EXTRACT(EPOCH FROM (NOW() - renewed_at))::int AS age_s FROM system_locks ORDER BY name")


def _inbox() -> list[dict]:
    return c.rows(
        "SELECT provider, kind, status, COUNT(*) AS n, MAX(received_at) AS last_at FROM inbound_events "
        "WHERE received_at > NOW() - INTERVAL '24 hours' OR status IN ('received', 'processing') "
        "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3")


def overview(status: Optional[str] = None, job_type: Optional[str] = None, q: Optional[str] = None,
             limit: int = 100) -> dict:
    return {
        "counts": c.section("counts", _counts),
        "types": c.section("types", _types),
        "jobs": c.section("jobs", lambda: list_jobs(status, job_type, q, limit)),
        "workers": c.section("workers", _workers),
        "locks": c.section("locks", _locks),
        "inbox": c.section("inbox", _inbox),
        "recurring_types": list(RECURRING),
        "filter": {"status": status, "job_type": job_type, "q": q},
    }


def act(job_id: str, action: str, reason: str, actor: str) -> dict:
    if action not in ("retry", "discard"):
        raise HTTPException(status_code=400, detail="unknown action")
    if len((reason or "").strip()) < 4:
        raise HTTPException(status_code=400, detail="a reason is required")
    j = c.one("SELECT id, job_type, status, tenant_id, attempts FROM jobs WHERE id = %s AND queue = 'agent'",
              (job_id,))
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    if j["status"] != "dead":
        raise HTTPException(status_code=409, detail=f"only dead jobs can be {'retried' if action == 'retry' else 'discarded'} "
                            f"(this one is {j['status']})")
    aid = c.audit(actor, f"ops_v2.job_{action}", f"jobs/{job_id}",
                  {"reason": reason.strip()[:300], "job_type": j["job_type"], "attempts": j["attempts"]},
                  tenant_id=j.get("tenant_id") or "")
    if not aid:
        raise HTTPException(status_code=503, detail="audit write failed — not acting")
    if action == "retry":
        rows = c.write("UPDATE jobs SET status = 'queued', attempts = 0, run_after = NOW(), error = NULL, "
                       "completed_at = NULL, lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW() "
                       "WHERE id = %s AND queue = 'agent' AND status = 'dead' RETURNING id", (job_id,))
    else:
        rows = c.write("UPDATE jobs SET status = 'cancelled', error = left(COALESCE(error, '') || "
                       "' [discarded from ops]', 500), updated_at = NOW() "
                       "WHERE id = %s AND queue = 'agent' AND status = 'dead' RETURNING id", (job_id,))
    if not rows:
        c.audit_failed(aid, "state changed")
        raise HTTPException(status_code=409, detail="job changed state — nothing done")
    c.clear_cache()
    return {"ok": True, "job_id": job_id, "action": action}
