"""Phase 2 tests for contract-aware DAG layer building.

These tests verify v2.dag_builder.compute_layers correctly threads
contracts + explicit_deps + the forced_serial fallback into hard
edges. Coverage:

  1. Contract producer → consumer edge forces serial.
  2. Multiple consumers of one producer share a layer.
  3. Two independent contracts in the same spec → independent layers.
  4. Explicit dag entries are honored.
  5. forced_serial flag collapses to one chain.
  6. Cycles raise (DAG result.ok=False with error).
  7. Malformed contracts don't crash (defensive).
  8. Existing file-overlap behavior preserved when no contracts.
"""

from __future__ import annotations

from v2.dag_builder import compute_layers


def _todo(idx: int, title: str, project: str) -> dict:
    # dag_builder reads `data.title` + `data.edit_project_ids` (the
    # post-validator shape that gets persisted to milestones.data).
    return {
        "title": title,
        "description": f"todo {idx}",
        "edit_project_ids": [project],
        "todo_type": "code_change",
        "data": {
            "title": title,
            "edit_project_ids": [project],
        },
    }


def _contract(
    cid: str,
    producer_idx: int,
    producer_pid: str,
    consumers: list[tuple[int, str]],
    path: str = "/v1/x",
) -> dict:
    return {
        "id": cid,
        "transport": "http",
        "endpoint": {"method": "POST", "path": path},
        "producer": {
            "project_id": producer_pid,
            "todo_idx": producer_idx,
        },
        "consumers": [
            {"project_id": pid, "todo_idx": i}
            for (i, pid) in consumers
        ],
    }


# ─────────────────────────────────────────────────────────────────────
# 1. Contract producer → consumer adds a hard edge
# ─────────────────────────────────────────────────────────────────────

def test_contract_forces_serial():
    """Producer in layer 0, consumer in layer 1 — even though they're
    in different projects with no file overlap."""
    todos = [
        _todo(0, "Backend: add endpoint", "proj_backend"),
        _todo(1, "Frontend: call endpoint", "proj_frontend"),
    ]
    contracts = [_contract(
        "c1", 0, "proj_backend", [(1, "proj_frontend")],
    )]
    result = compute_layers(todos, contracts=contracts)
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    assert layer_ids == [[0], [1]], f"layers={layer_ids}"


# ─────────────────────────────────────────────────────────────────────
# 2. Multiple consumers of one producer share a layer
# ─────────────────────────────────────────────────────────────────────

def test_fan_out_contract_layers_correctly():
    """One producer feeds two independent consumers → producer in
    layer 0, both consumers in layer 1."""
    todos = [
        _todo(0, "Backend: add endpoint", "proj_backend"),
        _todo(1, "Frontend A: consume", "proj_fa"),
        _todo(2, "Frontend B: consume", "proj_fb"),
    ]
    contracts = [_contract(
        "fan",
        producer_idx=0, producer_pid="proj_backend",
        consumers=[(1, "proj_fa"), (2, "proj_fb")],
    )]
    result = compute_layers(todos, contracts=contracts)
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    assert layer_ids == [[0], [1, 2]], f"layers={layer_ids}"
    assert result.max_parallelism == 2


# ─────────────────────────────────────────────────────────────────────
# 3. Independent contracts: independent layers possible
# ─────────────────────────────────────────────────────────────────────

def test_independent_contracts_can_parallelize():
    """Two contracts with disjoint producer/consumer todos → both
    pairs run independently."""
    todos = [
        _todo(0, "Backend A: add endpoint A", "proj_ba"),
        _todo(1, "Frontend A: call A", "proj_fa"),
        _todo(2, "Backend B: add endpoint B", "proj_bb"),
        _todo(3, "Frontend B: call B", "proj_fb"),
    ]
    contracts = [
        _contract("a", 0, "proj_ba", [(1, "proj_fa")], path="/a"),
        _contract("b", 2, "proj_bb", [(3, "proj_fb")], path="/b"),
    ]
    result = compute_layers(todos, contracts=contracts)
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    # Layer 0: both producers in parallel; Layer 1: both consumers in parallel.
    assert layer_ids == [[0, 2], [1, 3]], f"layers={layer_ids}"
    assert result.max_parallelism == 2


# ─────────────────────────────────────────────────────────────────────
# 4. Explicit dag entries from spec_gen
# ─────────────────────────────────────────────────────────────────────

