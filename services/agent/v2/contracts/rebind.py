"""v2/contracts/rebind.py — keep contract parties bound when todos are dropped.

The gap (spec_ba1c98a5e, 2026-09-05): the spec-gen validator dropped the backend
todo as `TODO_DUPLICATES_COMPLETE`, the todo list was re-indexed, but every
contract still pointed at the OLD `todo_idx` values. The contract's producer
party then resolved to nothing (route_lock: `party_keys={prod:"", cons:[""]}`,
planner: `contract_planner_no_party_match`), the finalize gate "checked" it and
posted GREEN, and the frontend shipped calling `GET /v1/national-day-offer/current`
that no todo built — the customer came back 30 minutes later with a 405.

Two pure, unit-tested rules:
  • `veto_producer_drops` — a todo that PRODUCES a contract endpoint for a
    consumer that survives is never dropped. Dropping it strands the consumer
    (a UI wired to a route nobody builds); if the endpoint truly pre-exists the
    executor will conclude NO_CHANGES cheaply. "Never delete more" (repair.py).
  • `rebind_after_drop` — after any todo removal, remap every party's
    `todo_idx` through old→new, drop consumers that were removed, and remove a
    contract whose producer or last consumer is gone (it binds nobody).
Both never raise and never mutate their inputs.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.rebind")


def _idx(party: Any) -> Optional[int]:
    if not isinstance(party, dict):
        return None
    v = party.get("todo_idx")
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    # A numeric-string idx ('1') is what Contract.from_dict int()s and the
    # validator accepts — it must rebind too, or the stale index survives
    # compaction (2026-09-06 refutation).
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


def veto_producer_drops(contracts: Optional[list], drop_idxs: Iterable[int]) -> tuple[set[int], list[dict]]:
    """Return (drop_idxs_kept, vetoes). A drop is vetoed when the todo is the
    `producer` of a contract with ≥1 consumer NOT in `drop_idxs`."""
    drops = {i for i in (drop_idxs or ()) if isinstance(i, int)}
    vetoes: list[dict] = []
    for c in (contracts or []):
        if not isinstance(c, dict):
            continue
        p = _idx(c.get("producer"))
        if p is None or p not in drops:
            continue
        surviving = [ci for ci in (_idx(x) for x in (c.get("consumers") or []))
                     if ci is not None and ci not in drops]
        if surviving:
            vetoes.append({"todo_idx": p, "contract_id": c.get("id"),
                           "consumers": surviving})
    kept = drops - {v["todo_idx"] for v in vetoes}
    if vetoes:
        _log.warning("todo_drop_vetoed_contract_producer", vetoes=vetoes)
    return kept, vetoes


def rebind_after_drop(contracts: Optional[list], kept_old_indices: list[int]) -> tuple[list, list[dict]]:
    """Remap party `todo_idx` values after todos at indices NOT in
    `kept_old_indices` were removed. `kept_old_indices` is the ORDERED list of
    surviving old indices (new index = position in the list). Returns
    (rebound_contracts, removed) where each removed entry says why."""
    old_to_new = {old: new for new, old in enumerate(kept_old_indices or [])}
    out: list = []
    removed: list[dict] = []
    for c in (contracts or []):
        if not isinstance(c, dict):
            out.append(c)
            continue
        c2 = dict(c)
        p = _idx(c.get("producer"))
        if p is not None:
            if p not in old_to_new:
                removed.append({"contract_id": c.get("id"), "reason": "producer_dropped",
                                "producer_todo_idx": p})
                continue
            c2["producer"] = {**c["producer"], "todo_idx": old_to_new[p]}
        cons_in = c.get("consumers") or []
        cons_out = []
        for x in cons_in:
            xi = _idx(x)
            if xi is None:
                cons_out.append(x)
            elif xi in old_to_new:
                cons_out.append({**x, "todo_idx": old_to_new[xi]})
        if cons_in and not cons_out:
            removed.append({"contract_id": c.get("id"), "reason": "all_consumers_dropped"})
            continue
        c2["consumers"] = cons_out
        out.append(c2)
    if removed or old_to_new != {i: i for i in old_to_new}:
        _log.info("contracts_rebound_after_todo_drop",
                  kept=len(out), removed=removed, remap=old_to_new)
    return out, removed


__all__ = ["veto_producer_drops", "rebind_after_drop", "todo_edit_ids", "todo_field", "rebind_dag_after_drop", "rebind_coverage_after_drop", "rebind_after_compaction", "set_todo_edit_ids", "compact_todos", "vetoed_drop_idxs", "producer_drop_rejection", "REJECTION_KEY"]

# Validator-side stash: `rebind_after_compaction` writes the loud rejection
# message here; `_validate_spec_json` pops it and returns (False, message).
REJECTION_KEY = "_producer_drop_rejection"


def producer_drop_rejection(removed: Optional[list], contracts_before: Optional[dict]) -> str:
    """The validator's rejection text when a contract was removed because its
    PRODUCER todo was dropped while a consumer todo still calls the endpoint.
    '' when no such removal happened. Pure."""
    for r in (removed or []):
        if not isinstance(r, dict) or r.get("reason") != "producer_dropped":
            continue
        cid = str(r.get("contract_id") or "?")
        c = (contracts_before or {}).get(cid) or {}
        ep = c.get("endpoint") if isinstance(c.get("endpoint"), dict) else {}
        pid = str((c.get("producer") or {}).get("project_id") or "?") if isinstance(c.get("producer"), dict) else "?"
        return (f"contract {cid}: its producer todo (idx {r.get('producer_todo_idx')}) was dropped "
                f"(research-only / out of scope — it edits no role=edit project) but consumer "
                f"todo(s) still call {(ep.get('method') or '?')} {(ep.get('path') or '?')}; "
                f"point the producer at a todo whose edit_project_ids include '{pid}' "
                f"or remove the consumer's call")
    return ""


def vetoed_drop_idxs(contracts: Optional[list], drop_idxs) -> set[int]:
    """`veto_producer_drops` for callers that only need the kept drop set."""
    kept, _vetoes = veto_producer_drops(contracts, drop_idxs)
    return kept


def compact_todos(d: Any, drop_idxs) -> Any:
    """Drop `todos[i]` for every i in `drop_idxs` AND remap contracts + dag
    through the same old→new table (`rebind_after_compaction`). The orchestrator's
    duplicate-work drop used to compact the todo list alone (2026-09-06
    refutation: stale todo_idx parties → party binds nobody → finalize GREEN,
    customer 405). Mutates and returns `d`; no-op on a non-dict."""
    if not isinstance(d, dict):
        return d
    todos = d.get("todos") or []
    drops = {i for i in (drop_idxs or ()) if isinstance(i, int)}
    kept_idx = [i for i in range(len(todos)) if i not in drops]
    d["todos"] = [todos[i] for i in kept_idx]
    rebind_after_compaction(d, kept_idx, len(todos))
    d.pop(REJECTION_KEY, None)   # judge/scope drops are vetoed upstream; no validator to read it here
    return d

def _ids_list(ids: Any) -> list:
    """A project-id value as a list: a list as-is, a JSON-encoded list (DB rows
    hand `project_ids` over as a string) decoded, any other scalar wrapped."""
    if isinstance(ids, list):
        return ids
    if isinstance(ids, str) and ids.lstrip().startswith("["):
        try:
            decoded = json.loads(ids)
            return decoded if isinstance(decoded, list) else []
        except (ValueError, TypeError) as e:
            _log.debug("todo_edit_ids_json_undecodable", error=str(e)[:80])
            return []
    return [ids]


def todo_edit_ids(todo) -> list:
    """The project ids a todo EDITS, whatever shape it is in: the raw model
    shape (`edit_project_ids`), the hardened validator shape (`project_ids` +
    `data.edit_project_ids`), or a DB row (`project_ids` possibly as a JSON
    string). Pre-2026-09-06 the party-project check read only the raw key,
    which the hardened shape never carries — so the TICKET-404 check passed
    everything."""
    if not isinstance(todo, dict):
        return []
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    for key in ("edit_project_ids", "project_ids"):
        ids = todo.get(key)
        if ids:
            return _ids_list(ids)
    ids = data.get("edit_project_ids") or data.get("project_ids")
    if ids:
        return _ids_list(ids)
    return []


def set_todo_edit_ids(todo: Any, ids: list) -> None:
    """Write a todo's EDIT project ids back in the shape that todo already
    uses: the raw `edit_project_ids`, or the hardened `project_ids` +
    `data.edit_project_ids`. A writer that only set the raw key left the
    hardened shape untouched, so the atlas-routing coercion silently did
    nothing (2026-09-07 hunt). Mutates in place; never raises."""
    if not isinstance(todo, dict):
        return
    vals = [str(x).strip() for x in (ids or []) if str(x).strip()]
    data = todo.get("data")
    hardened = isinstance(data, dict) and "edit_project_ids" in data
    if hardened:
        data["edit_project_ids"] = list(vals)
        todo["project_ids"] = list(vals)
        if "edit_project_ids" in todo:
            todo["edit_project_ids"] = list(vals)
        return
    todo["edit_project_ids"] = list(vals)
    if "project_ids" in todo:
        todo["project_ids"] = list(vals)


def todo_field(todo: Any, key: str, default: Any = "") -> Any:
    """A todo's scalar field whatever shape it is in: the raw model shape keeps
    `title` / `todo_type` / `risk` at the top level; the hardened validator
    shape (and the DB row) keeps them under `data`. A top-level key that is
    PRESENT (even empty) wins — it is the authored value; `data` is the
    fallback for the hardened shape. Non-dict → `default`.

    2026-09-06 audit (group specgen-persist-ids): `_strip_unsolicited_test_todos`
    and the implicit forced-serial fallback run AFTER `_validate_spec_json`
    hardened `parsed["todos"]`, so their top-level reads were dead keys — the
    unsolicited-test strip never fired and `contracts_inferred` was never set."""
    if not isinstance(todo, dict):
        return default
    if key in todo and todo.get(key) is not None:
        return todo.get(key)
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    val = data.get(key)
    return default if val is None else val


def rebind_dag_after_drop(dag: Optional[list], kept_old_indices: list[int]) -> list:
    """Remap every `dag[]` edge's `prerequisite` / `dependent` through the same
    old→new map `rebind_after_drop` uses; an edge touching a dropped todo is
    removed (it orders nothing). Pure — returns new edge dicts."""
    old_to_new = {old: new for new, old in enumerate(kept_old_indices or [])}
    out: list = []
    for e in (dag or []):
        if not isinstance(e, dict):
            continue
        pre, dep = e.get("prerequisite"), e.get("dependent")
        if isinstance(pre, bool) or isinstance(dep, bool):
            continue
        if pre in old_to_new and dep in old_to_new:
            out.append({**e, "prerequisite": old_to_new[pre], "dependent": old_to_new[dep]})
    return out


def _todo_ref_keys(todo: Any) -> set:
    """Every value a coverage row may use to name this todo: its stable id
    (`id` / `data.stable_id`) and its title (raw or hardened shape)."""
    if not isinstance(todo, dict):
        return set()
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    keys = {todo.get("id"), data.get("stable_id"), todo_field(todo, "title", None)}
    return {str(k).strip() for k in keys if k is not None and str(k).strip()}


def rebind_coverage_after_drop(coverage: Optional[list], todos_before: list,
                               kept_old_indices: list[int]) -> list:
    """Re-point `coverage[]` addressees after todos were dropped: an integer
    `addressed_by_todo_id` (positional) is remapped old→new; a stable-id or
    title reference (`addressed_by_todo_id` / `addressed_by_todo`) that names a
    DROPPED todo is cleared — the row must not claim a todo nobody builds
    (finalize's coverage_honesty would credit a phantom). Survivors' stable
    references are untouched (stable ids do not shift). Pure."""
    kept = [i for i in (kept_old_indices or []) if isinstance(i, int)]
    old_to_new = {old: new for new, old in enumerate(kept)}
    dropped_refs: set = set()
    for i, t in enumerate(todos_before or []):
        if i not in old_to_new:
            dropped_refs |= _todo_ref_keys(t)
    out: list = []
    for row in (coverage or []):
        if not isinstance(row, dict):
            out.append(row)
            continue
        r = dict(row)
        for key in ("addressed_by_todo_id", "addressed_by_todo"):
            if key not in r:
                continue
            ref = r[key]
            if isinstance(ref, int) and not isinstance(ref, bool):
                if ref in old_to_new:
                    r[key] = old_to_new[ref]
                else:
                    r.pop(key, None)
            elif str(ref or "").strip() in dropped_refs:
                r.pop(key, None)
        out.append(r)
    return out


def rebind_after_compaction(d: dict, kept_old_idxs: list, n_before: int) -> dict:
    """After the validator DROPPED todos and compacted the list, remap every
    contract party's `todo_idx` and every `dag[]` edge from the OLD positions
    to the new ones (2026-09-06 audit D1: a research-only drop silently
    re-targeted producer=1/consumer=2 onto the next todos). No-op when nothing
    was dropped. Mutates and returns `d`. Never raises."""
    try:
        if len(kept_old_idxs or []) == n_before:
            return d
        before = {str(c.get("id")): c for c in (d.get("contracts") or []) if isinstance(c, dict)}
        removed: list = []
        if isinstance(d.get("contracts"), list):
            d["contracts"], removed = rebind_after_drop(d.get("contracts"), list(kept_old_idxs))
        rejection = producer_drop_rejection(removed, before)
        if rejection:
            # A PRODUCER dropped while its consumer survives is a LOUD spec
            # rejection, never a silent contract delete (2026-09-06 refutation:
            # the old path shipped the consumer wired to a ghost route — the
            # 2026-09-05 405 class — through the research-only drop).
            d[REJECTION_KEY] = rejection
        if d.get("dag"):
            d["dag"] = rebind_dag_after_drop(d.get("dag"), list(kept_old_idxs))
        _log.info("contracts_rebound_after_compaction", kept=list(kept_old_idxs),
                  removed=len(removed or []))
    except Exception as e:  # noqa: BLE001
        _log.warning("rebind_after_compaction_failed", error=str(e)[:200])
    return d
