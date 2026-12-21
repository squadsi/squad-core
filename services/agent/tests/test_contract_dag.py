"""Regression tests for v2.contracts.dag.

Phase 0 ships the resolver only — Phase 2 wires it into the
pipeline. These tests lock the layering contract so Phase 2 can
safely depend on:

  1. Contract producer/consumer edges produce correct layers.
  2. Same-project todos serialize in declared order.
  3. Explicit `dag` entries from spec_gen are honored.
  4. Cycles raise ContractCycle with the offending nodes named.
  5. Layer membership is sorted (deterministic output).
"""

from __future__ import annotations

import pytest

from v2.contracts import (
    Contract,
    ContractParty,
    HttpEndpoint,
    JsonShape,
    TodoDep,
    resolve_dag,
)
from v2.contracts.dag import ContractCycle


def _todo(idx: int, project_id: str) -> dict:
    return {
        "order_idx": idx,
        "description": f"todo {idx}",
        "project_ids": [project_id],
    }


def _contract(
    contract_id: str,
    producer: tuple[str, int],
    consumers: list[tuple[str, int]],
    path: str = "/v1/x",
) -> Contract:
    return Contract(
        id=contract_id,
        endpoint=HttpEndpoint(method="POST", path=path),
        producer=ContractParty(project_id=producer[0], todo_idx=producer[1]),
        consumers=tuple(
            ContractParty(project_id=p, todo_idx=i)
            for (p, i) in consumers
        ),
        request_body=JsonShape(type="any"),
    )


def test_empty_todos_returns_empty_layers():
    assert resolve_dag([]) == []


def test_two_independent_todos_one_layer():
    """Two todos in DIFFERENT projects with NO contracts can both
    run in layer 0 — full parallelism."""
    todos = [
        _todo(0, "proj_a"),
        _todo(1, "proj_b"),
    ]
    layers = resolve_dag(todos)
    assert layers == [[0, 1]], (
        f"independent todos should be one layer, got {layers}"
    )


def test_same_project_serializes_by_order():
    """Two todos in the SAME project serialize: layer 0 = first todo,
    layer 1 = second. Workspace pool can't parallel-clone the same
    project."""
    todos = [
        _todo(0, "proj_a"),
        _todo(1, "proj_a"),
        _todo(2, "proj_a"),
    ]
    layers = resolve_dag(todos)
    assert layers == [[0], [1], [2]], (
        f"same-project todos should serialize, got {layers}"
    )


def test_contract_edge_forces_serial():
    """todo 0 produces an endpoint that todo 1 consumes. todo 1 must
    wait for todo 0 even though they're in different projects."""
    todos = [
        _todo(0, "proj_backend"),
        _todo(1, "proj_frontend"),
    ]
    contracts = [_contract(
        "c1",
        producer=("proj_backend", 0),
        consumers=[("proj_frontend", 1)],
    )]
    layers = resolve_dag(todos, contracts)
    assert layers == [[0], [1]], (
        f"producer→consumer must serialize, got {layers}"
    )


def test_two_consumers_share_a_layer():
    """One producer todo feeds TWO consumer todos. Producer is layer 0;
    the two consumers can parallelize in layer 1."""
    todos = [
        _todo(0, "proj_backend"),
        _todo(1, "proj_frontend_a"),
        _todo(2, "proj_frontend_b"),
    ]
    contracts = [_contract(
        "c1",
        producer=("proj_backend", 0),
        consumers=[("proj_frontend_a", 1), ("proj_frontend_b", 2)],
    )]
    layers = resolve_dag(todos, contracts)
    assert layers == [[0], [1, 2]], (
        f"two independent consumers should share layer 1, got {layers}"
    )


def test_diamond_collapses_correctly():
    """Classic diamond:
            0
           / \\
          1   2
           \\ /
            3
    layers: [[0], [1, 2], [3]]
    """
    todos = [
        _todo(0, "p0"),
        _todo(1, "p1"),
        _todo(2, "p2"),
        _todo(3, "p3"),
    ]
    contracts = [
        _contract("a", ("p0", 0), [("p1", 1)], path="/a"),
        _contract("b", ("p0", 0), [("p2", 2)], path="/b"),
        _contract("c", ("p1", 1), [("p3", 3)], path="/c"),
        _contract("d", ("p2", 2), [("p3", 3)], path="/d"),
    ]
    layers = resolve_dag(todos, contracts)
    assert layers == [[0], [1, 2], [3]], (
        f"diamond layering wrong, got {layers}"
    )


