"""api/admin_latency.py — latency as a first-class ops metric (A+++ 3.4).

Cost has a scoreboard; wall-clock never did. costs.latency_ms (migration
046) has recorded per-call latency all along — this surfaces it: per-stage
percentiles for the fleet or one tenant, the per-spec "where did the time
go" breakdown (mirror of the round-waste report), and scoreboard metric 12 —
p50 wall-clock of completed 1-todo specs against the published ≤12min
message→PR target. A visible number the fleet is managed against, exactly
like cost/spec; no enforcement, no deadline (founder rule: no deadlines on
real work).

Mounted at /api/admin/latency/*. Read-only.
"""
from __future__ import annotations

import math
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query

import db
from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin/latency", tags=["admin-latency"])

ONE_TODO_TARGET_MIN = 12.0  # scoreboard metric 12 (A+++ §8)


def percentiles(vals: list[float]) -> Optional[dict[str, Any]]:
    """Nearest-rank p50/p90 — same convention as estimate_shadow. Pure."""
    clean = sorted(v for v in vals if isinstance(v, (int, float)) and v >= 0)
    if not clean:
        return None

    def _pct(p: float) -> float:
        return clean[max(1, math.ceil(p * len(clean))) - 1]

    return {"n": len(clean),
            "p50": round(_pct(0.50), 1),
            "p90": round(_pct(0.90), 1)}


def stage_shares(stage_ms: dict[str, float]) -> list[dict[str, Any]]:
    """The 'where did the time go' bar: per-stage active-time share, largest
    first (deterministic tie-break on stage name). Pure."""
    total = sum(v for v in stage_ms.values() if v > 0)
    rows = [
        {"stage": s, "minutes": round(ms / 60_000.0, 2),
         "share_pct": round(100.0 * ms / total, 1) if total else 0.0}
        for s, ms in stage_ms.items() if ms > 0
    ]
    return sorted(rows, key=lambda r: (-r["minutes"], r["stage"]))


@router.get("/stages", dependencies=[Depends(verify_super_admin)])
def stage_latency(
    hours: int = Query(default=168, ge=1, le=1440),
    tenant_id: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Per-stage wall-clock percentiles over the window (fleet, or one
    tenant), plus scoreboard metric 12: completed 1-todo spec wall-clock
    vs the 12-minute target."""
    tenant_clause = "AND tenant_id = %(tenant_id)s" if tenant_id else ""
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT COALESCE(stage, 'unknown') AS stage,
                   COUNT(*)                                                    AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)     AS p50_ms,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY latency_ms)     AS p90_ms,
                   SUM(latency_ms)                                             AS total_ms
            FROM costs
            WHERE latency_ms IS NOT NULL
              AND ts > now() - make_interval(hours => %(hours)s)
              {tenant_clause}
            GROUP BY COALESCE(stage, 'unknown')
            ORDER BY SUM(latency_ms) DESC
            """,
            {"hours": hours, "tenant_id": tenant_id},
        )
        stages = [
            {"stage": r["stage"], "calls": int(r["n"]),
             "p50_ms": round(float(r["p50_ms"] or 0)),
             "p90_ms": round(float(r["p90_ms"] or 0)),
             "total_minutes": round(float(r["total_ms"] or 0) / 60_000.0, 1)}
            for r in (cur.fetchall() or [])
        ]

        # Metric 12: message→last-activity wall-clock of completed 1-todo
        # specs. Includes any human approval wait — labeled, not hidden:
        # that IS what the customer experiences.
        cur.execute(
            f"""
            SELECT EXTRACT(EPOCH FROM (MAX(c.ts) - s.created_at)) / 60.0 AS wall_min
            FROM specs s
            JOIN costs c ON c.spec_id = s.id
            WHERE s.state = 'completed'
              AND s.created_at > now() - make_interval(hours => %(hours)s)
              AND (SELECT COUNT(*) FROM todos t WHERE t.spec_id = s.id) = 1
              {"AND s.tenant_id = %(tenant_id)s" if tenant_id else ""}
            GROUP BY s.id, s.created_at
            """,
            {"hours": hours, "tenant_id": tenant_id},
        )
        walls = [float(r["wall_min"]) for r in (cur.fetchall() or [])]

    one_todo = percentiles(walls)
    return {
        "ok": True,
        "window_hours": hours,
        "tenant_id": tenant_id,
        "stages": stages,
        "one_todo_spec_wall_clock_min": {
            **(one_todo or {"n": 0, "p50": None, "p90": None}),
            "target_p50": ONE_TODO_TARGET_MIN,
            "note": "message→last-activity incl. human approval wait — "
                    "the customer's clock, not just Squad's",
        },
    }


@router.get("/spec/{spec_id}", dependencies=[Depends(verify_super_admin)])
def spec_latency(spec_id: str) -> dict[str, Any]:
    """Where did the time go for ONE spec: per-stage active time + shares,
    total active vs total wall-clock (the gap = queue/approval/build wait)."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(stage, 'unknown') AS stage,
                   SUM(latency_ms) AS ms, COUNT(*) AS n,
                   MIN(ts) AS first_ts, MAX(ts) AS last_ts
            FROM costs
            WHERE spec_id = %s AND latency_ms IS NOT NULL
            GROUP BY COALESCE(stage, 'unknown')
            """,
            (spec_id,),
        )
        rows = cur.fetchall() or []
        cur.execute("SELECT created_at, state FROM specs WHERE id = %s", (spec_id,))
        spec = cur.fetchone()

    if not rows:
        return {"ok": True, "spec_id": spec_id, "stages": [],
                "note": "no latency telemetry rows for this spec"}

    stage_ms = {r["stage"]: float(r["ms"] or 0) for r in rows}
    first = min(r["first_ts"] for r in rows)
    last = max(r["last_ts"] for r in rows)
    active_min = round(sum(stage_ms.values()) / 60_000.0, 2)
    start = spec["created_at"] if spec and spec.get("created_at") else first
    wall_min = round((last - start).total_seconds() / 60.0, 2)

    return {
        "ok": True,
        "spec_id": spec_id,
        "state": (spec or {}).get("state"),
        "stages": stage_shares(stage_ms),
        "active_minutes": active_min,
        "wall_clock_minutes": wall_min,
        "wait_minutes": round(max(0.0, wall_min - active_min), 2),
        "note": "wait = wall − active: queue + approval + build/tool time "
                "not attributed to an LLM call",
    }


__all__ = ["router", "percentiles", "stage_shares"]
