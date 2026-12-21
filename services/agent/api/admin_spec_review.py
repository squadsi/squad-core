"""api/admin_spec_review.py — the founder spec-review loop (2026-08-11).

Every spec (any tenant) carries three review fields — ischecked / rate /
didimprove — born NULL. This module is the read + write path: pull the review
queue and set a spec's verdict. Super-admin only; tenant-agnostic by design (the
whole point is reviewing EVERY spec across the fleet). Lives in its own module,
not the frozen api/admin.py god-module.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin/specs", tags=["admin-spec-review"])

_REVIEW_KEYS = ("id", "ref_code", "tenant_id", "state", "scope_hint",
                "user_message", "created_at", "updated_at",
                "ischecked", "rate", "didimprove")


def _slim(row: dict) -> dict:
    r = {k: row.get(k) for k in _REVIEW_KEYS}
    r["user_message"] = (r.get("user_message") or "")[:200]
    for k in ("created_at", "updated_at"):
        if r.get(k) is not None:
            r[k] = str(r[k])
    return r


@router.get("/review-queue", dependencies=[Depends(verify_super_admin)])
async def review_queue(unchecked_only: bool = False, limit: int = 100):
    """The founder review queue — specs across ALL tenants with their review
    fields, newest first. `unchecked_only=true` shows only ischecked IS NULL."""
    from v2.spec import list_specs_for_review
    rows = list_specs_for_review(unchecked_only=unchecked_only, limit=limit)
    return {"ok": True, "count": len(rows), "specs": [_slim(r) for r in rows]}


class ReviewBody(BaseModel):
    ischecked: Optional[bool] = None
    rate: Optional[int] = None
    didimprove: Optional[bool] = None


@router.post("/{spec_id}/review", dependencies=[Depends(verify_super_admin)])
async def set_review(spec_id: str, body: ReviewBody):
    """Set a spec's review verdict. Only the provided fields change. rate 1-5
    (5 = no change was needed). Marking any field also stamps ischecked unless
    you set it explicitly."""
    from v2.spec import SpecError, get_spec, set_spec_review
    if get_spec(spec_id) is None:
        raise HTTPException(status_code=404, detail="spec not found")
    ischecked = body.ischecked
    # Any verdict implies it was checked, unless the caller says otherwise.
    if ischecked is None and (body.rate is not None or body.didimprove is not None):
        ischecked = True
    try:
        row = set_spec_review(spec_id, ischecked=ischecked, rate=body.rate,
                              didimprove=body.didimprove)
    except SpecError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if row is None:
        raise HTTPException(status_code=500, detail="update failed")
    return {"ok": True, "spec": _slim(row)}
