"""v2/contracts/lock_semantics.py — Gate 3.5: Hybrid contract-lock semantics.

Contract-as-invariant program (founder-decided 2026-08-15, choice B — Hybrid).
Today `feedforward.reconcile_after_producer` SILENTLY re-pins a contract to
whatever route the producer built — the contract bends to the code, and any
consumer is dragged along. Founder's rule:

  * BEFORE any consumer has committed against a contract → a re-pin is fine, but
    only as an EXPLICIT, versioned relock (bump version), never a silent heal.
  * ONCE any consumer has committed/built against it → the contract is IMMUTABLE:
    the producer may NOT re-pin it. A producer that diverges is a
    CONTRACT_VIOLATION (the producer re-builds; the contract does not move).

This module records the lock (a consumer commit stamps `consumer_locked` on the
contracts it consumed) and answers whether a re-pin is allowed. The enforcement
(skip the re-pin / bump version) lives at feedforward's call site. Never raises.

Enforced DIRECTLY (no flag, no shadow): a consumer commit records the lock, a
locked contract may not be re-pinned, and a pre-lock relock is version-bumped.
"""
from __future__ import annotations

import os
from typing import Optional

from observability.logging import get_logger
from v2.contracts import outcome as _outcome

_log = get_logger("squadcode.contracts.lock_semantics")

# NOTE: the lock lives as a plain key on the raw contract dict. Every current
# writer persists raw dicts (feedforward._persist, finalize update_spec), so the
# lock survives. Contract.to_dict() does NOT carry it — a future writer that
# round-trips a contract THROUGH the Contract dataclass would silently erase all
# locks. If such a writer is added, add `consumer_locked` to Contract.to_dict.
_LOCK_KEY = "consumer_locked"


def is_locked(contract: dict) -> bool:
    """True once a consumer has committed against this contract (immutable)."""
    return bool(isinstance(contract, dict) and contract.get(_LOCK_KEY))


def _is_consumer(contract: dict, pid: str, tidx: Optional[int], tid: str) -> bool:
    for x in (contract.get("consumers") or []):
        if not isinstance(x, dict):
            continue
        if tid and x.get("todo_id") and str(x.get("todo_id")) == str(tid):
            return True
        if x.get("project_id") == pid and tidx is not None \
                and x.get("todo_idx") == tidx:
            return True
    return False


def _consumer_routes(diff: dict, projects: dict, pid: str) -> set:
    """{(METHOD, url)} the consumer's diff actually calls. Empty when no adapter
    or no calls found (→ conservative: nothing route-attributed)."""
    try:
        from v2.contracts.registry import adapters_for_files
        routes: set = set()
        for adapter, files in adapters_for_files(diff.keys()):
            sub = {k: diff[k] for k in files if k in diff}
            try:
                for f in (adapter.extract_consumer_facts(sub) or []):
                    if getattr(f, "method", ""):
                        routes.add(((f.method or "").upper(), getattr(f, "url", "")))
            except Exception as _fe:  # noqa: BLE001
                _log.debug("consumer_facts_extract_failed", err=type(_fe).__name__)
        return routes
    except Exception as e:  # noqa: BLE001
        _log.debug("consumer_routes_failed", err=type(e).__name__)
        return set()


def _calls_contract(contract: dict, cons_routes: set) -> bool:
    """True if any route the consumer called agrees with the contract endpoint."""
    ep = contract.get("endpoint") if isinstance(contract, dict) else None
    if not isinstance(ep, dict):
        return False
    cm, cp = (ep.get("method") or "").upper(), ep.get("path") or ""
    if not cm or not cp:
        return False
    from v2.contracts.route_lock import _routes_agree
    return any(_routes_agree(cm, cp, m, u) for (m, u) in cons_routes)


def mark_consumer_locks(*, session: dict, spec: dict, todo: dict,
                        todo_result: dict, projects: dict,
                        todo_idx: Optional[int] = None) -> list[str]:
    """When THIS todo is a contract CONSUMER and its committed code actually
    CALLS the contract's route, stamp that contract as locked (immutable from
    here on). Attribution is route-precise: a consumer todo that committed
    unrelated code does NOT lock contracts it didn't touch. Evaluated PER
    PROJECT SCOPE (2026-09-06: a multi-project todo used to scan project A's
    diff for project B's calls). Persists to the durable contracts column.
    Returns the locked contract ids. Never raises."""
    try:
        _sid = str((spec or {}).get("id", ""))[:16]
        if not todo_result.get("ok"):
            _outcome.record("lock_semantics", "todo_not_ok", spec_id=_sid, todo_idx=todo_idx)
            return []
        from v2.contracts import feedforward as _ff  # noqa: PLC0415
        contracts, location = _ff.load_contracts_durable(session, spec)
        if not contracts:
            _outcome.record("lock_semantics", "no_contracts", spec_id=_sid, todo_idx=todo_idx)
            return []
        pid, tidx, tid = _ff._todo_identity(todo, todo_result, todo_idx=todo_idx)
        from v2.contracts.scopes import party_in_scope, project_scopes  # noqa: PLC0415
        scopes = project_scopes(todo_result, fallback_pid=pid)
        if not scopes:
            _outcome.record("lock_semantics", "no_diff", spec_id=_sid, pid=pid, tidx=tidx)
            return []  # no commit → nothing locked
        multi = len(scopes) > 1
        locked: list[str] = []
        from v2.contracts.schema import is_ungrounded  # noqa: PLC0415
        for pid_s, diff in scopes:
            # Which routes did this consumer's diff (THIS project) actually call?
            cons_routes = _consumer_routes(diff, projects, pid_s)
            for c in contracts:
                if not isinstance(c, dict) or is_locked(c) or is_ungrounded(c):
                    continue
                if not any(party_in_scope(x, pid_s, tidx, tid, multi)
                           for x in (c.get("consumers") or []) if isinstance(x, dict)):
                    continue
                if not _calls_contract(c, cons_routes):
                    continue  # consumer todo, but didn't call THIS contract's route
                c[_LOCK_KEY] = True
                locked.append(str(c.get("id") or ""))
        if not locked:
            _outcome.record("lock_semantics", "ok", spec_id=_sid, pid=pid, tidx=tidx)
            return []
        _ff._persist(session, spec, location or (None, "contracts"), contracts)
        _log.info("contract_consumer_locked", spec_id=_sid,
                  consumer_pid=pid, contracts=locked)
        _outcome.record("lock_semantics", "locked", spec_id=_sid, pid=pid, contracts=locked)
        return locked
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_lock_mark_failed", err=type(e).__name__)
        _outcome.record("lock_semantics", "error", err=type(e).__name__)
        return []


def reconcile_allowed(contract: dict, tenant_id: str = "") -> bool:
    """Whether feedforward may re-pin this contract to the producer's built
    route. False once a consumer has locked it — the producer must instead
    re-build to the contract (a divergence the conformance check then holds).
    Enforced DIRECTLY (no flag, no shadow)."""
    if not is_locked(contract):
        return True
    _log.info("contract_reconcile_blocked_locked", contract_id=contract.get("id"))
    return False


__all__ = ["is_locked", "mark_consumer_locks", "reconcile_allowed"]
