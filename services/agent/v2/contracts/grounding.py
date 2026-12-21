"""Grounding helpers for spec-gen's `_ground_contracts` (2026-09-06 audit,
PR #461). The orchestration (resolver ladder → invented detection → registry
second opinion → repair → tag) stays in `v2.agents.spec_generator` where the
wiring tests pin it; this module carries the evidence plumbing so the frozen
god-module does not grow.

  gather_atlas_evidence  atlas producer routes + consumer calls for ONE
                         contract, cached per project, with a per-side
                         "did the atlas answer at all" flag — an atlas
                         OUTAGE on one side is not "no route exists" and must
                         classify as unverifiable, never invented.
  stamp_rewrite          apply a grounded/repaired endpoint AND record the
                         model's declared endpoint + `grounding="repaired"`
                         so finalize can audit every rewrite.
  atlas_fresh_hours      SQ_ATLAS_FRESH_HOURS with a logged fallback.

Every helper is total — it never raises into spec-gen.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.spec_gen")


def atlas_fresh_hours(default: float = 72.0) -> float:
    try:
        return float(os.getenv("SQ_ATLAS_FRESH_HOURS", str(default)) or default)
    except (TypeError, ValueError) as e:
        _log.warning("atlas_fresh_hours_invalid", value=os.getenv("SQ_ATLAS_FRESH_HOURS"),
                     error=str(e)[:120])
        return default


def gather_atlas_evidence(
    c: dict,
    *,
    tenant_id: str,
    workspace_id: str,
    routes_cache: dict,
    calls_cache: dict,
    atlas_failed: set,
    routes_for: Callable[..., list],
    calls_for: Callable[..., list],
    fresh_fn: Callable[[Any, float], bool],
    fresh_hours: float,
) -> tuple[list, list, bool, bool]:
    """→ (producer_routes, consumer_calls, producer_atlas_ok, consumer_atlas_ok).

    `producer_routes`: [{method, path, fresh}] for the producer project;
    `consumer_calls`:  [{method, url, fresh}] for every consumer project.
    A side whose atlas read RAISED is recorded in `atlas_failed` (by project
    id) and reported `*_atlas_ok=False`; its evidence list is empty. A side
    that was not queried (no project id) is `ok=True` with no evidence —
    "nothing to ask" is not an outage."""
    prod = c.get("producer") if isinstance(c.get("producer"), dict) else {}
    ppid = prod.get("project_id")
    producer_routes: list = []
    producer_ok = True
    if ppid:
        if ppid not in routes_cache and ppid not in atlas_failed:
            try:
                routes_cache[ppid] = list(routes_for(
                    tenant_id, workspace_id=workspace_id, project_id=ppid) or [])
            except Exception as e:  # noqa: BLE001 — atlas outage: log, mark side unknown
                atlas_failed.add(ppid)
                _log.warning("contract_ground_atlas_routes_failed", project_id=ppid,
                             contract=c.get("id"), error=f"{type(e).__name__}: {str(e)[:200]}")
        if ppid in atlas_failed:
            producer_ok = False
        producer_routes = [
            {"method": r.get("method"), "path": r.get("path"),
             "fresh": fresh_fn(r.get("indexed_at"), fresh_hours)}
            for r in routes_cache.get(ppid, []) if isinstance(r, dict)
        ]
    consumer_calls: list = []
    consumer_ok = True
    for cons in (c.get("consumers") or []):
        cpid = cons.get("project_id") if isinstance(cons, dict) else None
        if not cpid:
            continue
        if cpid not in calls_cache and cpid not in atlas_failed:
            try:
                calls_cache[cpid] = list(calls_for(
                    tenant_id, workspace_id=workspace_id, project_id=cpid) or [])
            except Exception as e:  # noqa: BLE001 — atlas outage: log, mark side unknown
                atlas_failed.add(cpid)
                _log.warning("contract_ground_atlas_calls_failed", project_id=cpid,
                             contract=c.get("id"), error=f"{type(e).__name__}: {str(e)[:200]}")
        if cpid in atlas_failed:
            consumer_ok = False
        # http_calls_for does not surface indexed_at yet → mark fresh
        # (consumer grounding stays advisory; producer carries freshness).
        consumer_calls.extend(
            {"method": x.get("method"), "url": x.get("url"), "fresh": True}
            for x in calls_cache.get(cpid, []) if isinstance(x, dict)
        )
    return producer_routes, consumer_calls, producer_ok, consumer_ok


def stamp_rewrite(c: dict, ep: dict, *, method: str, path: str, source: str,
                  note: Optional[str] = None) -> None:
    """Write the grounded endpoint into `ep` and leave an audit trail on the
    contract: `declared_endpoint` = what the model wrote (recorded ONCE — the
    first rewrite keeps the original), `grounding="repaired"`. A no-op when
    nothing actually changes, so an already-correct contract carries no
    stamp."""
    old_m, old_p = str(ep.get("method") or ""), str(ep.get("path") or "")
    new_m, new_p = str(method or old_m), str(path or old_p)
    if (old_m.upper(), old_p) == (new_m.upper(), new_p):
        return
    if not isinstance(c.get("declared_endpoint"), dict):
        c["declared_endpoint"] = {"method": old_m, "path": old_p}
    c["grounding"] = "repaired"
    ep["method"], ep["path"] = new_m, new_p
    _log.info("contract_ground_rewrite", contract=c.get("id"), source=source,
              declared=f"{old_m} {old_p}", resolved=f"{new_m} {new_p}",
              note=note or "")


__all__ = ["atlas_fresh_hours", "gather_atlas_evidence", "stamp_rewrite"]
