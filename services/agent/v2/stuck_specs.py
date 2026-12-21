"""v2/stuck_specs.py — surface specs stuck mid-pipeline BEFORE the 24h sweep.

The 2026-07-04 forensic sweep found the #1 failure mode is zombie/stuck specs:
correct analysis, then the spec sits non-terminal until zombie_sweep retires it
after ~24h and the customer gets nothing. This lists ACTIVE (non-terminal) specs
whose updated_at is older than `stuck_hours`, so ops can see + intervene EARLY
(and pinpoint the stall via pipeline_events) instead of waiting for the sweep.
Read-only, never raises.
"""
from __future__ import annotations

from collections import Counter
from typing import Any


def _iso(v):
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else v


def scan_stuck_specs(stuck_hours: int = 6, limit: int = 50) -> dict[str, Any]:
    try:
        hrs = max(1, min(int(stuck_hours), 720))
    except (TypeError, ValueError):
        hrs = 6
    try:
        lim = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        lim = 50

    out: dict[str, Any] = {
        "stuck_hours": hrs, "count": 0, "by_state": {}, "specs": [], "ok": True,
    }
    try:
        import db as _db
        from v2.states import SPEC_TERMINAL

        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT count(*) OVER() AS total, id, ref_code, state, user_message,
                       updated_at,
                       EXTRACT(EPOCH FROM (now() - updated_at)) / 3600.0 AS stuck_h
                FROM specs
                WHERE NOT (state = ANY(%s))
                  AND updated_at < now() - make_interval(hours => %s)
                ORDER BY updated_at ASC
                LIMIT %s
                """,
                (list(SPEC_TERMINAL), hrs, lim),
            )
            rows = cur.fetchall() or []
            if rows:
                out["count"] = int(rows[0]["total"])
            bs: Counter = Counter()
            for r in rows:
                bs[r["state"]] += 1
                out["specs"].append({
                    "spec_id": str(r["id"])[:20],
                    "ref_code": r.get("ref_code"),
                    "state": r.get("state"),
                    "stuck_hours": round(float(r.get("stuck_h") or 0), 1),
                    "request": (r.get("user_message") or "")[:120],
                    "updated_at": _iso(r.get("updated_at")),
                })
            out["by_state"] = dict(bs)
    except Exception as e:  # DB blip — report, never raise
        out["ok"] = False
        out["error"] = str(e)[:200]
    return out
