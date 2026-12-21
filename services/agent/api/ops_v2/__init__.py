"""api/ops_v2 — backend for Ops (/ops; the v1 pages were removed 2026-10-26).

Mounted at /api/admin/v2/*. EVERY route is super-admin only: the router-level
dependency below puts verify_super_admin into each route's dependant tree, so
tests/test_route_auth_registry.py classifies them as "super" (ADMIN_PREFIXES).
Destructive actions require a reason and write audit_log first.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse

from api.admin import verify_super_admin
from api.ops_v2 import _common as c

router = APIRouter(prefix="/api/admin/v2", tags=["ops-v2"], dependencies=[Depends(verify_super_admin)])


@router.get("/today")
def v2_today() -> dict:
    from api.ops_v2 import today as t  # noqa: PLC0415
    return t.today_cached()


@router.get("/attention")
def v2_attention() -> dict:
    from api.ops_v2 import attention as a  # noqa: PLC0415
    return c.jsonable(a.attention_cached())


@router.get("/brain")
def v2_brain() -> dict:
    from api.ops_v2 import brain_health as bh  # noqa: PLC0415
    return c.jsonable(bh.health_cached())


@router.get("/search")
def v2_search(q: str = "") -> dict:
    from api.ops_v2 import search as s  # noqa: PLC0415
    return c.jsonable(s.search(q[:80]))


@router.get("/costs")
def v2_costs(group: str = "tenant", range: str = "mtd", tenant_id: Optional[str] = None) -> dict:  # noqa: A002
    from api.ops_v2 import costs as k  # noqa: PLC0415
    return c.jsonable(k.cube_cached(group, range, tenant_id))


def _cost_filters(tenant_id, project, spec_id, stage, model, unattributed) -> dict:
    return {"tenant_id": tenant_id, "project": project, "spec_id": spec_id, "stage": stage,
            "model": model, "unattributed": unattributed}


@router.get("/costs/explorer")
def v2_cost_explorer(from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
                     tz: Optional[str] = None, tenant_id: Optional[str] = None, project: Optional[str] = None,
                     spec_id: Optional[str] = None, stage: Optional[str] = None, model: Optional[str] = None,
                     unattributed: Optional[str] = None) -> dict:
    from api.ops_v2 import cost_explorer as x  # noqa: PLC0415
    return x.explorer_cached(from_, to, tz, _cost_filters(tenant_id, project, spec_id, stage, model, unattributed))


@router.get("/costs/rows")
def v2_cost_rows(from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
                 tz: Optional[str] = None, tenant_id: Optional[str] = None, project: Optional[str] = None,
                 spec_id: Optional[str] = None, stage: Optional[str] = None, model: Optional[str] = None,
                 unattributed: Optional[str] = None, limit: int = 200, offset: int = 0,
                 order: str = "cost") -> dict:
    from api.ops_v2 import cost_rows as cr  # noqa: PLC0415
    return cr.rows_page(from_, to, tz, _cost_filters(tenant_id, project, spec_id, stage, model, unattributed),
                        limit, offset, order)


@router.get("/costs/export.csv")
def v2_cost_export(from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
                   tz: Optional[str] = None, tenant_id: Optional[str] = None, project: Optional[str] = None,
                   spec_id: Optional[str] = None, stage: Optional[str] = None, model: Optional[str] = None,
                   unattributed: Optional[str] = None, kind: str = "summary") -> Response:
    from api.ops_v2 import cost_explorer as x  # noqa: PLC0415
    from api.ops_v2 import cost_rows as cr  # noqa: PLC0415
    flt = _cost_filters(tenant_id, project, spec_id, stage, model, unattributed)
    win = x.parse_window(from_, to, tz)
    name = f"squad-costs-{kind}-{win['from']}_{win['to']}-{win['tz'].replace(':', '')}.csv"
    headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"}
    if kind == "rows":
        return StreamingResponse(cr.rows_csv(from_, to, tz, flt), media_type="text/csv", headers=headers)
    return Response(cr.summary_csv(x.explorer(from_, to, tz, flt)), media_type="text/csv", headers=headers)


@router.get("/tenants")
def v2_tenants() -> dict:
    from api.ops_v2 import tenants as t  # noqa: PLC0415
    return {"tenants": c.jsonable(t.tenants_list())}


@router.get("/tenants/{tenant_id}")
def v2_tenant(tenant_id: str) -> dict:
    from api.ops_v2 import tenants as t  # noqa: PLC0415
    return t.tenant_360(tenant_id)


@router.get("/projects")
def v2_projects(tenant_id: Optional[str] = None) -> dict:
    from api.ops_v2 import projects as p  # noqa: PLC0415
    return c.jsonable(p.projects_list(tenant_id))


@router.get("/projects/{project_id}")
def v2_project(project_id: str) -> dict:
    from api.ops_v2 import projects as p  # noqa: PLC0415
    return c.jsonable(p.project_detail(project_id))


@router.get("/triage")
def v2_triage(key: str) -> dict:
    from api.ops_v2 import triage as tr  # noqa: PLC0415
    return tr.person(key)


@router.post("/triage/replay")
async def v2_triage_replay(request: Request, body: dict = Body(...)) -> dict:
    from api.ops_v2 import triage as tr  # noqa: PLC0415
    return c.jsonable(await tr.replay(int(body.get("inbound_id") or 0), str(body.get("reason") or ""),
                                      bool(body.get("confirm")), c.operator(request)))


@router.post("/triage/link-identity")
def v2_triage_link(request: Request, body: dict = Body(...)) -> dict:
    from api.ops_v2 import triage as tr  # noqa: PLC0415
    return c.jsonable(tr.link_identity(str(body.get("key") or ""), str(body.get("tenant_id") or ""),
                                       str(body.get("user_id") or ""), str(body.get("reason") or ""),
                                       bool(body.get("confirm")), c.operator(request)))


@router.get("/jev")
def v2_jev(range: str = "mtd") -> dict:  # noqa: A002
    from api.ops_v2 import jev  # noqa: PLC0415
    return c.jsonable(c.cached(f"jev:{range}", 60, lambda: jev.summary(range)))


@router.get("/memory_health")
def v2_memory_health() -> dict:
    from api.ops_v2 import memory_health as mh  # noqa: PLC0415
    return c.jsonable(mh.health_cached())


@router.get("/flags")
def v2_flags() -> dict:
    from api.ops_v2 import platform as pf  # noqa: PLC0415
    return c.jsonable(pf.flags())


@router.get("/deploys")
def v2_deploys() -> dict:
    from api.ops_v2 import platform as pf  # noqa: PLC0415
    return c.jsonable(pf.deploys())


@router.get("/jobs")
def v2_jobs(status: Optional[str] = None, job_type: Optional[str] = None, q: Optional[str] = None,
         limit: int = 100) -> dict:
    from api.ops_v2 import jobs as j  # noqa: PLC0415
    return c.jsonable(j.overview(status, job_type, q, limit))


@router.post("/jobs/{job_id}/{action}")
def v2_job_action(job_id: str, action: str, request: Request, body: dict = Body(...)) -> dict:
    from api.ops_v2 import jobs as j  # noqa: PLC0415
    return j.act(job_id, action, str(body.get("reason") or ""), c.operator(request))
