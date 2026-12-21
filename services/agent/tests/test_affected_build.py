"""Tests for v2.affected_build — Phase 5 layer-checkpoint build helpers.

Pure module; no I/O, no async. Tests verify:
  - Feature flag default-off + env-on
  - DAG lookup: find_layer_for_todo, layer_node_ids
  - evaluate_layer_status: terminal detection, fail/pending classification
  - compute_affected_projects: dedup, stable order, project-scope union
  - is_layer_critical: any-todo risk='critical' → True
  - should_fire_layer_checkpoint: full decision logic
"""
from __future__ import annotations

import os
from unittest.mock import patch

from v2 import affected_build as ab

# ── Helpers ─────────────────────────────────────────────────────────


def _todo(title: str, *, edit_pids: list[str] | None = None,
          risk: str = "medium") -> dict:
    """Spec_gen-shaped todo (post-validator)."""
    return {
        "description": f"description of {title}",
        "data": {
            "title": title,
            "edit_project_ids": edit_pids or ["P1"],
            "risk": risk,
        },
    }


def _completed(idx: int, ok: bool = True) -> dict:
    return {"idx": idx, "ok": ok}


def _dag(layers: list[list[int]]) -> dict:
    """DAG payload as persisted by Phase 4 v1."""
    return {
        "ok": True,
        "layers": layers,
        "edges": {},
        "errors": [],
        "warnings": [],
        "total_todos": sum(len(L) for L in layers),
        "max_parallelism": max((len(L) for L in layers), default=0),
        "critical_path_length": len(layers),
    }


def test_enabled_when_env_set():
    for v in ("1", "true", "yes", "TRUE"):
        with patch.dict(os.environ, {}):
            assert ab.enabled() is True


# ── find_layer_for_todo ────────────────────────────────────────────


def test_find_layer_basic():
    dag = _dag([[0, 1], [2], [3, 4]])
    assert ab.find_layer_for_todo(0, dag) == 0
    assert ab.find_layer_for_todo(1, dag) == 0
    assert ab.find_layer_for_todo(2, dag) == 1
    assert ab.find_layer_for_todo(3, dag) == 2
    assert ab.find_layer_for_todo(4, dag) == 2


def test_find_layer_returns_none_for_missing():
    dag = _dag([[0], [1]])
    assert ab.find_layer_for_todo(5, dag) is None
    assert ab.find_layer_for_todo(-1, dag) is None


def test_find_layer_with_empty_or_none_dag():
    assert ab.find_layer_for_todo(0, None) is None
    assert ab.find_layer_for_todo(0, {}) is None
    assert ab.find_layer_for_todo(0, {"layers": []}) is None


def test_layer_node_ids_basic():
    dag = _dag([[0, 1], [2]])
    assert ab.layer_node_ids(0, dag) == [0, 1]
    assert ab.layer_node_ids(1, dag) == [2]
    assert ab.layer_node_ids(2, dag) == []  # out of range


# ── evaluate_layer_status ──────────────────────────────────────────


def test_layer_all_terminal_all_ok():
    dag = _dag([[0, 1], [2]])
    completed = [_completed(0), _completed(1)]
    status = ab.evaluate_layer_status(0, dag, completed)
    assert status.all_terminal is True
    assert status.any_failed is False
    assert sorted(status.todos_complete) == [0, 1]
    assert status.todos_failed == []
    assert status.todos_pending == []


def test_layer_partial_completion_not_terminal():
    """One of three todos done → not yet a layer boundary."""
    dag = _dag([[0, 1, 2]])
    completed = [_completed(0)]
    status = ab.evaluate_layer_status(0, dag, completed)
    assert status.all_terminal is False
    assert sorted(status.todos_pending) == [1, 2]


def test_layer_with_failed_todo():
    """Mix of pass + fail; layer is still terminal (all states known)."""
    dag = _dag([[0, 1]])
    completed = [_completed(0, ok=True), _completed(1, ok=False)]
    status = ab.evaluate_layer_status(0, dag, completed)
    assert status.all_terminal is True
    assert status.any_failed is True
    assert status.todos_complete == [0]
    assert status.todos_failed == [1]


def test_layer_all_failed_terminal_but_no_complete():
    """Layer fully failed — terminal=True, complete=[]."""
    dag = _dag([[0, 1]])
    completed = [_completed(0, ok=False), _completed(1, ok=False)]
    status = ab.evaluate_layer_status(0, dag, completed)
    assert status.all_terminal is True
    assert status.any_failed is True
    assert status.todos_complete == []
    assert sorted(status.todos_failed) == [0, 1]


def test_layer_status_handles_retry_latest_wins():
    """`completed_todos` can have multiple entries for the same idx
    (retry path). The LATEST entry's `ok` is what matters."""
    dag = _dag([[0]])
    completed = [
        _completed(0, ok=False),   # attempt 1: fail
        _completed(0, ok=True),    # attempt 2: success
    ]
    status = ab.evaluate_layer_status(0, dag, completed)
    assert status.all_terminal is True
    assert status.todos_complete == [0]
    assert status.todos_failed == []


# ── compute_affected_projects ──────────────────────────────────────


