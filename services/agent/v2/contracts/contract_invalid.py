"""v2/contracts/contract_invalid.py — the CONTRACT_INVALID escape hatch (SAFE).

Contract-as-invariant program. An agent that finds a contract genuinely
impossible must NOT silently substitute a different route/shape (the drift the
whole program kills). The executor is told (compiler.contract_law_block) to emit
`CONTRACT_INVALID: <id> — <reason>` instead. When that reaches us we escalate:
relock the contract EXPLICITLY (version bump + reason recorded, via
schema.relock_contract — its first real caller) and re-do the current todo with
an honest directive.

Full flow (expert plan): detect the marker (plumbed via todo_result.response_text)
→ relock the contract (version bump + reason) → clear its now-stale consumer lock
→ re-plan the affected parties that already committed (their milestones →
status=planning + plan_error) so they rebuild against the new version → re-do the
current todo. Clearing the lock is safe here BECAUSE we re-plan the consumer in
the same breath.

SAFETY (fable review 2026-08-15 hardened the false-positive surface):
  - detection is STRICT: line-anchored, case-sensitive, em-dash separator, and
    rejects the `<reason>` placeholder — so the instruction text itself (which
    quotes the marker) can NEVER self-trigger a false relock.
  - PARTY-SCOPED: only a contract THIS todo is party to can be relocked, never a
    spec-wide id the model happened to quote.
  - idempotent per contract+version; re-plan only touches already-`complete`
    milestones and never the current todo; appends to (never replaces) the real
    error. Never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.contract_invalid")

# Line-anchored, case-SENSITIVE, em-dash separator, reason must not be the
# literal `<reason>` placeholder. This is tight on purpose: the law block quotes
# the marker verbatim, so a loose regex would relock a healthy contract whenever
# that instruction (or a model echo of it) lands in an error surface.
_MARKER = re.compile(r"^\s*CONTRACT_INVALID:\s+([A-Za-z0-9_.\-]+)\s+—\s+(.+?)\s*$",
                     re.MULTILINE)


def detect(todo_result: dict) -> list[dict]:
    """[{contract_id, reason}] the agent flagged. Empty when none. Never raises."""
    try:
        blobs: list[str] = []
        for k in ("response_text", "error", "response", "analysis", "summary"):
            v = todo_result.get(k)
            if isinstance(v, str):
                blobs.append(v)
        for m in (todo_result.get("milestones") or []):
            if isinstance(m, dict):
                for k in ("error", "response", "summary"):
                    if isinstance(m.get(k), str):
                        blobs.append(m[k])
        out: dict[str, str] = {}
        for blob in blobs:
            for cid, reason in _MARKER.findall(blob):
                r = reason.strip()
                if r.startswith("<") or "<reason>" in r:
                    continue  # the instruction placeholder, not a real emission
                out.setdefault(cid, r[:300])
        return [{"contract_id": k, "reason": v} for k, v in out.items()]
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_invalid_detect_failed", err=type(e).__name__)
        return []


def _is_party(contract: dict, pid: str, tidx: Optional[int], tid: str) -> bool:
    from v2.contracts.feedforward import _is_producer, _party_matches
    if _is_producer(contract, pid, tidx, tid):
        return True
    return any(_party_matches(x, pid, tidx, tid)
              for x in (contract.get("consumers") or []))


def _todo_ids_by_idx(session: dict, spec: Optional[dict]) -> dict[int, str]:
    """{todo_idx: todo_id} for the spec — the persisted todos (order_idx →
    id) first, the session's v2 `todo_ids` list as fallback. Contract parties
    are usually idx-bound (`{project_id, todo_idx}`) with NO todo_id, so the
    re-plan used to receive an empty list and no affected party was ever
    re-planned (2026-09-06 per-todo-gates audit). Never raises."""
    out: dict[int, str] = {}
    try:
        spec_id = str((spec or {}).get("id") or (session or {}).get("spec_id") or "").strip()
        if spec_id:
            from v2.spec import list_todos_for_spec  # noqa: PLC0415
            for t in (list_todos_for_spec(spec_id) or []):
                if isinstance(t, dict) and t.get("id") and isinstance(t.get("order_idx"), int):
                    out.setdefault(int(t["order_idx"]), str(t["id"]))
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_invalid_todo_lookup_failed", err=type(e).__name__)
    try:
        data = (session or {}).get("data") or {}
        if isinstance(data, str):
            import json  # noqa: PLC0415
            data = json.loads(data)
        ids = ((data or {}).get("todo_pipeline_v2") or {}).get("todo_ids") or []
        for i, t_id in enumerate(ids):
            if t_id:
                out.setdefault(i, str(t_id))
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_invalid_session_todo_ids_unreadable", err=type(e).__name__)
    return out


def _affected_todo_ids(contract: dict, session: dict, spec: Optional[dict],
                       idx_map: Optional[dict]) -> tuple[set[str], int]:
    """(todo_ids of every party, number of parties) — a party's stable
    todo_id first, else its todo_idx mapped through the spec's todos."""
    ids: set[str] = set()
    n = 0
    for party in ([contract.get("producer")] + list(contract.get("consumers") or [])):
        if not isinstance(party, dict):
            continue
        n += 1
        if party.get("todo_id"):
            ids.add(str(party["todo_id"]))
            continue
        p_idx = party.get("todo_idx")
        if isinstance(p_idx, int) and idx_map is not None and idx_map.get(p_idx):
            ids.add(idx_map[p_idx])
    return ids, n


