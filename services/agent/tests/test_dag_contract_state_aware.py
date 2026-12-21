"""Contract-state-aware DAG ordering (2026-07-22).

Founder ask: with binding contracts, cross-repo todos should build in PARALLEL,
not producer→consumer serial. A LOCKED contract is the fixed law — every party
builds against the contract (route_lock) and STEP C verifies convergence at
finalize — so the producer→consumer ordering edge buys nothing cross-repo but
latency. PROPOSED contracts keep the edge (producer-first + feed-forward).

compute_layers(..., parallelize_locked=True) drops the edge only for locked
contracts; the flag off restores the always-serial legacy behavior.
"""
from __future__ import annotations

from v2.dag_builder import compute_layers


def _todo(idx: int, title: str, project: str) -> dict:
    return {
        "title": title,
        "edit_project_ids": [project],
        "todo_type": "code_change",
        "data": {"title": title, "edit_project_ids": [project]},
    }


def _contract(cid, producer_idx, producer_pid, consumers, status="proposed"):
    return {
        "id": cid,
        "status": status,
        "transport": "http",
        "endpoint": {"method": "POST", "path": "/v1/otp"},
        "producer": {"project_id": producer_pid, "todo_idx": producer_idx},
        "consumers": [{"project_id": pid, "todo_idx": i} for (i, pid) in consumers],
    }


# 3 OTP repos: backend (producer) + two frontends (consumers).
def _otp_todos():
    return [
        _todo(0, "backend OTP endpoint", "proj_backend"),
        _todo(1, "newpanel OTP login", "proj_newpanel"),
        _todo(2, "admin OTP login", "proj_admin"),
    ]


def _layer_of(res, idx):
    for pos, layer in enumerate(res.layers):
        if idx in list(layer.node_ids):
            return pos
    return -1


def test_proposed_contract_keeps_producer_first():
    res = compute_layers(
        _otp_todos(),
        contracts=[_contract("c1", 0, "proj_backend", [(1, "proj_newpanel"), (2, "proj_admin")], status="proposed")],
    )
    assert res.ok
    # producer strictly before both consumers
    assert _layer_of(res, 0) < _layer_of(res, 1)
    assert _layer_of(res, 0) < _layer_of(res, 2)


def test_locked_contract_runs_all_in_parallel():
    res = compute_layers(
        _otp_todos(),
        contracts=[_contract("c1", 0, "proj_backend", [(1, "proj_newpanel"), (2, "proj_admin")], status="locked")],
    )
    assert res.ok
    # all three co-layer (no producer→consumer wait) → one parallel batch
    assert _layer_of(res, 0) == _layer_of(res, 1) == _layer_of(res, 2) == 0
    assert res.max_parallelism >= 3


def test_kill_switch_restores_serial_for_locked():
    res = compute_layers(
        _otp_todos(),
        contracts=[_contract("c1", 0, "proj_backend", [(1, "proj_newpanel"), (2, "proj_admin")], status="locked")],
        parallelize_locked=False,
    )
    assert res.ok
    # flag off → locked behaves like legacy (edge kept, producer-first)
    assert _layer_of(res, 0) < _layer_of(res, 1)
    assert _layer_of(res, 0) < _layer_of(res, 2)


def test_missing_status_defaults_to_proposed_serial():
    c = _contract("c1", 0, "proj_backend", [(1, "proj_newpanel")], status="proposed")
    c.pop("status")  # no status key → treated as proposed
    res = compute_layers(_otp_todos(), contracts=[c])
    assert res.ok
    assert _layer_of(res, 0) < _layer_of(res, 1)


def test_only_the_contract_edge_is_dropped_not_other_deps():
    # Dropping a locked contract's producer→consumer edge must NOT remove any
    # OTHER ordering. An explicit dep (or file-overlap edge) that also links the
    # same two todos keeps them serial — we only relax the contract-implied wait.
    res = compute_layers(
        _otp_todos(),
        contracts=[_contract("c1", 0, "proj_backend", [(1, "proj_newpanel")], status="locked")],
        explicit_deps=[{"prerequisite": 0, "dependent": 1}],
    )
    assert res.ok
    # explicit dep still forces 0 before 1 even though the contract edge dropped
    assert _layer_of(res, 0) < _layer_of(res, 1)
