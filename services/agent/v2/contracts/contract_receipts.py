"""Contract-engine receipts — make the engine
measurable: what it said, what it cost, and what happened to the PR after.

Per finalize verdict (added to the existing pipeline_events kind='contract'
stage='finalize' receipt): verdict (holds/violated/unverified), proven drift
kinds + unknown reasons, repair attempts, gate latency, model cost spent
inside the gate window (the repair re-executions), the contract endpoints and
the RED endpoints, Jev's shadow answer, the merge-order pairs.
Per merge (stage='merge'): which PR merged under which verdict
(merged_with_red, merged_before_producer). Per revert (stage='revert'): a
GitHub "Revert" PR of a Squad PR was merged.

scripts/contract_receipts_metrics.py reads these back (read-only).
All writes ride pipeline_events.record (flag-gated, never raises).
"""
from __future__ import annotations

import datetime as _dt
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.receipts")

def enabled() -> bool:
    return True


def start(box: dict) -> None:
    """Mark the start of the finalize contract gate on the verdict box."""
    if isinstance(box, dict):
        box["_t0"] = time.monotonic()
        box["_t0_wall"] = _dt.datetime.now(_dt.timezone.utc).isoformat()


def gate_cost_usd(spec_id: str, since_iso: str) -> Optional[float]:
    """Model cost charged to the spec since the gate started (repair
    re-executions run inside the gate). None when unknown. Never raises."""
    if not (spec_id and since_iso):
        return None
    try:
        import db
        row = db.fetch_one(
            "SELECT COALESCE(SUM(COALESCE(amount_micros, amount_cents * 10000)), 0) AS m "
            "FROM costs WHERE spec_id = %s AND ts >= %s::timestamptz", (spec_id, since_iso))
        return round(float((row or {}).get("m") or 0) / 1_000_000, 4)
    except Exception as e:  # noqa: BLE001
        _log.debug("receipts.cost_failed", error=str(e)[:160])
        return None


def _endpoints(contracts: list) -> list[str]:
    out = []
    for c in contracts or []:
        ep = c.get("endpoint") if isinstance(c, dict) else None
        if isinstance(ep, dict) and ep.get("method") and ep.get("path"):
            out.append(f"{str(ep['method']).upper()} {ep['path']}")
    return sorted(set(out))


def finalize_fields(box: dict, contracts: list, spec_id: str = "") -> dict:
    """Extra keys for the finalize receipt detail. {} when off. Never raises."""
    if not isinstance(box, dict):
        return {}
    try:
        from v2.contracts import contract_status as cs  # noqa: PLC0415
        from v2.contracts import verdict as v3  # noqa: PLC0415
        er = box.get("enforce_result") or {}
        catches = box.get("audit_catches") or []
        verdict = cs.contract_verdict(er, catches, bool(box.get("finalize_diverged")))
        rows = [r for r in list(er.get("residual") or []) + list(catches) if isinstance(r, dict)]
        reasons = {str(r.get("reason") or "") for r in rows if r.get("reason")}
        items = [i for i in box.get("drift_explained") or [] if i.get("kind") == "mismatch"]
        t0 = box.get("_t0")
        return {
            "verdict": verdict,
            "drift_kinds": sorted(r for r in reasons if r in v3.DRIFT_REASONS),
            "unknown_reasons": sorted(r for r in reasons if r not in v3.DRIFT_REASONS),
            "attempts": int(er.get("attempted") or 0),
            "repaired": len(er.get("repaired") or []),
            "latency_ms": int((time.monotonic() - t0) * 1000) if isinstance(t0, (int, float)) else None,
            "model_cost_usd": gate_cost_usd(spec_id, str(box.get("_t0_wall") or "")),
            "endpoints": _endpoints(contracts),
            "red_endpoints": sorted({str(i.get("endpoint") or "") for i in items} - {""})
            if verdict == "violated" else [],
            "jev_shadow": box.get("jev_shadow"),
            "merge_order": box.get("merge_order") or [],
        }
    except Exception as e:  # noqa: BLE001
        _log.warning("receipts.finalize_fields_failed", error=str(e)[:200])
        return {}


def record_merge(*, tenant_id: str, spec_id: str, session_id: str, pr: dict, verdict: str,
                 merged_before_producer: list, red_endpoints: list) -> None:
    """One stage='merge' receipt per merged Squad PR."""
    from observability import pipeline_events as pe  # noqa: PLC0415
    pe.record_contract(stage="merge", spec_id=spec_id or None, tenant_id=tenant_id or None,
                       session_id=session_id or None, ok=(verdict != "violated"),
                       detail={"pr": pr.get("url"), "repo": pr.get("repo"), "number": pr.get("number"),
                               "merged_by": pr.get("merged_by"), "verdict": verdict or "none",
                               "merged_with_red": verdict == "violated",
                               "merged_before_producer": merged_before_producer or [],
                               "red_endpoints": red_endpoints or []})


def record_revert(*, repo: str, reverted_number: int, pr: dict) -> None:
    """A merged GitHub revert PR (head branch revert-<N>-...) of PR #N."""
    from observability import pipeline_events as pe  # noqa: PLC0415
    pe.record_contract(stage="revert", ok=True,
                       detail={"repo": repo, "reverted_number": int(reverted_number),
                               "reverted_pr": f"https://github.com/{repo}/pull/{int(reverted_number)}",
                               "revert_pr": pr.get("html_url"),
                               "merged_by": ((pr.get("merged_by") or {}).get("login") or "")})


__all__ = ["enabled", "finalize_fields", "gate_cost_usd", "record_merge", "record_revert", "start"]