def test_explicit_dag_honored():
    """spec_gen escape hatch: explicit edge that contracts can't
    express. E.g. a migration todo other todos depend on."""
    todos = [
        _todo(0, "Run migration", "proj_db"),
        _todo(1, "Backend reads new column", "proj_backend"),
    ]
    deps = [{
        "prerequisite": 0,
        "dependent": 1,
        "reason": "migration must run first",
    }]
    result = compute_layers(todos, explicit_deps=deps)
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    assert layer_ids == [[0], [1]]


# ─────────────────────────────────────────────────────────────────────
# 5. forced_serial fallback collapses to single chain
# ─────────────────────────────────────────────────────────────────────

def test_forced_serial_collapses_to_chain():
    """When spec_gen forgot to emit contracts for a multi-project
    spec, the implicit-contract fallback sets
    contracts_inferred='forced_serial' — the DAG must serialize
    every consecutive pair."""
    todos = [
        _todo(0, "First", "proj_a"),
        _todo(1, "Second", "proj_b"),
        _todo(2, "Third", "proj_c"),
    ]
    result = compute_layers(todos, contracts_inferred="forced_serial")
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    # Strict serial chain
    assert layer_ids == [[0], [1], [2]], f"layers={layer_ids}"
    assert result.max_parallelism == 1
    # Warning should mention the fallback so ops sees it.
    assert any("forced_serial" in w for w in result.warnings), (
        result.warnings
    )


def test_forced_serial_noop_when_only_one_todo():
    """Single-todo spec with forced_serial flag must still work.
    No consecutive pair → no edges added → one layer."""
    todos = [_todo(0, "Solo", "proj_a")]
    result = compute_layers(todos, contracts_inferred="forced_serial")
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    assert layer_ids == [[0]]


# ─────────────────────────────────────────────────────────────────────
# 6. Cycles handled
# ─────────────────────────────────────────────────────────────────────

def test_contract_cycle_caught():
    """A → B and B → A via contracts → cycle → DAG flagged invalid."""
    todos = [
        _todo(0, "X", "proj_a"),
        _todo(1, "Y", "proj_b"),
    ]
    contracts = [
        _contract("ab", 0, "proj_a", [(1, "proj_b")], path="/ab"),
        _contract("ba", 1, "proj_b", [(0, "proj_a")], path="/ba"),
    ]
    result = compute_layers(todos, contracts=contracts)
    assert not result.ok
    assert result.errors  # cycle error
    assert "cycle" in (result.errors[0] or "").lower()


# ─────────────────────────────────────────────────────────────────────
# 7. Defensive: malformed contracts don't crash
# ─────────────────────────────────────────────────────────────────────

def test_malformed_contract_skipped_not_crashed():
    """Spec_gen validator should catch these, but compute_layers must
    not crash if a malformed contract slips through."""
    todos = [
        _todo(0, "A", "proj_a"),
        _todo(1, "B", "proj_b"),
    ]
    contracts = [
        {"id": "broken", "producer": None, "consumers": [
            {"todo_idx": 1},  # missing project_id
        ]},
    ]
    # Should not raise
    result = compute_layers(todos, contracts=contracts)
    # Without valid edges, both todos can run in parallel.
    assert result.ok
    layer_ids = [sorted(L.node_ids) for L in result.layers]
    assert layer_ids == [[0, 1]]


def test_out_of_range_contract_indices_skipped():
    todos = [_todo(0, "A", "proj_a")]
    contracts = [_contract(
        "oob", producer_idx=0, producer_pid="proj_a",
        consumers=[(99, "proj_b")],
    )]
    result = compute_layers(todos, contracts=contracts)
    assert result.ok
    assert [sorted(L.node_ids) for L in result.layers] == [[0]]


# ─────────────────────────────────────────────────────────────────────
# 8. Existing file-overlap behavior preserved
# ─────────────────────────────────────────────────────────────────────

def test_no_contracts_uses_file_overlap_or_independent():
    """When the spec emits NO contracts and todos don't share files,
    the existing behavior (parallel by default within the same
    project — well, no, same project serializes; different projects
    parallelize) is preserved."""
    todos = [
        _todo(0, "A", "proj_a"),
        _todo(1, "B", "proj_b"),
    ]
    result = compute_layers(todos)
    assert result.ok
    # No edges → both in layer 0.
    assert [sorted(L.node_ids) for L in result.layers] == [[0, 1]]
