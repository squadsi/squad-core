"""v2/contracts/derive.py — deterministic contract FLOOR (2026-06-13).

The cross-todo verifier found 0 contracts in 201 specs because the
spec-generator model rarely emits them — even though 59% of specs are
multi-project (cross-project boundaries the verifier exists to check).

This module synthesizes a reliable contract floor from the todo
structure, so the verifier always has something to check on a
multi-project spec. The model may still emit richer `http_api`
contracts; those WIN the dedup (see `merge_derived_contracts`).

## The anti-hallucination rule (the whole design hinges on this)

A derived contract must NEVER invent an endpoint method+path. A fake
path would make `verify_spec_finalize` block on a boundary that doesn't
exist — strictly worse than no contract. So every derived contract has
`type="shared_dto"`, which is NOT in `_HTTP_TYPES` (schema.py:46) and is
therefore EXEMPT from the endpoint requirement (schema.py:722). It
asserts only the producer→consumer *linkage* (which todo emits an
interface that which other todo depends on). The `shared_dto` type is
also exempt from the URL-divergence check in the verifier, so a derived
contract can never produce a false block — it only enriches the DAG and
gives the model's contracts (if any) company in the shadow logs.

## What we derive from (priority order, strongest first)

1. `depends_on_todos` edges that cross `edit_project_ids` boundaries —
   the model EXPLICITLY declared "todo B depends on todo A" and they
   live in different projects. This is the strongest, least-ambiguous
   signal: a cross-project dependency the model itself stated.

Only signal #1 is implemented. Role-pairing heuristics (a backend
"endpoint" todo + a frontend "service" todo) were considered but
rejected for the floor: they guess intent the model didn't state, which
risks deriving a linkage that isn't real. The floor must be precise, not
broad — breadth is the model's job. If signal #1 yields nothing, we
derive nothing (and the existing multi-project hard-check still forces
the model to try).
"""
from __future__ import annotations

from typing import Any


def _norm_title(t: Any) -> str:
    """Normalize a todo title for matching depends_on_todos (which
    references prior todos by their EXACT title string)."""
    return str(t or "").strip()


def _edit_pids(todo: dict) -> list[str]:
    """The projects a todo edits. `edit_project_ids` is canonical;
    `project_ids` is the legacy fallback used elsewhere in the codebase
    (e.g. the multi-project hard-check at spec_generator.py:2523)."""
    pids = todo.get("edit_project_ids")
    if not pids:
        pids = todo.get("project_ids") or []
    if isinstance(pids, str):
        import json
        try:
            pids = json.loads(pids)
        except Exception:
            pids = []
    return [str(p) for p in (pids or []) if p]


def _primary_pid(todo: dict) -> str:
    """A single project_id to stamp on a contract party. A todo edits a
    list of projects; for the linkage we use the first (todos are
    decomposed per-project, so the list is almost always length 1)."""
    pids = _edit_pids(todo)
    return pids[0] if pids else ""


