"""v2/orchestration/estimate_shadow.py — pre-approval cost estimate, SHADOW
(A+++ 5.2, Track ③).

Devin refuses to estimate cost; Squad's metering depth makes an honest
estimate possible: the per-tenant, per-scope_class distribution of REAL
completed-spec costs from the costs ledger. Phase I ships shadow only —
compute + one structured `estimate_shadow` log line at the approval-card
moment, render NOTHING — so calibration (would-have-said range vs the spec's
actual final cost) is measured on live traffic before any customer sees a
number. The honesty rail for the eventual render is already encoded here:
the estimate is a range (p50–p90) with its sample size and basis, never a
point number.

Flag: runtime `estimate_shadow` (DB flag via flags.service, default OFF ⇒
dark; tenant-scopable for the canary). Fail-open: nothing in this module may
raise into the approval path.
"""
from __future__ import annotations

import math
from typing import Any, Optional

import db
from flags import is_on
from observability.logging import get_logger

log = get_logger("estimate_shadow")

# Below this many same-scope-class tenant specs, fall back to the fleet
# distribution (labeled — a young tenant must never see a confident number
# built on 2 data points once this renders).
MIN_TENANT_SAMPLE = 5
WINDOW_DAYS = 90
MAX_SAMPLE = 200


def summarize_cents(vals: list[float]) -> Optional[dict[str, Any]]:
    """Nearest-rank p50/p90 over positive cent values. Pure; None on empty."""
    clean = sorted(v for v in vals if isinstance(v, (int, float)) and v > 0)
    if not clean:
        return None

    def _pct(p: float) -> float:
        rank = max(1, math.ceil(p * len(clean)))
        return clean[rank - 1]

    return {
        "sample_n": len(clean),
        "p50_cents": round(_pct(0.50), 2),
        "p90_cents": round(_pct(0.90), 2),
    }


def _historical_spec_cents(
    scope_class: str, tenant_id: Optional[str]
) -> list[float]:
    """Total ledger cost (micros → cents) per completed spec of the same
    scope_class, last WINDOW_DAYS. tenant_id=None ⇒ fleet-wide."""
    tenant_clause = "AND s.tenant_id = %(tenant_id)s" if tenant_id else ""
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT SUM(c.amount_micros)::float / 10000.0 AS cents
            FROM specs s
            JOIN v2_sessions vs ON vs.id = s.session_id
            JOIN costs c ON c.spec_id = s.id
            WHERE s.state IN ('completed', 'partial_success')
              AND s.created_at > now() - make_interval(days => %(days)s)
              AND LOWER(COALESCE(vs.data->>'discovery_scope_class', '')) = %(sc)s
              {tenant_clause}
            GROUP BY s.id
            HAVING SUM(c.amount_micros) > 0
            LIMIT %(lim)s
            """,
            {"tenant_id": tenant_id, "days": WINDOW_DAYS,
             "sc": scope_class, "lim": MAX_SAMPLE},
        )
        return [float(r["cents"]) for r in (cur.fetchall() or [])]


def _session_scope_class(session_id: str) -> str:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT LOWER(COALESCE(data->>'discovery_scope_class','')) AS sc "
            "FROM v2_sessions WHERE id = %s",
            (session_id,),
        )
        row = cur.fetchone()
        return (row["sc"] if row else "") or "unknown"


def _tenant_cap_cents(tenant_id: Optional[str]) -> Optional[int]:
    if not tenant_id:
        return None
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT cost_cap_cents_per_spec FROM tenants WHERE id = %s",
            (tenant_id,),
        )
        row = cur.fetchone()
        return row["cost_cap_cents_per_spec"] if row else None


def compute_estimate(
    scope_class: str, tenant_id: Optional[str]
) -> dict[str, Any]:
    """The would-be estimate: tenant distribution first, fleet fallback below
    MIN_TENANT_SAMPLE, basis='none' when even the fleet has no data."""
    tenant_summ = (
        summarize_cents(_historical_spec_cents(scope_class, tenant_id))
        if tenant_id else None
    )
    if tenant_summ and tenant_summ["sample_n"] >= MIN_TENANT_SAMPLE:
        return {"basis": "tenant", **tenant_summ}
    fleet_summ = summarize_cents(_historical_spec_cents(scope_class, None))
    if fleet_summ:
        return {"basis": "fleet", **fleet_summ}
    return {"basis": "none", "sample_n": 0, "p50_cents": None, "p90_cents": None}


def log_for_spec(
    spec_id: str, session_id: str, tenant_id: Optional[str]
) -> Optional[dict[str, Any]]:
    """Shadow chokepoint, called at the approval-card moment. Returns the
    logged payload (for tests/ops), None when dark or on any failure."""
    try:
        if not is_on("estimate_shadow", tenant_id=tenant_id or None, default=False):
            return None
        scope_class = _session_scope_class(session_id)
        payload = {
            "spec_id": spec_id,
            "tenant_id": tenant_id or "",
            "scope_class": scope_class,
            "cap_cents": _tenant_cap_cents(tenant_id),
            **compute_estimate(scope_class, tenant_id),
        }
        log.info("estimate_shadow", **payload)
        from flags.shadow_liveness import bump
        bump("estimate_shadow")
        return payload
    except Exception as e:  # noqa: BLE001 — never raise into the approval path
        log.warning("estimate_shadow_failed", spec_id=spec_id, error=str(e))
        return None


__all__ = ["log_for_spec", "compute_estimate", "summarize_cents"]
