"""api/admin_po.py — /po Phase 0 dogfood surface (super-admin only).

PRODUCT_OWNER_PLAN.md P0: the capability audit reaches no customer until
its precision is measured on our own tenants. These endpoints are that
measurement harness — trigger an audit, fetch its persisted result, and
label individual claims true/false so precision is computable.

POST /api/admin/po/audit          {tenant_id, workspace_id?, goal}
GET  /api/admin/po/audit/{run_id}
POST /api/admin/po/audit/{run_id}/label   {cap_key, correct: bool, note?}

The audit itself runs in a background task (it's a multi-LLM-call job;
holding an ALB request open for it invites the 60s idle timeout).
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException

from routers.auth import verify_super_admin

router = APIRouter()

_BG_TASKS: set = set()  # strong refs so the loop doesn't GC running audits


@router.post("/api/admin/po/audit", dependencies=[Depends(verify_super_admin)])
async def start_po_audit(body: Optional[dict] = Body(default=None)):
    body = body or {}
    tenant_id = str(body.get("tenant_id") or "").strip()
    goal = str(body.get("goal") or "").strip()
    workspace_id = str(body.get("workspace_id") or "").strip()
    if not tenant_id or not goal:
        raise HTTPException(status_code=400, detail="tenant_id and goal required")

    import db
    projects = db.get_projects_by_tenant(tenant_id) or []
    if not projects:
        raise HTTPException(status_code=404, detail="no projects for tenant")
    if not workspace_id:
        workspace_id = str(projects[0].get("workspace_id") or "").strip()
    project_names = [str(p.get("name") or p.get("id") or "") for p in projects]

    # pre-create the run row synchronously so the caller can poll even if
    # the background task dies early
    import secrets as _secrets  # noqa: F401  (run_audit makes its own id)

    from v2.po_audit import run_audit

    _result_holder: dict = {}

    async def _bg() -> None:
        try:
            res = await asyncio.to_thread(
                run_audit,
                tenant_id=tenant_id, workspace_id=workspace_id,
                goal=goal, project_names=project_names,
            )
            _result_holder.update(res)
        except Exception as e:  # noqa: BLE001
            print(f"[admin_po] audit task failed: {e}", flush=True)

    task = asyncio.create_task(_bg())
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)

    # give the thread a moment to mint + persist the run_id so we can
    # return it (run_audit persists 'running' first thing)
    for _ in range(20):
        await asyncio.sleep(0.25)
        if _result_holder.get("run_id"):
            break
        # fall back to the newest running row for this tenant+goal
        try:
            import db as _db
            with _db.get_cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id FROM po_audit_runs
                    WHERE tenant_id = %s AND goal = %s
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (tenant_id, goal),
                )
                row = cur.fetchone()
                if row:
                    return {"ok": True, "run_id": row["run_id"],
                            "status": "running"}
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "run_id": _result_holder.get("run_id", ""),
            "status": _result_holder.get("status", "running")}


@router.get("/api/admin/po/audit/{run_id}", dependencies=[Depends(verify_super_admin)])
async def get_po_audit(run_id: str):
    from v2.po_audit import get_run
    run = get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    return {"ok": True, "run": run}


@router.post("/api/admin/po/audit/{run_id}/label",
             dependencies=[Depends(verify_super_admin)])
async def label_po_audit_claim(run_id: str, body: Optional[dict] = Body(default=None)):
    """Record the human ground-truth for one capability claim — the raw
    material of the P0 precision gate (✅-precision ≥95% before customers)."""
    body = body or {}
    cap_key = str(body.get("cap_key") or "").strip()
    if not cap_key or "correct" not in body:
        raise HTTPException(status_code=400, detail="cap_key and correct required")
    correct = bool(body.get("correct"))
    note = str(body.get("note") or "").strip()[:300]

    from v2.po_audit import get_run, persist_run
    run = get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    caps = run.get("capabilities") or []
    if isinstance(caps, str):
        import json as _json
        caps = _json.loads(caps)
    hit = next((c for c in caps if c.get("key") == cap_key), None)
    if not hit:
        raise HTTPException(status_code=404, detail="capability not found")
    hit["label"] = {"correct": correct, "note": note}
    run["capabilities"] = caps
    stats = run.get("stats") or {}
    if isinstance(stats, str):
        import json as _json
        stats = _json.loads(stats)
    labeled = [c for c in caps if isinstance(c.get("label"), dict)]
    stats["labeled"] = len(labeled)
    stats["labeled_correct"] = sum(1 for c in labeled if c["label"].get("correct"))
    run["stats"] = stats
    run["status"] = str(run.get("status") or "done")
    persist_run(run)
    return {"ok": True, "labeled": stats["labeled"],
            "labeled_correct": stats["labeled_correct"]}
