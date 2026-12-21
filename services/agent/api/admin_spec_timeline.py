"""api/admin_spec_timeline.py — Live timeline snapshot for one spec.

Mounted at /api/admin/specs/{spec_id}/timeline. Operator-only.

Returns a consolidated payload the /ops2 spec timeline page polls
every 2-3 seconds — cheaper than SSE through nginx + auth, and the
data already lives in the DB. Each call is one Postgres round-trip
that fans out across specs / todos / milestones / costs.

Payload shape:
  {
    ok: true,
    spec: { id, state, scope_hint, created_at, updated_at,
            tenant_id, tenant_name, idle_seconds, user_message },
    stages: [
      { name, status: pending|running|done|failed, started_at,
        finished_at, duration_seconds, cost_cents, calls }
    ],
    todos: [
      { id, order_idx, state, title, milestones: [
        { id, status, project_id, project_name, pr_url, pr_branch,
          commit_sha, heartbeat_age_seconds, last_error }
      ]}
    ],
    recent_calls: [
      { ts, stage, model, in_tokens, out_tokens, cache_read,
        latency_ms, amount_cents }
    ]  // last 20 LLM calls, newest first
  }
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

import db
from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin/specs", tags=["admin-spec-timeline"])


# Spec lifecycle stages we'll surface in the timeline UI. Order
# matters — the UI renders them in this order regardless of which
# fired first in the DB.
STAGES = (
    "discovery",
    "spec_generation",
    "analysis",
    "planning",
    "execution",
    "force_answer",
    "metadata",
    "validation",
)


def _serialize(obj: dict) -> dict:
    out = dict(obj)
    for k, v in list(out.items()):
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
    return out


@router.get(
    "/{spec_id}/timeline",
    dependencies=[Depends(verify_super_admin)],
)
async def spec_timeline(spec_id: str) -> dict[str, Any]:
    """Return a consolidated live-state snapshot of one spec."""
    if not spec_id:
        raise HTTPException(status_code=400, detail="spec_id required")

    try:
        with db.get_cursor() as cur:
            # Spec + tenant name (joined).
            cur.execute(
                """
                SELECT s.id, s.state, s.scope_hint, s.created_at, s.updated_at,
                       s.tenant_id, s.session_id, s.workspace_id,
                       s.user_message,
                       EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS idle_seconds,
                       t.name AS tenant_name
                FROM specs s
                LEFT JOIN tenants t ON t.id = s.tenant_id
                WHERE s.id = %s
                """,
                (spec_id,),
            )
            spec_row = cur.fetchone()
            if not spec_row:
                raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
            spec = _serialize(dict(spec_row))

            # Todos + milestones — single query joined so the UI can
            # render the hierarchy without N+1.
            cur.execute(
                """
                SELECT t.id AS todo_id, t.order_idx,
                       t.state AS todo_state,
                       (t.data->>'title') AS todo_title,
                       m.id AS ms_id, m.status AS ms_status,
                       m.title AS ms_title,
                       m.project_id, p.name AS project_name,
                       m.pr_url, m.pr_branch, m.commit_sha,
                       m.updated_at AS ms_updated_at,
                       EXTRACT(EPOCH FROM (NOW() - m.heartbeat_at))::int AS heartbeat_age_seconds,
                       COALESCE(
                           m.data->>'last_error',
                           m.data->>'recovery_reason',
                           m.data->>'failure_reason',
                           m.data->>'cancel_reason'
                       ) AS last_error
                FROM todos t
                LEFT JOIN milestones m ON m.todo_id = t.id
                LEFT JOIN projects p ON p.id = m.project_id
                WHERE t.spec_id = %s
                ORDER BY t.order_idx, m.id
                """,
                (spec_id,),
            )
            rows = cur.fetchall() or []
            todos_map: dict[str, dict[str, Any]] = {}
            for r in rows:
                tid = r["todo_id"]
                if tid not in todos_map:
                    todos_map[tid] = {
                        "id": tid,
                        "order_idx": r["order_idx"],
                        "state": r["todo_state"],
                        "title": r["todo_title"] or "",
                        "milestones": [],
                    }
                if r["ms_id"]:
                    todos_map[tid]["milestones"].append({
                        "id": r["ms_id"],
                        "status": r["ms_status"],
                        "title": r["ms_title"] or "",
                        "project_id": r["project_id"],
                        "project_name": r["project_name"] or r["project_id"],
                        "pr_url": r["pr_url"] or "",
                        "pr_branch": r["pr_branch"] or "",
                        "commit_sha": r["commit_sha"] or "",
                        "heartbeat_age_seconds": r["heartbeat_age_seconds"],
                        "last_error": (r["last_error"] or "")[:300],
                        "updated_at": r["ms_updated_at"].isoformat() if r["ms_updated_at"] else None,
                    })
            todos = sorted(todos_map.values(), key=lambda t: t["order_idx"])

            # Stage roll-up — by stage from costs, plus a running/done
            # signal derived from min/max timestamps.
            cur.execute(
                """
                SELECT COALESCE(metadata->>'stage', '') AS stage,
                       COUNT(*) AS calls,
                       COALESCE(SUM(amount_cents), 0) AS cents,
                       MIN(ts) AS first_ts,
                       MAX(ts) AS last_ts
                FROM costs
                WHERE spec_id = %s
                GROUP BY COALESCE(metadata->>'stage', '')
                """,
                (spec_id,),
            )
            cost_by_stage: dict[str, dict[str, Any]] = {}
            for r in cur.fetchall() or []:
                cost_by_stage[r["stage"] or ""] = {
                    "calls": int(r["calls"] or 0),
                    "cents": int(r["cents"] or 0),
                    "first_ts": r["first_ts"].isoformat() if r["first_ts"] else None,
                    "last_ts": r["last_ts"].isoformat() if r["last_ts"] else None,
                }
            stages = []
            spec_state = (spec.get("state") or "").lower()
            for name in STAGES:
                entry = cost_by_stage.get(name)
                status = "pending"
                started_at = None
                finished_at = None
                if entry:
                    started_at = entry.get("first_ts")
                    finished_at = entry.get("last_ts")
                    # Heuristic: stage is "running" if it's the active
                    # one matched by the current session/spec state.
                    # Otherwise if any cost rows exist, treat as done.
                    if name in spec_state:
                        status = "running"
                    else:
                        status = "done"
                stages.append({
                    "name": name,
                    "status": status,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "cost_cents": (entry or {}).get("cents", 0),
                    "calls": (entry or {}).get("calls", 0),
                })

            # Recent LLM calls — last 20 across all stages, newest first.
            cur.execute(
                """
                SELECT ts, COALESCE(metadata->>'stage', '') AS stage,
                       model, input_tokens, output_tokens,
                       cache_read_tokens, latency_ms, amount_cents
                FROM costs
                WHERE spec_id = %s
                ORDER BY ts DESC
                LIMIT 20
                """,
                (spec_id,),
            )
            recent_calls = [
                {
                    "ts": r["ts"].isoformat() if r["ts"] else None,
                    "stage": r["stage"] or "",
                    "model": r["model"] or "",
                    "in_tokens": int(r["input_tokens"] or 0),
                    "out_tokens": int(r["output_tokens"] or 0),
                    "cache_read": int(r["cache_read_tokens"] or 0),
                    "latency_ms": int(r["latency_ms"] or 0),
                    "amount_cents": int(r["amount_cents"] or 0),
                }
                for r in (cur.fetchall() or [])
            ]
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:500]}"}

    return {
        "ok": True,
        "spec": spec,
        "stages": stages,
        "todos": todos,
        "recent_calls": recent_calls,
    }


@router.get(
    "/{spec_id}/rounds",
    dependencies=[Depends(verify_super_admin)],
)
async def spec_rounds(spec_id: str) -> dict[str, Any]:
    """Per-stage AGENTIC ROUND accounting for one spec + a wasted-round
    estimate — 'how many rounds did each stage take, and were any rounds
    unnecessary?'

    Source: llm_decisions rows with kind='agentic_run' (one row per
    analysis/planning agent run, carrying decision.rounds + decision.ok),
    joined to the spec by spec_id OR the spec's session_id.

    Waste model (honest, no double count): a stage needs ONE clean pass.
    The rounds of the FIRST successful run are 'useful'; everything else on
    that stage — failed runs, and re-runs after the first success (retries,
    chain-walk re-planning) — is 'wasted' (rework the customer didn't need).
    `cap_hit` separately flags a run that burned right up to its round cap
    (likely thrashing / didn't converge).
    """
    if not spec_id:
        raise HTTPException(status_code=400, detail="spec_id required")

    with db.get_cursor() as cur:
        cur.execute("SELECT session_id FROM specs WHERE id = %s", (spec_id,))
        srow = cur.fetchone()
        if not srow:
            raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
        session_id = srow.get("session_id") or ""

        cur.execute(
            """
            SELECT task_type,
                   COALESCE((decision->>'rounds')::int, 0)      AS rounds,
                   COALESCE((decision->>'ok')::boolean, FALSE)  AS ok,
                   (error IS NOT NULL AND error <> '')          AS errored,
                   model, created_at
            FROM llm_decisions
            WHERE kind = 'agentic_run'
              AND (spec_id = %s OR (session_id <> '' AND session_id = %s))
            ORDER BY task_type, created_at
            """,
            (spec_id, session_id),
        )
        rows = cur.fetchall() or []

    records = [
        {
            "stage": r.get("task_type") or "unknown",
            "rounds": int(r.get("rounds") or 0),
            "ok": bool(r.get("ok")) and not bool(r.get("errored")),
        }
        for r in rows
    ]

    # Live effective cap per stage (so cap_hit reflects the CURRENT ops setting).
    def _cap_lookup(stage: str):
        try:
            from v2 import stage_rounds as _sr
            return _sr.get(stage)
        except Exception:
            return None

    summary = summarize_rounds(records, _cap_lookup)
    return {
        "ok": True,
        "spec_id": spec_id,
        "session_id": session_id,
        "instrumented_stages": "analysis, planning, execution (agentic_run rows; "
                               "execution = per-todo executor loop, one row per todo "
                               "— NOT yet todo-aware in the waste model, so a "
                               "multi-todo spec shows cross-todo runs as 'rework'); "
                               "discovery loops are not yet in llm_decisions",
        **summary,
    }


def summarize_rounds(records, cap_lookup) -> dict[str, Any]:
    """Pure aggregation of per-run round records into a per-stage report +
    wasted-round estimate. `records` = [{stage, rounds, ok}]; `cap_lookup`
    = stage → effective cap (or None). No DB, no I/O — unit-testable.

    Waste model: a stage needs ONE clean pass. Rounds of the first
    successful run are useful; all other rounds on that stage (failed runs +
    re-runs after the first success) are wasted rework.
    """
    per_stage: dict[str, list[dict]] = {}
    for rec in records:
        per_stage.setdefault(rec["stage"], []).append(rec)

    stages_out: list[dict[str, Any]] = []
    total_rounds = total_useful = total_wasted = 0
    for st, runs in per_stage.items():
        cap = cap_lookup(st)
        stage_total = sum(r["rounds"] for r in runs)
        first_ok = next((r["rounds"] for r in runs if r["ok"]), None)
        useful = first_ok if first_ok is not None else 0
        wasted = (stage_total - useful) if first_ok is not None else 0
        cap_hits = sum(1 for r in runs if cap and r["rounds"] >= cap) if cap else 0
        total_rounds += stage_total
        total_useful += useful
        total_wasted += wasted
        stages_out.append({
            "stage": st,
            "runs": len(runs),
            "total_rounds": stage_total,
            "useful_rounds": useful,
            "wasted_rounds": wasted,
            "failed_runs": sum(1 for r in runs if not r["ok"]),
            "failed_rounds": sum(r["rounds"] for r in runs if not r["ok"]),
            "retries": max(0, len(runs) - 1),
            "effective_cap": cap,
            "cap_hits": cap_hits,
            "max_run_rounds": max((r["rounds"] for r in runs), default=0),
            "had_success": first_ok is not None,
        })

    stages_out.sort(key=lambda x: -x["wasted_rounds"])
    worst = stages_out[0] if stages_out and stages_out[0]["wasted_rounds"] > 0 else None
    return {
        "totals": {
            "agentic_rounds": total_rounds,
            "useful_rounds": total_useful,
            "wasted_rounds": total_wasted,
            "waste_pct": round(100 * total_wasted / total_rounds, 1) if total_rounds else 0.0,
        },
        "worst_stage": (
            None if not worst else
            f"{worst['stage']}: {worst['wasted_rounds']} wasted "
            f"of {worst['total_rounds']} rounds across {worst['runs']} runs"
        ),
        "by_stage": stages_out,
    }


__all__ = ["router"]
