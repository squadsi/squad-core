"""api/ops_pipeline_events.py — read-only observability for the W0 event spine.

The harvest W0 canary needs a way to actually SEE pipeline_events: the plan's
gate is "the four kinds visible in one SQL query". /api/ops/run-sql is DDL-only
and RDS is VPC-private, so this small admin endpoint is the read path.

Read-only; no mutations. The raw ``detail`` jsonb (which can carry error
strings) is deliberately NOT returned — only kind/stage/model/ok/ts and a
truncated spec_id in the sample. Lives in its own module rather than the frozen
api/admin.py god-module.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from api.admin import verify_super_admin

router = APIRouter()

_KINDS = ("gate_decision", "failure_cause", "model_substitution", "stage_outcome")


@router.get(
    "/api/ops/self-backlog",
    dependencies=[Depends(verify_super_admin)],  # internal failure intel = super-admin only
)
async def self_backlog(window_days: int = 30):
    """Squad's self-improvement backlog (Stage 1): a ranked, evidence-linked
    ledger of Squad's OWN failure modes over the window, derived from
    pipeline_events(failure_cause) + costs, attributed to owning stages via a
    deterministic map. Squad-fix items in `backlog`; customer-env and infra
    causes are reported separately; `unknown_rate` + `sufficient` keep it honest."""
    from observability.failure_ledger import build_ledger  # noqa: PLC0415
    return {"ok": True, **build_ledger(window_days=window_days)}


@router.get(
    "/api/ops/self-dossier",
    dependencies=[Depends(verify_super_admin)],
)
async def self_dossier(window_days: int = 30):
    """Stage 2a′: the current Squad self-diagnosis dossier — the top Squad-owned
    failure cause + repro-grade evidence + a scope-bounded, injection-safe
    diagnosis brief. READ-ONLY; opens no PR, edits nothing."""
    from observability.self_dossier import build_dossier  # noqa: PLC0415
    return {"ok": True, **build_dossier(window_days=window_days)}


@router.get(
    "/api/ops/write-guard-invariants",
    dependencies=[Depends(verify_super_admin)],
)
async def write_guard_invariants(window_days: int = 7):
    """Harvest W1c — run the W1b honesty invariants over LIVE prod data (the
    same check the weekly worker cron runs): specs 'completed' with zero
    PR-bearing milestones, and 'complete' milestones still carrying an error.
    Read-only; never 500s."""
    from v2.write_guard_monitor import scan_write_guard_invariants
    return scan_write_guard_invariants(window_days)


@router.get(
    "/api/ops/gold-candidates",
    dependencies=[Depends(verify_super_admin)],
)
async def gold_candidates(window_days: int = 30, limit: int = 100):
    """QUALITY_PLAN P0.3 — intent gold-set candidates: specs the customer
    REVISED (the original request + their revise feedback), the raw material to
    label intent_matched y/n. The labeled set is the spec-vs-request judge's (A1)
    only valid FP oracle. Read-only, admin-gated."""
    from v2.gold_set import assemble_intent_gold_candidates
    return assemble_intent_gold_candidates(window_days, limit)


@router.get(
    "/api/ops/stuck-specs",
    dependencies=[Depends(verify_super_admin)],
)
async def stuck_specs(stuck_hours: int = 6, limit: int = 50):
    """Specs stuck mid-pipeline (active/non-terminal, updated_at older than
    stuck_hours) — the #1 failure mode (zombie/stuck) surfaced BEFORE the 24h
    sweep retires them. Watch this + pipeline_events to pinpoint the stall."""
    from v2.stuck_specs import scan_stuck_specs
    return scan_stuck_specs(stuck_hours, limit)


def _iso(v):
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else v


@router.get(
    "/api/ops/pipeline-events-summary",
    dependencies=[Depends(verify_super_admin)],
)
async def pipeline_events_summary(window_hours: int = 24):
    """Counts by kind + ok, recency per kind, all-time span, and a redacted
    recent sample over the last ``window_hours`` (clamped 1..720). Directly
    answers the W0 canary gate — is each of the four kinds landing?"""
    import db as _db

    try:
        hours = max(1, min(int(window_hours), 720))
    except (TypeError, ValueError):
        hours = 24

    out: dict = {
        "window_hours": hours,
        "total": 0,
        "by_kind": {k: 0 for k in _KINDS},
        "four_kinds_seen": False,
        "by_ok": {},
        "last_ts_by_kind": {},
        "first_ts": None,
        "last_ts": None,
        "recent": [],
        "table_present": True,
    }

    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT kind, count(*) AS n, max(ts) AS last_ts
                FROM pipeline_events
                WHERE ts >= now() - make_interval(hours => %s)
                GROUP BY kind
                """,
                (hours,),
            )
            for r in cur.fetchall():
                out["by_kind"][r["kind"]] = int(r["n"])
                out["last_ts_by_kind"][r["kind"]] = _iso(r["last_ts"])
            out["total"] = sum(out["by_kind"].values())
            out["four_kinds_seen"] = all(out["by_kind"][k] > 0 for k in _KINDS)

            cur.execute(
                """
                SELECT ok, count(*) AS n FROM pipeline_events
                WHERE ts >= now() - make_interval(hours => %s)
                GROUP BY ok
                """,
                (hours,),
            )
            for r in cur.fetchall():
                key = "true" if r["ok"] is True else "false" if r["ok"] is False else "null"
                out["by_ok"][key] = int(r["n"])

            cur.execute("SELECT min(ts) AS a, max(ts) AS b FROM pipeline_events")
            mm = cur.fetchone()
            if mm:
                out["first_ts"] = _iso(mm["a"])
                out["last_ts"] = _iso(mm["b"])

            cur.execute(
                """
                SELECT ts, kind, stage, model, ok, spec_id
                FROM pipeline_events
                ORDER BY ts DESC
                LIMIT 20
                """
            )
            for r in cur.fetchall():
                out["recent"].append({
                    "ts": _iso(r["ts"]),
                    "kind": r["kind"],
                    "stage": r["stage"],
                    "model": r["model"],
                    "ok": r["ok"],
                    "spec_id": (r["spec_id"][:16] if r["spec_id"] else None),
                })
    except Exception as e:  # table missing / DB blip — report, never 500
        out["table_present"] = False
        out["error"] = str(e)[:200]

    return out
