"""persist_ids — the spec-gen → DB → execution bridge for the DAG inputs and
the stable contract-party ids (2026-09-06 audit, group specgen-persist-ids).

Two facts spec-gen knew were lost between the model's JSON and execution:

  * `parsed["dag"]` (the model's explicit ordering edges) and the degraded
    marker (`contracts_degraded` / `contracts_inferred="forced_serial"`)
    were never persisted — the `specs` table has no such columns and the
    orchestrator's analysis_blob did not carry them — so the DAG driver read
    `spec.get("dag")` off the DB row (always None) and a multi-project spec
    shipped WITHOUT contracts ran its cross-project todos in parallel.
    `analysis_extras()` puts them into `specs.analysis`; `dag_inputs()` reads
    them back row-first, analysis-second.

  * Contract parties were authored by `todo_idx` and only stamped with the
    stable `todo_id` at commit/finalize time (from an in-memory list). The
    matchers prefer the stable id, but the persisted `specs.contracts` never
    carried one. `stamp_contract_todo_ids()` resolves the ids from the
    created todo rows' `order_idx` right after persist, so every later
    reader (feedforward, planner_park, route_lock, verifier) joins on it.

Pure helpers; the only I/O is logging. Every swallow is logged.
"""
from __future__ import annotations

import json
from typing import Any

from observability.logging import get_logger

from .schema import resolve_contract_todo_ids

_log = get_logger("squadcode.contracts.persist_ids")

FORCED_SERIAL = "forced_serial"


def analysis_extras(parsed: Any) -> dict:
    """The spec-gen fields execution needs but no `specs` column holds.

    `dag` is the model's explicit `{prerequisite, dependent}` edge list;
    `contracts_inferred` is the degraded-spec marker: the explicit value when
    spec-gen set it, else `forced_serial` whenever the spec shipped through a
    contracts-degrade path (`contracts_degraded`), else "".
    """
    p = parsed if isinstance(parsed, dict) else {}
    dag = p.get("dag")
    inferred = str(p.get("contracts_inferred") or "").strip()
    if not inferred and p.get("contracts_degraded"):
        inferred = FORCED_SERIAL
    out = {
        "dag": [e for e in dag if isinstance(e, dict)] if isinstance(dag, list) else [],
        "contracts_inferred": inferred,
    }
    # 2026-12-22: the kept-tests decision (repo conventions / plan tweak) — the builder's
    # write guard and the commit guard read it (v2/repo_test_conventions).
    if isinstance(p.get("tests_policy"), dict) and p["tests_policy"]:
        out["tests_policy"] = p["tests_policy"]
    # 2026-12-25: the parts of the request the planner declined (Hard Rule 12) — the plan-coverage check
    # (v2/requirements_coverage) must never put them back.
    dec = p.get("declined")
    if isinstance(dec, list):
        kept = [{"item": str(d.get("item") or "")[:300], "reason": str(d.get("reason") or "")[:300]}
                if isinstance(d, dict) else {"item": str(d)[:300], "reason": ""}
                for d in dec[:40] if (d.get("item") if isinstance(d, dict) else d)]
        if kept:
            out["declined"] = kept
    return out


def analysis_with_extras(parsed: Any) -> dict:
    """`parsed["per_project_analysis"]` with the execution extras folded in.

    The spec-first persist path passed the per-project analysis ALONE, so the
    model's `dag` edges and the degraded marker were dropped for every spec that
    took it — a degraded multi-project spec then ran its cross-project todos in
    parallel with no ordering at all (2026-09-07 hunt)."""
    base = parsed.get("per_project_analysis") if isinstance(parsed, dict) else None
    return {**(base if isinstance(base, dict) else {}), **analysis_extras(parsed)}


def _analysis_of(spec: Any) -> dict:
    """`spec["analysis"]` as a dict — the column is jsonb (dict) but a few
    session-shaped callers hand it over as a JSON string."""
    raw = (spec or {}).get("analysis") if isinstance(spec, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError) as e:
            _log.warning("persist_ids.analysis_unparseable", error=str(e)[:120])
    return {}


def dag_inputs(spec: Any) -> tuple[list, list, str]:
    """(contracts, dag_edges, contracts_inferred) for `dag_builder.compute_layers`.

    Reads the spec row's own keys first (a session-shaped spec that still
    carries the parsed fields) and falls back to `spec["analysis"]`, which is
    where `analysis_extras()` persisted them. A missing key at both levels is
    an empty list / "" — never None.
    """
    s = spec if isinstance(spec, dict) else {}
    a = _analysis_of(s)
    contracts = s.get("contracts")
    if not isinstance(contracts, list):
        contracts = []
    dag = s.get("dag")
    if not isinstance(dag, list) or not dag:
        dag = a.get("dag")
        if not isinstance(dag, list):
            dag = []
    inferred = str(s.get("contracts_inferred") or a.get("contracts_inferred") or "").strip()
    return contracts, [e for e in dag if isinstance(e, dict)], inferred


def idx_to_todo_id(created_todos: Any) -> dict[int, str]:
    """{order_idx: todo_id} from the rows `create_todos_bulk` returned.

    `order_idx` is the enumerate() position in the authored todos[] — the
    same 0-based index contract parties were written against — so it is the
    correct key even when an empty-description todo was skipped.
    """
    out: dict[int, str] = {}
    for row in (created_todos or []):
        if not isinstance(row, dict):
            continue
        idx = row.get("order_idx")
        tid = str(row.get("id") or "").strip()
        if isinstance(idx, bool) or not isinstance(idx, int) or not tid:
            continue
        out[idx] = tid
    return out


def stamp_contract_todo_ids(contracts: Any, created_todos: Any) -> tuple[list, bool]:
    """Stamp `todo_id` onto every contract party from the persisted rows.

    Returns (stamped_contracts, changed). `changed` is False when there is
    nothing to stamp (no contracts, no rows, or every party already carries
    the same id) so the caller can skip the UPDATE.
    """
    if not isinstance(contracts, list) or not contracts:
        return (contracts if isinstance(contracts, list) else []), False
    mapping = idx_to_todo_id(created_todos)
    if not mapping:
        _log.warning("persist_ids.no_todo_rows_to_stamp", contracts=len(contracts))
        return contracts, False
    stamped = resolve_contract_todo_ids(contracts, mapping)
    changed = stamped != contracts
    unresolved = [
        (c.get("id") or f"#{i}")
        for i, c in enumerate(stamped)
        if isinstance(c, dict) and (
            (isinstance(c.get("producer"), dict) and not c["producer"].get("todo_id"))
            or any(isinstance(x, dict) and not x.get("todo_id")
                   for x in (c.get("consumers") or []))
        )
    ]
    if unresolved:
        _log.warning("persist_ids.parties_unresolved", contracts=unresolved[:8])
    return stamped, changed


__all__ = [
    "FORCED_SERIAL",
    "analysis_with_extras",
    "analysis_extras",
    "dag_inputs",
    "idx_to_todo_id",
    "stamp_contract_todo_ids",
]
