"""Durable store for external-research outcomes (shadow + apply).

`persist_research` writes one `research_findings` row per spec research run. The
JSON payload is built by the pure `build_payload` (testable without a DB); the
insert NEVER raises (research persistence must not break a spec). `recent` reads
back rows for shadow validation.
"""
from __future__ import annotations

import json
from dataclasses import asdict
from typing import Optional

from v2.research.agent import ResearchOutcome
from v2.research.trigger import TriggerDecision


def build_payload(
    tenant_id: Optional[str], spec_ref: Optional[str], decision: TriggerDecision,
    outcome: ResearchOutcome, mode: str,
) -> dict:
    """Pure: flatten a (decision, outcome) into the row's column values."""
    v = outcome.validated
    findings = [asdict(f) for f in (v.findings or [])]
    return {
        "tenant_id": tenant_id,
        "spec_ref": spec_ref,
        "mode": mode,
        "knowledge_bound": bool(decision.knowledge_bound),
        "trigger_source": decision.source,
        "current_vendor": decision.current_vendor,
        "in_stack": bool(outcome.in_stack),
        "recommendation_valid": bool(v.recommendation_valid),
        "recommended_approach": v.recommended_approach,
        "must_ask": bool(v.must_ask),
        "crosses_threshold": json.dumps(list(v.crosses_threshold or [])),
        "attempts": int(outcome.attempts),
        "queries": json.dumps(list(outcome.queries or [])),
        "sources": json.dumps(list(outcome.sources_fetched or [])),
        "findings": json.dumps(findings),
        "dropped": json.dumps([list(x) for x in (v.dropped or [])]),
        "notes": outcome.notes,
    }


_COLS = ("tenant_id", "spec_ref", "mode", "knowledge_bound", "trigger_source",
         "current_vendor", "in_stack", "recommendation_valid", "recommended_approach",
         "must_ask", "crosses_threshold", "attempts", "queries", "sources",
         "findings", "dropped", "notes")


def persist_research(
    tenant_id: Optional[str], spec_ref: Optional[str], decision: TriggerDecision,
    outcome: ResearchOutcome, *, mode: str = "shadow",
) -> bool:
    """Insert one row. Returns True/False — NEVER raises into the caller."""
    try:
        import db as _db
        payload = build_payload(tenant_id, spec_ref, decision, outcome, mode)
        cols = ", ".join(_COLS)
        ph = ", ".join(["%s"] * len(_COLS))
        with _db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO research_findings ({cols}) VALUES ({ph})",
                tuple(payload[c] for c in _COLS),
            )
        return True
    except Exception:
        return False


def recent(limit: int = 20) -> list:
    """Read recent rows for shadow validation. [] on any failure."""
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT spec_ref, mode, knowledge_bound, trigger_source, "
                "recommendation_valid, must_ask, crosses_threshold, attempts, "
                "recommended_approach, created_at FROM research_findings "
                "ORDER BY created_at DESC LIMIT %s",
                (int(limit),),
            )
            return list(cur.fetchall() or [])
    except Exception:
        return []


__all__ = ["build_payload", "persist_research", "recent"]