# The escape hatch relocks a contract and re-plans everyone who already
# committed against it. That is expensive and destructive, so it is BOUNDED like
# every other gate: past the budget the real error stands and the spec finishes
# honestly instead of relocking forever (2026-09-07 hunt — this was the one
# enforcement path with no attempt budget at all).
_MAX_REDOS = 2


def handle(*, session: dict, spec: Optional[dict], invalids: list[dict],
           pid: str = "", tidx: Optional[int] = None, tid: str = "",
           attempt_no: int = 1) -> dict:
    """Escalate to the contract engine, per the expert plan: relock each flagged
    contract THIS todo is party to (EXPLICIT version bump + reason, via
    schema.relock_contract), clear its now-stale consumer lock, and RE-PLAN the
    affected parties that already committed (their milestones → status=planning
    + plan_error) so they rebuild against the new version. Party-scoped and
    idempotent per contract+version. Persists. Returns {relocked, affected}.
    Never raises."""
    try:
        if int(attempt_no or 1) > _MAX_REDOS:
            _log.warning("contract_invalid_budget_exhausted",
                         attempt_no=attempt_no,
                         contracts=[d.get("contract_id") for d in (invalids or [])][:5])
            return {"relocked": [], "affected": [], "skipped": "budget"}
        from v2.contracts import feedforward as _ff  # noqa: PLC0415
        from v2.contracts.schema import relock_contract  # noqa: PLC0415
        contracts, location = _ff.load_contracts_durable(session, spec)
        if not contracts:
            return {"relocked": [], "affected": []}
        by_reason = {d["contract_id"]: d.get("reason", "") for d in invalids}
        relocked: list[str] = []
        affected: set[str] = set()
        n_parties = 0
        idx_map: Optional[dict] = None   # resolved lazily — only when a party is idx-bound
        for i, c in enumerate(contracts):
            if not isinstance(c, dict) or c.get("id") not in by_reason:
                continue
            if not _is_party(c, pid, tidx, tid):
                continue  # never relock a contract this todo isn't party to
            tag = f"CONTRACT_INVALID (v{c.get('version')})"
            if tag in (c.get("notes") or ""):
                continue  # idempotent — already escalated at this version
            new_c = relock_contract(c)          # pure: version+1, status locked
            new_c.pop("consumer_locked", None)  # stale — parties rebuild below
            note = (f"CONTRACT_INVALID (v{c.get('version')}→{new_c.get('version')}): "
                    f"{by_reason[c['id']]} — relocked; affected parties re-plan.")
            new_c["notes"] = ((c.get("notes") or "") + "\n" + note).strip()
            contracts[i] = new_c
            relocked.append(str(c.get("id")))
            if idx_map is None and any(
                    isinstance(x, dict) and not x.get("todo_id")
                    for x in ([c.get("producer")] + list(c.get("consumers") or []))):
                idx_map = _todo_ids_by_idx(session, spec)
            _ids, _n = _affected_todo_ids(c, session, spec, idx_map)
            affected |= _ids
            n_parties += _n
        if not relocked:
            return {"relocked": [], "affected": []}
        _ff._persist(session, spec, location or (None, "contracts"), contracts)
        # Re-plan the affected parties that already COMMITTED — but never the
        # current todo (it re-does via the seam's ok=False + directive).
        _self = {tid} if tid else set()
        if tidx is not None and idx_map and idx_map.get(tidx):
            _self.add(idx_map[tidx])
        _to_replan = sorted(affected - _self)
        if not affected and n_parties:
            _log.warning("contract_invalid_no_affected_despite_parties",
                         spec_id=str((spec or {}).get("id", ""))[:16],
                         relocked=relocked, n_parties=n_parties,
                         reason="parties carry neither todo_id nor a resolvable todo_idx")
        _replanned = _replan_affected(_to_replan)
        _log.info("contract_invalid_relocked",
                  spec_id=str((spec or {}).get("id", ""))[:16],
                  relocked=relocked, replanned=_replanned)
        return {"relocked": relocked, "affected": _replanned}
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_invalid_handle_failed", err=type(e).__name__)
        return {"relocked": [], "affected": []}


def _replan_affected(todo_ids: list[str]) -> list[str]:
    """Set already-COMPLETED affected milestones back to planning with a
    plan_error so the pipeline rebuilds them against the relocked contract. Only
    touches `complete` rows (a not-yet-run party already plans fresh; the current
    failed todo is excluded by the caller). Returns the todo_ids it re-planned.
    Never raises."""
    if not todo_ids:
        return []
    try:
        import json  # noqa: PLC0415

        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE milestones "
                "SET status = 'planning', "
                "    data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
                "WHERE todo_id = ANY(%s) AND status = 'complete' "
                "RETURNING todo_id",
                (json.dumps({"plan_error": "contract relocked (CONTRACT_INVALID) "
                                           "— re-plan against the new version"}),
                 list(todo_ids)),
            )
            return [str(r[0]) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_invalid_replan_failed", err=type(e).__name__)
        return []


def redo_directive(relocked: list[str]) -> str:
    """Honest directive appended to the current todo's error."""
    ids = ", ".join(f"`{r}`" for r in relocked)
    return (
        f"CONTRACT_ESCALATED — the contract(s) you flagged CONTRACT_INVALID "
        f"({ids}) were relocked to a new version and recorded for re-derivation. "
        f"Do NOT substitute your own interface; build against the contract block "
        f"as re-pinned, or stop if it still cannot be satisfied.")


__all__ = ["detect", "handle", "redo_directive"]
