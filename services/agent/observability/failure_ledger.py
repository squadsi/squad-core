"""observability/failure_ledger.py — Squad's self-improvement backlog (Stage 1).

The A++ hardened form of "Squad-develops-itself Stage 1" (a graph was the wrong
abstraction at this scale — see the adversarial review). This is a ranked,
evidence-linked ledger of Squad's OWN failure modes, derived at read-time from
tables that already exist:

  * pipeline_events (kind='failure_cause') — the coarse cause a milestone/spec
    terminally failed on, written by v2/spec.py on terminal failure.
  * costs — per-call cost by spec (best-effort enrichment).

Attribution is deterministic and reviewable: CAUSE_OWNER maps each of the 16
classifier buckets (v2/orchestration/spec_pipeline_v2._CASCADE_CAUSE_PATTERNS) to
an owning Squad stage + an ownership CLASS (squad | customer_env | infra). Only
`squad`-class causes are Squad-fix backlog; customer-env and infra buckets are
reported separately (real ops info, not a Squad bug).

Ranking = frequency (DISTINCT spec_id — never raw event count, which would
over-weight retry storms) × recency, mirroring v2.lessons.rank. NO graph, NO
centrality, NO inferred causality — those did not survive review.

The ledger is honest about its own blind spot: it always reports `unknown_rate`
(share of failures the classifier couldn't bucket), and when that is high the
top backlog item becomes "extend the classifier — the ledger is blind to X%."
Everything here is best-effort and never raises.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.failure_ledger")

# cause key → (owning stage, ownership class). Keys mirror the 16 buckets in
# v2/orchestration/spec_pipeline_v2._CASCADE_CAUSE_PATTERNS.
#   squad        — a Squad component to FIX (the backlog).
#   customer_env — the customer's GitHub/repo/build environment (not our bug).
#   infra        — Squad infra hiccup / janitor cleanup (not a work failure).
CAUSE_OWNER: dict[str, tuple[str, str]] = {
    "planner_blocked":         ("planner",      "squad"),
    "plan_hallucinated_files": ("planner",      "squad"),
    "planner_summary_dirty":   ("planner",      "squad"),
    "redundant_clarification": ("planner",      "squad"),  # 2026-09-11: asked for info the request already gave (spec_ad2f27bd) — was invisible as an ordinary clarification
    "clarification_budget_exhausted": ("planner", "squad"),  # 2026-10-14 (spec_e4a920d5): per-todo planner hit the conversation budget → stopped re-asking (killed the 66-round loop)
    "analyzer_empty":          ("analyzer",     "squad"),
    "analyzer_gate_blocked":   ("analyzer",     "squad"),
    "verbatim_spec_violation": ("executor",     "squad"),
    "executor_no_writes":      ("executor",     "squad"),  # 2026-10-14 (spec_984af46a0): executor researched 18-36 rounds but wrote 0 files every attempt — our side, not the request
    "executor_docs_only":      ("executor",     "squad"),  # 2026-10-21 (superagent 6a34b579): GATE 3 "only created documentation files" — was unknown → "didn't land"
    "workspace_state":         ("workspace",    "squad"),
    "empty_completion":        ("finalize",       "squad"),  # done but shipped nothing
    "empty_completion_verified": ("finalize",     "canary"),  # disk-verified legit no-op — a visible Goodhart canary (mapped so it stays out of the 'unknown' bucket), never picked (class != squad)
    "schema_no_migration":     ("finalize",       "squad"),  # DDL without a migration
    "intent_coverage_miss":    ("spec_generation", "squad"),  # spec misses part of the ask
    "low_quality_spec":        ("auto_review",    "squad"),  # #385 auto-review rated a terminal spec <=2
    "auth_degraded":           ("customer",     "customer_env"),
    "auth":                    ("customer",     "customer_env"),
    "repo_missing":            ("customer",     "customer_env"),
    "clarification_unanswered": ("clarification", "customer_env"),  # 2026-09-24: a legitimate planner question the customer never answered (resent/expired) — NOT a squad bug and NOT a repo issue; it's the customer's turn. customer_env keeps it out of the 'unknown' blind spot and the squad backlog.
    "clone":                   ("customer",     "customer_env"),
    "build":                   ("customer",     "customer_env"),
    "manual_step":             ("customer",     "customer_env"),  # 2026-10-21 (94ea0801): a settings change outside the repo (deploy env / network) - the customer's to apply; we give exact instructions
    "manual_settings":         ("customer",     "customer_env"),  # 2026-10-21 same class, runtime-detected (manual_steps.runtime_detect)
    "app_token":               ("token_bridge", "infra"),
    "heartbeat_stall":         ("worker",       "infra"),
    "stalled":                 ("worker",       "infra"),
    "zombie_sweep":            ("janitor",      "infra"),
}


def classify_owner(cause: str) -> tuple[str, str]:
    """cause → (owner_stage, owner_class). Unknown/unmapped → ('unknown','unknown').
    Pure."""
    return CAUSE_OWNER.get((cause or "").strip().lower(), ("unknown", "unknown"))


def _sufficiency_floor() -> int:
    # Lowered 30→8 (2026-09-08): real traffic is ~10 squad-class failures / 30d,
    # so a floor of 30 meant `sufficient` was NEVER true and SISA STOPped every
    # run on "insufficient signal" — blind to genuine, well-attributed defects.
    # Still env-overridable (SQ_SELF_BACKLOG_FLOOR) for a canary/backstop.
    try:
        return max(1, int(os.getenv("SQ_SELF_BACKLOG_FLOOR", "8")))
    except Exception as e:  # noqa: BLE001
        _log.debug("bad SQ_SELF_BACKLOG_FLOOR, using 8: %s", e)
        return 8


def score_row(n_specs: int, n_recent: int, cost_cents: int) -> float:
    """Backlog priority: frequency (distinct specs) with a recency boost and a
    gentle cost weight. Pure; mirrors the shape of v2.lessons ranking."""
    import math
    recency = 1.0 + (n_recent / n_specs if n_specs else 0.0)      # up to 2×
    cost_w = 1.0 + math.log10(1 + max(0, cost_cents) / 100.0) / 4  # gentle
    return round(n_specs * recency * cost_w, 3)


def build_ledger(window_days: int = 30) -> dict:
    """Read-time Squad failure backlog. Never raises — returns a partial/empty
    result on any error. See module docstring for the model."""
    out: dict[str, Any] = {
        "window_days": window_days, "backlog": [], "customer_env": [],
        "canary": [],
        "infra": [], "unknown_rate": 0.0, "unknown_specs": 0,
        "squad_specs": 0, "total_specs": 0, "sufficient": False,
        "sufficiency_floor": _sufficiency_floor(),
        # Quality signal (read-only, NOT auto-fix backlog): specs that finished
        # HALF-DONE (partial_success) or UNVERIFIED (completed_unverified). These
        # never write a failure_cause row, so they're invisible to the backlog —
        # but they're the biggest felt quality problem, so we surface the count
        # for the founder digest. Deliberately kept out of `backlog`/`squad_specs`
        # so SISA reports them without blindly "fixing" a vague partial (Goodhart).
        "quality": [], "quality_specs": 0,
    }
    quality_rows: list[dict[str, Any]] = []
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(detail->>'cause','unknown') AS cause,
                       count(DISTINCT COALESCE(spec_id, detail->>'milestone_id')) AS n_specs,
                       count(DISTINCT COALESCE(spec_id, detail->>'milestone_id')) FILTER (
                           WHERE ts >= now() - interval '7 days') AS n_recent,
                       max(ts) AS last_ts,
                       (array_agg(DISTINCT spec_id) FILTER (WHERE spec_id IS NOT NULL))[1:5] AS sample_specs
                FROM pipeline_events
                WHERE kind = 'failure_cause'
                  AND ts >= now() - make_interval(days => %s)
                GROUP BY 1
                """,
                (window_days,))
            rows = [dict(r) for r in cur.fetchall()]
            # Best-effort cost enrichment per cause (approximate; a spec with
            # several failure_cause rows may double-count — acceptable for a
            # priority weight, never a billing figure).
            cost_by_cause: dict[str, int] = {}
            try:
                cur.execute(
                    """
                    SELECT COALESCE(pe.detail->>'cause','unknown') AS cause,
                           COALESCE(SUM(c.amount_cents),0) AS cents
                    FROM pipeline_events pe
                    JOIN costs c ON c.spec_id = pe.spec_id
                    WHERE pe.kind = 'failure_cause'
                      AND pe.ts >= now() - make_interval(days => %s)
                    GROUP BY 1
                    """,
                    (window_days,))
                cost_by_cause = {r["cause"]: int(r["cents"] or 0) for r in cur.fetchall()}
            except Exception as _ce:  # noqa: BLE001
                _log.debug("failure_ledger cost enrich skipped: %s", _ce)
            # Half-done / unverified specs — a separate read-only quality signal
            # (these carry no failure_cause row, so the backlog query above misses
            # them entirely). Own try/except so a schema hiccup can't blank the
            # whole ledger.
            try:
                cur.execute(
                    """
                    SELECT state,
                           count(*) AS n_specs,
                           (array_agg(id ORDER BY updated_at DESC))[1:5] AS sample_specs
                    FROM specs
                    WHERE state IN ('partial_success', 'completed_unverified')
                      AND created_at >= now() - make_interval(days => %s)
                    GROUP BY state
                    """,
                    (window_days,))
                quality_rows = [dict(r) for r in cur.fetchall()]
            except Exception as _qe:  # noqa: BLE001
                _log.debug("failure_ledger quality query skipped: %s", _qe)
    except Exception as e:  # noqa: BLE001
        _log.warning("failure_ledger.query_failed", error=type(e).__name__)
        return out

    for qr in quality_rows:
        n_specs = int(qr.get("n_specs") or 0)
        out["quality"].append({
            "state": qr.get("state"),
            "n_specs": n_specs,
            "sample_specs": [s for s in (qr.get("sample_specs") or []) if s][:5],
        })
        out["quality_specs"] += n_specs

    squad_specs = unknown_specs = total_specs = 0
    for r in rows:
        cause = r["cause"]
        n_specs = int(r["n_specs"] or 0)
        n_recent = int(r["n_recent"] or 0)
        owner, cls = classify_owner(cause)
        total_specs += n_specs
        item = {
            "cause": cause, "owner": owner, "owner_class": cls,
            "n_specs": n_specs, "n_recent": n_recent,
            "cost_cents": cost_by_cause.get(cause, 0),
            "last_seen": str(r.get("last_ts") or ""),
            "sample_specs": [s for s in (r.get("sample_specs") or []) if s][:5],
            "score": score_row(n_specs, n_recent, cost_by_cause.get(cause, 0)),
        }
        if cls == "squad":
            squad_specs += n_specs
            out["backlog"].append(item)
        elif cls == "customer_env":
            out["customer_env"].append(item)
        elif cls == "infra":
            out["infra"].append(item)
        elif cls == "canary":
            # visible, non-actionable signal (disk-verified legit no-op) — kept
            # for per-cycle review, never backlog, and NOT counted as unknown so
            # it can't inflate unknown_rate / trip the blind-spot alarm (fable T2).
            out["canary"].append(item)
        else:  # unknown
            unknown_specs += n_specs
            out["backlog"].append(item)  # surfaced, but flagged unknown

    out["backlog"].sort(key=lambda x: x["score"], reverse=True)
    out["customer_env"].sort(key=lambda x: x["n_specs"], reverse=True)
    out["infra"].sort(key=lambda x: x["n_specs"], reverse=True)
    out["squad_specs"] = squad_specs
    out["unknown_specs"] = unknown_specs
    out["total_specs"] = total_specs
    denom = squad_specs + unknown_specs
    out["unknown_rate"] = round(unknown_specs / denom, 3) if denom else 0.0
    out["sufficient"] = squad_specs >= out["sufficiency_floor"]

    # Honesty: if the classifier is blind to >25% of failures, the #1 backlog
    # item is fixing the classifier, not any single stage.
    if out["unknown_rate"] > 0.25:
        out["backlog"].insert(0, {
            "cause": "__classifier_blind_spot__", "owner": "failure_ledger",
            "owner_class": "squad", "n_specs": unknown_specs, "n_recent": 0,
            "cost_cents": 0, "last_seen": "",
            "note": f"{out['unknown_rate']:.0%} of failures are unclassified — "
                    f"extend _CASCADE_CAUSE_PATTERNS; the ledger is blind here.",
            "score": 9_999.0,
        })
    return out


__all__ = ["CAUSE_OWNER", "classify_owner", "score_row", "build_ledger"]
