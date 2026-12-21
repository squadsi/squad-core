"""api/admin_experiment.py — planning diagnostics read-outs (super-admin).

Mounted at /api/admin/experiment/*: replan-reasons (why planning re-ran) and
acceptance-gaps. The convergence A/B read-out (only used by the removed Ops v1
Models ▸ Experiments page; the experiment flag is off) was deleted 2026-10-26.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

import db
from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin/experiment", tags=["admin-experiment"])


def _replan_reason_class(err: str) -> str:
    """Normalize a planning agentic_run `error` into a cause class so the
    re-run breakdown is groupable. _log_unified_decision writes 'no_output',
    'gate_blocked: <reason>', or '' (success). For gate_blocked we KEEP the
    specific gate reason (truncated) — a plan-quality gate re-run is
    P1.4-adjacent, a provider/no-output re-run is a model-reliability issue that
    the completeness prompt cannot fix."""
    e = (err or "").strip()
    if not e:
        return "ok"
    low = e.lower()
    if low.startswith("gate_blocked"):
        reason = e.split(":", 1)[1].strip() if ":" in e else ""
        return "gate: " + (reason[:48] if reason else "unspecified")
    if "no_output" in low:
        return "no_output (model produced nothing)"
    if any(t in low for t in ("provider", "rate", "timeout", "429", "5xx")):
        return "provider_error (chain-walk)"
    if "too short" in low or "too_short" in low:
        return "too_short (deterministic floor)"
    return e[:48]


@router.get("/replan-reasons", dependencies=[Depends(verify_super_admin)])
def replan_reasons(hours: int = Query(default=168, ge=1, le=720)) -> dict[str, Any]:
    """Attribute PLANNING re-runs by cause. /rounds shows planning re-runs are
    common (~64% of specs) but not WHY — this splits the `error` field of the
    planning agentic_run rows into cause classes so we can tell plan-quality
    re-runs (P1.4's neighbourhood) apart from model-retry / provider re-runs
    (which a completeness prompt cannot fix) BEFORE investing in the lever.

    A 'rerun' here = a planning agentic_run row that carried a non-empty error
    (the run that FAILED and triggered the next attempt). Execution-driven
    re-plans via the PLAN_VERIFY / plan_incomplete gates are NOT counted (those
    gates are off/elsewhere in prod) — see the convergence /rounds note."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(error, '')                      AS error,
                   session_id
            FROM llm_decisions
            WHERE kind = 'agentic_run' AND task_type = 'planning'
              AND created_at > now() - make_interval(hours => %s)
            """,
            (hours,),
        )
        rows = cur.fetchall() or []

    total_runs = len(rows)
    specs = {r.get("session_id") for r in rows if r.get("session_id")}
    failed = [r for r in rows if (r.get("error") or "").strip()]
    reasons: dict[str, int] = {}
    for r in failed:
        c = _replan_reason_class(r.get("error"))
        reasons[c] = reasons.get(c, 0) + 1
    breakdown = [
        {"reason": k, "count": v,
         "pct_of_reruns": round(100 * v / len(failed), 1) if failed else 0.0}
        for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])
    ]
    return {
        "ok": True,
        "window_hours": hours,
        "planning_runs_total": total_runs,
        "planning_specs": len(specs),
        "planning_reruns": len(failed),
        "reruns_per_spec": round(len(failed) / len(specs), 2) if specs else 0.0,
        "reason_breakdown": breakdown,
        "note": (
            "P1.4 (plan-completeness) can only move re-runs caused by plan quality "
            "(gate:* reasons). no_output / provider_error re-runs are model "
            "reliability — a completeness prompt will not touch them."
        ),
    }


@router.get("/acceptance-gaps", dependencies=[Depends(verify_super_admin)])
def acceptance_gaps(hours: int = Query(default=336, ge=1, le=1440)) -> dict[str, Any]:
    """Specs that shipped acceptance criteria NO todo covers — the spec-
    correctness measurement substrate. spec_generator already detects these
    (a criterion with empty covered_by_todo_titles) but the signal was
    discarded; it is now persisted on specs.analysis.acceptance_coverage_gaps.

    This is the FALSE-POSITIVE measurement that must come before any enforcing
    gate: an orphaned criterion is sometimes a real miss (the verified dropped
    "attendance" on spec_cd3272bbcd0c465b) and sometimes already satisfied by
    existing code ("issues a certificate" when issuance already exists). Cross-
    check the samples by hand to size the FP rate, THEN wire the honest gate."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, state, created_at, user_message,
                   analysis->'acceptance_coverage_gaps' AS gaps
            FROM specs
            WHERE created_at > now() - make_interval(hours => %s)
              AND analysis ? 'acceptance_coverage_gaps'
              AND jsonb_array_length(COALESCE(analysis->'acceptance_coverage_gaps', '[]'::jsonb)) > 0
            ORDER BY created_at DESC
            LIMIT 100
            """,
            (hours,),
        )
        rows = cur.fetchall() or []
        # denominator: specs with the field present at all (instrumented specs)
        cur.execute(
            """
            SELECT count(*) AS n FROM specs
            WHERE created_at > now() - make_interval(hours => %s)
              AND analysis ? 'acceptance_coverage_gaps'
            """,
            (hours,),
        )
        instrumented = int((cur.fetchone() or {}).get("n", 0) or 0)

    samples = [
        {
            "id": r["id"], "state": r["state"],
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "task": (r.get("user_message") or "").replace("\n", " ")[:80],
            "uncovered_criteria": r.get("gaps") or [],
        }
        for r in rows
    ]
    return {
        "ok": True,
        "window_hours": hours,
        "instrumented_specs": instrumented,
        "specs_with_uncovered_criteria": len(rows),
        "pct_with_gaps": round(100 * len(rows) / instrumented, 1) if instrumented else None,
        "note": (
            "Each sample's uncovered_criteria must be hand-checked: real miss vs "
            "already-satisfied-by-existing-code. That FP rate gates the enforcing "
            "acceptance gate — do not block/annotate on this raw signal alone."
        ),
        "samples": samples,
    }


def _flag_raw() -> str:
    try:
        from flags import get as _g
        return str(_g("convergence_measure", default="off") or "off").strip().lower()
    except Exception:
        return "off"


__all__ = ["router"]