def derive_contracts(todos: list[dict]) -> list[dict]:
    """Return a list of derived `shared_dto` contract dicts (the floor).

    Each dict is shaped for `Contract.from_dict` + `validate_contract`:
      {id, type:"shared_dto", transport:"http", status:"proposed",
       producer:{project_id, todo_idx}, consumers:[{project_id, todo_idx}],
       notes, _derived: True}

    `_derived` is a marker the injector strips before persistence; it
    lets the shadow logger distinguish derived from model-emitted.

    NEVER raises — a derivation bug must not break spec validation. On
    any error it returns whatever it accumulated (possibly []).
    """
    out: list[dict] = []
    try:
        if not isinstance(todos, list) or len(todos) < 2:
            return out

        # title -> 0-based index (first occurrence wins; titles are
        # supposed to be unique per spec — depends_on_todos relies on it).
        title_to_idx: dict[str, int] = {}
        for idx, t in enumerate(todos):
            if not isinstance(t, dict):
                continue
            title = _norm_title(t.get("title") or (t.get("data") or {}).get("title")
                                if isinstance(t.get("data"), dict) else t.get("title"))
            if title and title not in title_to_idx:
                title_to_idx[title] = idx

        # Dedup derived linkages by (producer_idx, consumer_idx).
        seen: set[tuple[int, int]] = set()

        # Signal #1: cross-project depends_on_todos edges.
        # depends_on_todos on the CONSUMER names the PRODUCER's title.
        for consumer_idx, consumer in enumerate(todos):
            if not isinstance(consumer, dict):
                continue
            deps = consumer.get("depends_on_todos") or (
                (consumer.get("data") or {}).get("depends_on_todos")
                if isinstance(consumer.get("data"), dict) else None) or []
            if isinstance(deps, str):
                deps = [deps]
            consumer_pids = set(_edit_pids(consumer))
            consumer_pid = _primary_pid(consumer)
            if not consumer_pid:
                continue
            for dep_title in deps:
                producer_idx = title_to_idx.get(_norm_title(dep_title))
                if producer_idx is None or producer_idx == consumer_idx:
                    continue
                producer = todos[producer_idx]
                if not isinstance(producer, dict):
                    continue
                producer_pids = set(_edit_pids(producer))
                producer_pid = _primary_pid(producer)
                if not producer_pid:
                    continue
                # CROSS-project only: if producer and consumer share all
                # their projects, same-project serialization already
                # orders them — no contract needed (and the verifier
                # only cares about cross-project drift).
                if producer_pids and consumer_pids and producer_pids == consumer_pids:
                    continue
                key = (producer_idx, consumer_idx)
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "id": f"derived_link_{producer_idx}_{consumer_idx}",
                    "type": "shared_dto",
                    "transport": "http",
                    "status": "proposed",
                    "producer": {
                        "project_id": producer_pid,
                        "todo_idx": producer_idx,
                    },
                    "consumers": [{
                        "project_id": consumer_pid,
                        "todo_idx": consumer_idx,
                    }],
                    "notes": (
                        "Auto-derived from a cross-project depends_on_todos "
                        "edge. Producer todo emits an interface the consumer "
                        "todo relies on. No endpoint asserted (shared_dto)."
                    ),
                    "_derived": True,
                })
    except Exception:
        # Telemetry/floor must never break validation.
        return out
    return out


def merge_derived_contracts(
    model_contracts: list[dict] | None,
    derived: list[dict],
) -> list[dict]:
    """Merge derived contracts UNDER model-emitted ones.

    A model contract for the same (producer_idx, consumer_idx) pair WINS
    — it's richer (real endpoint, shapes, guarantees). We only add a
    derived `shared_dto` for a linkage the model didn't already cover.

    Returns a fresh list; never mutates inputs. Never raises.
    """
    try:
        model_contracts = list(model_contracts or [])

        def _pairs(contract: dict) -> set[tuple[int, int]]:
            prod = (contract.get("producer") or {})
            # boundary/endpoint shape may not carry producer idx — read
            # the producer dict directly (both shapes keep producer top-level).
            p_idx = prod.get("todo_idx")
            if p_idx is None:
                return set()
            result: set[tuple[int, int]] = set()
            for cons in (contract.get("consumers") or []):
                c_idx = (cons or {}).get("todo_idx")
                if c_idx is not None:
                    result.add((int(p_idx), int(c_idx)))
            return result

        covered: set[tuple[int, int]] = set()
        for c in model_contracts:
            if isinstance(c, dict):
                covered |= _pairs(c)
        # The REVERSE of every model pair (2026-09-06 refutation): a loose
        # `depends_on_todos` note on the producer derived C→A on top of the
        # model's A→C and the DAG resolver rejected the spec as a cycle the
        # model never emitted.
        model_reverse = {(c_idx, p_idx) for (p_idx, c_idx) in covered}

        merged = list(model_contracts)
        for d in derived:
            if not isinstance(d, dict):
                continue
            d_pairs = _pairs(d)
            # Add the derived contract only if NONE of its pairs (or their
            # reverse) are already covered by a model contract.
            if d_pairs and not (d_pairs & covered) and not (d_pairs & model_reverse):
                merged.append(d)
                covered |= d_pairs
        return merged
    except Exception:
        # On any merge error, prefer the model's contracts untouched.
        return list(model_contracts or [])
