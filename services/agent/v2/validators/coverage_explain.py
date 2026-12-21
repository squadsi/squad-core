"""coverage_explain — per-item explanation of the inventory coverage verdict.

Why this exists (2026-09-15): INVENTORY_GAPS_PARTIALLY_COVERED blocked every new
spec after three full rewrites, and production logs could not say WHICH discovery
gap went unmatched or WHY. This module reports, for every in-scope gap, how the
coverage decision resolved, so each spec-gen round can log it.

The decision itself lives in v2/validators/coverage_graph.resolve_inventory_coverage,
the same function the validator (spec_contract) calls — the log cannot disagree
with the verdict. tests/test_coverage_explain.py additionally pins this module's
`uncovered` list to the validator's `uncovered_components`.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger
from v2.validators.coverage_graph import (
    GapResolution,
    resolve_inventory_coverage,
    todo_covers,
)
from v2.validators.spec_contract import _gaps_in_scope

_log = get_logger("squadcode.coverage_explain")

_WORK_STATUSES = ("partial", "broken", "missing")
_MAX_ITEMS = 25
_MAX_STR = 100


def _clip(value: Any) -> str:
    return str(value or "")[:_MAX_STR]


def _item(r: GapResolution) -> dict[str, Any]:
    out: dict[str, Any] = {"component": _clip(r.component), "status": r.status,
                           "result": r.result}
    if r.inventory_id:
        out["inventory_id"] = r.inventory_id
    if r.via:
        out["via"] = r.via
    if r.ref:
        out["ref"] = _clip(r.ref)
    if r.tokens:
        out["tokens"] = list(r.tokens)
    return out


def explain_inventory_coverage(
    *,
    spec_parsed: dict,
    inventory: list,
    affected_project_ids: list,
) -> dict[str, Any]:
    """Return how every in-scope discovery gap resolved against the spec.

    Keys:
      detection_path  "covers_graph" | "coverage_field" | "token_heuristic" |
                      "zero_todos" | "none"
      inventory_count, gap_count, todo_count, coverage_rows, covers_todos
      out_of_scope    gap names dropped because they belong to a project outside
                      the request (same rule as the validator)
      items           per gap: component, status, inventory_id, result, via/ref
                      or tokens
      uncovered       display strings identical to the validator's
                      `uncovered_components` (before its 20-item cap)
      evidence_credit {"enforced": bool, "credited": [...]} when it fires
      unknown_cover_ids  covers ids that are not in the inventory

    Pure: no I/O and no mutation of the inputs.
    """
    spec = spec_parsed if isinstance(spec_parsed, dict) else {}
    todos = list(spec.get("todos") or [])
    affected = {str(p).strip() for p in (affected_project_ids or []) if p}
    all_gaps = [
        c for c in (inventory or [])
        if isinstance(c, dict) and c.get("status") in _WORK_STATUSES
    ]
    gaps, dropped = _gaps_in_scope(all_gaps, affected)
    coverage_entries = spec.get("coverage") or []
    out: dict[str, Any] = {
        "detection_path": "none",
        "inventory_count": sum(1 for c in (inventory or []) if isinstance(c, dict)),
        "gap_count": len(gaps),
        "todo_count": len(todos),
        "coverage_rows": len(coverage_entries) if isinstance(coverage_entries, list) else 0,
        "covers_todos": sum(1 for t in todos if todo_covers(t)),
        "out_of_scope": [_clip(n) for n in dropped][:_MAX_ITEMS],
        "items": [],
        "uncovered": [],
        "evidence_credit": {},
    }
    if not gaps:
        return out
    if not todos:
        out["detection_path"] = "zero_todos"
        out["items"] = [
            {"component": _clip(g.get("component")), "status": g.get("status"),
             "result": "no_todos"}
            for g in gaps
        ][:_MAX_ITEMS]
        return out
    res = resolve_inventory_coverage(
        gaps=gaps, todos=todos, coverage_entries=coverage_entries, inventory=inventory,
    )
    out["detection_path"] = res.detection_path
    out["items"] = [_item(r) for r in res.items][:_MAX_ITEMS]
    out["uncovered"] = list(res.uncovered)
    if res.credited:
        out["evidence_credit"] = {
            "enforced": res.credit_enforced,
            "credited": sorted(_clip(k) for k in res.credited)[:_MAX_ITEMS],
        }
    if res.unknown_cover_ids:
        out["unknown_cover_ids"] = res.unknown_cover_ids[:_MAX_ITEMS]
    return out


def log_coverage_resolution(
    logger: Any,
    *,
    sid: str,
    stage: str,
    spec_parsed: Optional[dict],
    discovery: Optional[dict],
    blocking: Optional[list] = None,
    action: str = "",
) -> None:
    """Emit one `spec_gen.coverage_resolution` event describing how every
    discovery gap resolved at this stage ("initial" | "repair_round" | "final").

    Telemetry only: it never changes a verdict and never raises."""
    try:
        disc = discovery if isinstance(discovery, dict) else {}
        report = explain_inventory_coverage(
            spec_parsed=spec_parsed if isinstance(spec_parsed, dict) else {},
            inventory=disc.get("discovery_component_inventory") or [],
            affected_project_ids=disc.get("discovery_affected_project_ids") or [],
        )
        extra: dict[str, Any] = {}
        if blocking:
            extra["blocking_codes"] = sorted({
                str(getattr(v, "code", "") or "") for v in blocking
                if getattr(v, "code", "")
            })
        if action:
            extra["action"] = action
        (logger or _log).info(
            "spec_gen.coverage_resolution",
            sid=str(sid or "")[:12], stage=stage, **extra, **report,
        )
    except Exception as exc:  # noqa: BLE001 — telemetry must never break spec generation
        _log.warning(
            "spec_gen.coverage_resolution_failed",
            sid=str(sid or "")[:12], stage=stage,
            error=f"{type(exc).__name__}: {str(exc)[:200]}",
        )