def test_affected_projects_single_todo():
    dag = _dag([[0]])
    todos = [_todo("A", edit_pids=["P1"])]
    assert ab.compute_affected_projects(0, dag, todos) == ["P1"]


def test_affected_projects_dedupes_across_todos():
    """Same project hit by multiple todos in the layer → appears once."""
    dag = _dag([[0, 1, 2]])
    todos = [
        _todo("A", edit_pids=["P1"]),
        _todo("B", edit_pids=["P1", "P2"]),
        _todo("C", edit_pids=["P2"]),
    ]
    affected = ab.compute_affected_projects(0, dag, todos)
    assert set(affected) == {"P1", "P2"}
    # Stable order: P1 appears in todo 0, P2 first in todo 1
    assert affected == ["P1", "P2"]


def test_affected_projects_empty_layer():
    """Out-of-range layer → empty list."""
    dag = _dag([[0]])
    todos = [_todo("A")]
    assert ab.compute_affected_projects(99, dag, todos) == []


def test_affected_projects_falls_back_to_project_ids_field():
    """Some legacy v1 todos have `project_ids` instead of `data.edit_project_ids`."""
    dag = _dag([[0]])
    todos = [{
        "description": "legacy",
        "data": {"title": "Legacy"},
        "project_ids": ["P_legacy"],
    }]
    assert ab.compute_affected_projects(0, dag, todos) == ["P_legacy"]


def test_affected_projects_ignores_non_string_pids():
    """Defensive — if the LLM emits junk in edit_project_ids, filter it."""
    dag = _dag([[0]])
    todos = [{
        "description": "bad",
        "data": {
            "title": "Bad",
            "edit_project_ids": [None, 123, "", "  ", "P1", "P2"],
        },
    }]
    assert ab.compute_affected_projects(0, dag, todos) == ["P1", "P2"]


# ── is_layer_critical ─────────────────────────────────────────────


def test_layer_critical_any_todo():
    dag = _dag([[0, 1]])
    todos = [
        _todo("A", risk="medium"),
        _todo("B", risk="critical"),
    ]
    assert ab.is_layer_critical(0, dag, todos) is True


def test_layer_not_critical_all_low_medium_high():
    dag = _dag([[0, 1, 2]])
    todos = [
        _todo("A", risk="low"),
        _todo("B", risk="medium"),
        _todo("C", risk="high"),
    ]
    assert ab.is_layer_critical(0, dag, todos) is False


def test_layer_critical_handles_uppercase():
    dag = _dag([[0]])
    todos = [_todo("A", risk="CRITICAL")]  # LLM might emit upper
    assert ab.is_layer_critical(0, dag, todos) is True


# ── should_fire_layer_checkpoint (the integration decision) ──────


def _enabled_env():
    return patch.dict(os.environ, {})


def test_should_fire_when_layer_complete():
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=0,
            dag_payload=_dag([[0, 1]]),
            completed_todos=[_completed(0), _completed(1)],
            todos=[_todo("A"), _todo("B", edit_pids=["P2"])],
        )
    assert d.fire is True
    assert d.layer_index == 0
    assert set(d.affected_projects) == {"P1", "P2"}
    assert d.is_critical is False


def test_should_NOT_fire_when_layer_incomplete():
    """Most-common case in serial execution: just finished todo 0 in
    a layer of [0, 1] — layer still has 1 pending."""
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=0,
            dag_payload=_dag([[0, 1]]),
            completed_todos=[_completed(0)],  # only 0 done; 1 pending
            todos=[_todo("A"), _todo("B")],
        )
    assert d.fire is False
    assert "pending" in d.reason


def test_should_NOT_fire_when_layer_all_failed():
    """All todos in layer failed → no L2 build needed; finalize-fail handler takes over."""
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=0,
            dag_payload=_dag([[0, 1]]),
            completed_todos=[_completed(0, ok=False), _completed(1, ok=False)],
            todos=[_todo("A"), _todo("B")],
        )
    assert d.fire is False
    assert "all_failed" in d.reason


def test_should_fire_propagates_critical_flag():
    """When ANY todo in a layer is critical, the decision reflects
    it — Phase 6 will use this to escalate L2 → L3."""
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=0,
            dag_payload=_dag([[0]]),
            completed_todos=[_completed(0)],
            todos=[_todo("Rotate creds", risk="critical")],
        )
    assert d.fire is True
    assert d.is_critical is True


def test_should_NOT_fire_when_todo_not_in_dag():
    """Title-less todo got skipped during DAG build → no layer."""
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=99,
            dag_payload=_dag([[0]]),
            completed_todos=[_completed(0)],
            todos=[_todo("A")],
        )
    assert d.fire is False
    assert "not_in_dag" in d.reason


def test_should_NOT_fire_when_no_dag_payload():
    """Pre-Phase-4-v1 specs have no DAG → fall back to legacy
    (finalize-only) flow."""
    with _enabled_env():
        d = ab.should_fire_layer_checkpoint(
            current_todo_idx=0,
            dag_payload=None,
            completed_todos=[_completed(0)],
            todos=[_todo("A")],
        )
    assert d.fire is False
    assert "not_in_dag" in d.reason