def test_explicit_dag_dep_honored():
    """spec_gen escape hatch: explicit edge between todos that don't
    share a project AND don't share a contract."""
    todos = [
        _todo(0, "proj_a"),
        _todo(1, "proj_b"),
    ]
    deps = [TodoDep(prerequisite=0, dependent=1, reason="db migration")]
    layers = resolve_dag(todos, explicit_deps=deps)
    assert layers == [[0], [1]], (
        f"explicit dep ignored, got {layers}"
    )


def test_cycle_through_contracts_raises():
    """A → B (via contract) and B → A (via contract) ⇒ cycle."""
    todos = [_todo(0, "pa"), _todo(1, "pb")]
    contracts = [
        _contract("forward", ("pa", 0), [("pb", 1)], path="/forward"),
        _contract("backward", ("pb", 1), [("pa", 0)], path="/backward"),
    ]
    with pytest.raises(ContractCycle) as exc:
        resolve_dag(todos, contracts)
    assert 0 in exc.value.cycle and 1 in exc.value.cycle


def test_cycle_through_explicit_deps_raises():
    todos = [_todo(0, "pa"), _todo(1, "pb"), _todo(2, "pc")]
    deps = [
        TodoDep(prerequisite=0, dependent=1),
        TodoDep(prerequisite=1, dependent=2),
        TodoDep(prerequisite=2, dependent=0),  # cycle
    ]
    with pytest.raises(ContractCycle):
        resolve_dag(todos, explicit_deps=deps)


def test_self_loop_ignored_not_cycle():
    """A self-loop in an explicit dep (prereq == dependent) is a
    spec_gen mistake. The resolver silently drops it — never treats
    it as a cycle."""
    todos = [_todo(0, "pa")]
    deps = [TodoDep(prerequisite=0, dependent=0)]
    layers = resolve_dag(todos, explicit_deps=deps)
    assert layers == [[0]]


def test_out_of_range_indices_ignored():
    """Defensive: a spec_gen mistake referencing a non-existent
    todo_idx must be ignored, not crash. spec_gen validators catch
    this separately; the resolver shouldn't fail on it."""
    todos = [_todo(0, "pa"), _todo(1, "pb")]
    contracts = [_contract(
        "bad", ("pa", 0), [("pb", 99)], path="/x",
    )]
    layers = resolve_dag(todos, contracts)
    # 99 is out of range — no edge added — both todos parallel.
    assert layers == [[0, 1]], (
        f"out-of-range consumer should be ignored, got {layers}"
    )


def test_layer_membership_is_deterministic():
    """Indices within a layer must be sorted so the output is
    reproducible. This matters for tests and for the audit log."""
    todos = [_todo(i, f"p{i}") for i in range(5)]
    contracts = [_contract(
        "fan_out", ("p0", 0),
        [("p1", 1), ("p2", 2), ("p3", 3), ("p4", 4)],
    )]
    layers = resolve_dag(todos, contracts)
    assert layers == [[0], [1, 2, 3, 4]], (
        f"layer should be sorted ascending, got {layers}"
    )


def test_mixed_same_project_and_contract():
    """todo 0 + todo 1 in the same project (proj_a), todo 0 also
    produces a contract consumed by todo 2 in proj_b.

    Expected layering:
      layer 0: [0]      (both 1 and 2 depend on 0)
      layer 1: [1, 2]   (independent of each other)
    """
    todos = [
        _todo(0, "proj_a"),
        _todo(1, "proj_a"),
        _todo(2, "proj_b"),
    ]
    contracts = [_contract(
        "c1", ("proj_a", 0), [("proj_b", 2)],
    )]
    layers = resolve_dag(todos, contracts)
    assert layers == [[0], [1, 2]], (
        f"mixed same-project+contract layering wrong, got {layers}"
    )


def test_todoDep_round_trip():
    """Phase 1 will persist TodoDeps as dicts inside the spec JSON."""
    dep = TodoDep(prerequisite=0, dependent=1, reason="db migration")
    d = dep.to_dict()
    assert d == {
        "prerequisite": 0,
        "dependent": 1,
        "reason": "db migration",
    }
    assert TodoDep.from_dict(d) == dep


def test_todoDep_round_trip_without_reason():
    dep = TodoDep(prerequisite=0, dependent=1)
    d = dep.to_dict()
    assert "reason" not in d  # empty reason elided
    restored = TodoDep.from_dict(d)
    assert restored == dep
