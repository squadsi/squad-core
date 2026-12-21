"""api/time_saved.py — "time saved" readout for the customer dashboard.

Hard rule (per ROADMAP_1M.md + memory note `feedback_acceptance_check_
customer_facing.md`): customers NEVER see costs in dollars or cents.
The product story is "you saved 14 hours this month", not "you spent
$42 this month". This module backs the customer-facing /saved page
with the time-saved math and explicitly contains zero $ math.

Inputs (from acceptance_signals, populated by auto_approve.fire and
later by other gate paths):
  signal = 'auto_approved'  → user didn't have to wait at the gate
  signal = 'timeout_merged' → reserved for future single-PR auto-merge
  lead_time_seconds         → seconds the user would have spent waiting

Customer endpoint (/api/customer/time-saved) is scoped to the caller's
tenant. Admin endpoint (/api/admin/time-saved) returns a per-tenant
breakdown for ops.

Both endpoints return:
  total_minutes_saved, total_specs, auto_approvals, by_day[]
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

import db
from api.admin import verify_super_admin
from api.auth import get_session

router = APIRouter(prefix="/api", tags=["time-saved"])


# ─────────────────────────────────────────────────────────────────────
# Shared math
# ─────────────────────────────────────────────────────────────────────


def _summary_for_tenant(
    tenant_id: str,
    days: int,
) -> dict[str, Any]:
    """Single source of truth for the time-saved numbers, scoped to
    one tenant. Customer + admin endpoints both call this."""

    days = max(1, min(365, days))

    # ── Headline totals ────────────────────────────────────────────
    head = db.fetch_one(
        """
        SELECT
            COALESCE(SUM(lead_time_seconds), 0)::bigint AS seconds_saved,
            COUNT(*)                                    AS auto_approvals,
            COUNT(DISTINCT spec_id)                     AS specs_touched
        FROM acceptance_signals
        WHERE tenant_id = %s
          AND signal    = 'auto_approved'
          AND ts        >= now() - (%s || ' days')::interval
        """,
        (tenant_id, str(days)),
    ) or {}

    seconds_saved = int(head.get("seconds_saved") or 0)
    auto_approvals = int(head.get("auto_approvals") or 0)
    specs_touched = int(head.get("specs_touched") or 0)

    # ── Daily timeseries for the sparkline ────────────────────────
    series = db.fetch_all(
        """
        SELECT date_trunc('day', ts) AS day,
               COALESCE(SUM(lead_time_seconds), 0)::bigint AS seconds_saved,
               COUNT(*) AS auto_approvals
        FROM acceptance_signals
        WHERE tenant_id = %s
          AND signal    = 'auto_approved'
          AND ts        >= now() - (%s || ' days')::interval
        GROUP BY 1
        ORDER BY 1 ASC
        """,
        (tenant_id, str(days)),
    )

    by_day = []
    for r in series:
        s = int(r.get("seconds_saved") or 0)
        by_day.append({
            "date":           r["day"].date().isoformat(),
            "minutes_saved": round(s / 60.0, 1),
            "auto_approvals": int(r.get("auto_approvals") or 0),
        })

    return {
        "window_days":        days,
        "total_minutes_saved": round(seconds_saved / 60.0, 1),
        "total_hours_saved":   round(seconds_saved / 3600.0, 1),
        "auto_approvals":      auto_approvals,
        "specs_touched":       specs_touched,
        "by_day":              by_day,
    }


# ─────────────────────────────────────────────────────────────────────
# Customer endpoint — scoped to caller's tenant
# ─────────────────────────────────────────────────────────────────────


def _resolve_customer_tenant(request: Request) -> str:
    """Pull the tenant_id from the customer's session. Customer auth
    is a Google OAuth session cookie (api/auth.py)."""
    token = request.cookies.get("session")
    if not token:
        raise HTTPException(status_code=401, detail="not authenticated")
    sess = get_session(token)
    if not sess:
        raise HTTPException(status_code=401, detail="invalid session")
    tid = sess.get("tenant_id") if isinstance(sess, dict) else getattr(sess, "tenant_id", None)
    if not tid:
        raise HTTPException(status_code=403, detail="no tenant on session")
    return str(tid)


@router.get("/customer/time-saved")
def customer_time_saved(
    request: Request,
    days: int = Query(30, ge=1, le=365),
) -> dict[str, Any]:
    """Customer-scoped time-saved readout. Returns ZERO cost data —
    only minutes / hours / counts. Drives the /saved page."""
    tenant_id = _resolve_customer_tenant(request)
    return _summary_for_tenant(tenant_id, days)


# ─────────────────────────────────────────────────────────────────────
# Admin endpoint — per-tenant breakdown for ops
# ─────────────────────────────────────────────────────────────────────


@router.get("/admin/time-saved", dependencies=[Depends(verify_super_admin)])
def admin_time_saved(
    days: int = Query(30, ge=1, le=365),
    tenant_id: Optional[str] = Query(None, description="filter to one tenant"),
) -> dict[str, Any]:
    """Operator view. Without `tenant_id`, returns aggregate + per-
    tenant breakdown. With `tenant_id`, returns the same shape as
    the customer endpoint for that tenant."""

    if tenant_id:
        return _summary_for_tenant(tenant_id, days)

    # Aggregate across all tenants
    head = db.fetch_one(
        """
        SELECT
            COALESCE(SUM(lead_time_seconds), 0)::bigint AS seconds_saved,
            COUNT(*)                                    AS auto_approvals,
            COUNT(DISTINCT spec_id)                     AS specs_touched,
            COUNT(DISTINCT tenant_id)                   AS tenants_touched
        FROM acceptance_signals
        WHERE signal = 'auto_approved'
          AND ts     >= now() - (%s || ' days')::interval
        """,
        (str(days),),
    ) or {}

    per_tenant = db.fetch_all(
        """
        SELECT
            COALESCE(s.tenant_id, '<none>') AS tenant_id,
            t.name                          AS tenant_name,
            COALESCE(SUM(s.lead_time_seconds), 0)::bigint AS seconds_saved,
            COUNT(*)                                       AS auto_approvals,
            COUNT(DISTINCT s.spec_id)                      AS specs_touched
        FROM acceptance_signals s
        LEFT JOIN tenants t ON t.id = s.tenant_id
        WHERE s.signal = 'auto_approved'
          AND s.ts     >= now() - (%s || ' days')::interval
        GROUP BY 1, 2
        ORDER BY seconds_saved DESC
        """,
        (str(days),),
    )

    return {
        "window_days":        days,
        "total_minutes_saved": round((head.get("seconds_saved") or 0) / 60.0, 1),
        "total_hours_saved":   round((head.get("seconds_saved") or 0) / 3600.0, 1),
        "auto_approvals":      int(head.get("auto_approvals") or 0),
        "specs_touched":       int(head.get("specs_touched") or 0),
        "tenants_touched":     int(head.get("tenants_touched") or 0),
        "tenants": [
            {
                "tenant_id":      r["tenant_id"],
                "tenant_name":    r.get("tenant_name") or "(unnamed)",
                "minutes_saved":  round((r.get("seconds_saved") or 0) / 60.0, 1),
                "auto_approvals": int(r.get("auto_approvals") or 0),
                "specs_touched":  int(r.get("specs_touched") or 0),
            }
            for r in per_tenant
        ],
    }
