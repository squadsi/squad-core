"""api/admin_failure_modes.py — aggregate WHY specs fail (Phase-1 observability).

Mounted at /api/admin/failure-modes. Operator-only.

The single biggest blocker to reliability is that failure reasons are
SCATTERED — milestone.error, data.last_error, data.failure_cause,
data.recovery_reason, data.no_diff, plus the spec.state — so nobody can
see the TOP failure modes at a glance; you have to open specs one by one.

This endpoint reads the scattered signals across recently-failed specs,
classifies each non-OK milestone into a NAMED failure mode (plan_parse,
zombie/no-heartbeat, planner_refused, empty_plan, preflight, push,
cost_cap, clarification, approval_denied, infra, timeout, no-op, other),
and returns counts + sample reasons per mode. This is the foundation for
driving completion rate up: fix the biggest bucket first.
"""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, Query

import db
from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin", tags=["admin-failure-modes"])

# (regex, bucket) — first match wins; most-specific patterns first.
_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"PLAN_PARSE_FAILED", re.I), "plan_parse_failed"),
    (re.compile(r"no heartbeat|sweep marked failed|stranded|orphan|recovery never converged|zombie_sweep|cleanly retiring|recovery[_ ]attempts|non-terminal", re.I), "zombie_no_heartbeat"),
    (re.compile(r"planner.{0,20}refus|kept refus|code could not be located|research-shaped", re.I), "planner_refused"),
    (re.compile(r"empty[_ ]?plan|machine_plan has no|emitted_empty", re.I), "empty_plan"),
    (re.compile(r"preflight|codebuild|build failed", re.I), "preflight_build_failed"),
    (re.compile(r"no \.git|push.{0,12}fail|workspace.{0,15}(missing|no \.git)", re.I), "push_failed"),
    (re.compile(r"cost[_ ]?cap|cap_exceeded", re.I), "cost_cap"),
    (re.compile(r"clarif|ask_user|needs (your )?input", re.I), "needs_clarification"),
    (re.compile(r"approval[_ ]?denied|\bdenied\b", re.I), "approval_denied"),
    (re.compile(r"github|auth|\bclone\b|repo.{0,15}(unreachable|not found)|token", re.I), "infra_github"),
    (re.compile(r"timeout|timed out|deadline", re.I), "timeout"),
]


def _classify(text: str) -> str:
    for rx, bucket in _RULES:
        if rx.search(text or ""):
            return bucket
    return "other"


def _failure_text(m: dict) -> str:
    """Best-effort consolidation of a milestone's scattered failure signals."""
    data = m.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    data = data if isinstance(data, dict) else {}
    parts = [
        m.get("error") or "",
        data.get("last_error") or "",
        data.get("failure_cause") or "",
        data.get("recovery_reason") or "",
        data.get("cancel_reason") or "",
    ]
    if data.get("no_diff"):
        parts.append("NO_CHANGES_NEEDED no-op: " + str(data.get("no_diff_reason") or ""))
    return " | ".join(p for p in parts if p)


@router.get("/failure-modes", dependencies=[Depends(verify_super_admin)])
def failure_modes(
    days: int = Query(default=7, ge=1, le=90),
    tenant_id: str = Query(default=""),
) -> dict[str, Any]:
    """Aggregate failure reasons across recently-failed specs into named modes."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.id, m.status, m.data, m.todo_id,
                       s.id AS spec_id, s.state AS spec_state, s.tenant_id
                  FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                  JOIN specs s ON s.id = t.spec_id
                 WHERE s.updated_at > now() - make_interval(days => %s)
                   AND s.state IN ('failed', 'partial_success', 'cancelled', 'expired')
                   AND (%s = '' OR s.tenant_id = %s)
                """,
                (days, tenant_id, tenant_id),
            )
            rows = cur.fetchall() or []
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    buckets: dict[str, dict] = {}
    failed_specs: set[str] = set()
    failed_ms = 0
    for r in rows:
        st = (r.get("status") or "").lower()
        if st in ("complete", "completed", "skipped"):
            continue  # only the non-OK milestones explain the failure
        failed_ms += 1
        sid = r.get("spec_id") or ""
        failed_specs.add(sid)
        text = _failure_text(r)
        mode = _classify(text)
        b = buckets.setdefault(mode, {"ms": 0, "specs": set(), "samples": []})
        b["ms"] += 1
        b["specs"].add(sid)
        if len(b["samples"]) < 3 and text:
            b["samples"].append(text[:200])

    modes = [
        {
            "mode": name,
            "milestones": b["ms"],
            "specs": len(b["specs"]),
            "pct_of_failed_milestones": round(100.0 * b["ms"] / failed_ms, 1) if failed_ms else 0.0,
            "samples": b["samples"],
        }
        for name, b in sorted(buckets.items(), key=lambda kv: -kv[1]["ms"])
    ]
    # Live zombie backlog: non-terminal milestones sitting on ALREADY-
    # terminal specs RIGHT NOW — exactly what the 2026-06-27 orphan-sweep
    # broadening retires. Direct before/after impact metric: should drain
    # to ~0 within the staleness window once the fix runs.
    live_zombies: int | None = None
    try:
        with db.get_cursor() as cur2:
            cur2.execute(
                """
                SELECT COUNT(*) AS n
                  FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                  JOIN specs s ON s.id = t.spec_id
                 WHERE s.state IN ('failed', 'cancelled', 'expired', 'partial_success')
                   AND m.status IN ('planning', 'executing')
                   AND (%s = '' OR s.tenant_id = %s)
                """,
                (tenant_id, tenant_id),
            )
            _r2 = cur2.fetchone()
            live_zombies = int((_r2 or {}).get("n") or 0)
    except Exception:
        live_zombies = None

    return {
        "ok": True,
        "window_days": days,
        "failed_specs": len(failed_specs),
        "failed_milestones": failed_ms,
        "live_zombie_backlog": live_zombies,
        "modes": modes,
    }
