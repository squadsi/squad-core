"""test_dag_parallel — Phase 4 v2 cross-project parallel driver.

Verdict under test: serial WITHIN a project (shared workspace),
parallel ACROSS projects, DAG layers run in order so dependencies hold.

These tests run with the parallel driver's internals directly — the
dag-parallel-enabled flag only gates whether the serial entrypoint
delegates here, so the flag itself is checked separately.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from v2.orchestration import spec_pipeline_v2 as P

# ── _project_chains_in_layer — the union-find partition ──────────────

def _patch_todos(monkeypatch, todos: dict) -> None:
    monkeypatch.setattr(P, "_get_todo", lambda tid: todos.get(tid))


def test_chains_different_projects_split(monkeypatch):
    _patch_todos(monkeypatch, {
        "t0": {"project_ids": ["X"]}, "t1": {"project_ids": ["Y"]}})
    chains = P._project_chains_in_layer({"todo_ids": ["t0", "t1"]}, [0, 1])
    assert chains == [[0], [1]]  # different projects → parallel chains


def test_chains_same_project_merge(monkeypatch):
    _patch_todos(monkeypatch, {
        "t0": {"project_ids": ["X"]}, "t1": {"project_ids": ["X"]}})
    chains = P._project_chains_in_layer({"todo_ids": ["t0", "t1"]}, [0, 1])
    assert chains == [[0, 1]]  # same project → one serial chain


def test_chains_mixed(monkeypatch):
    # t0,t2 on X (serial together); t1 on Y (parallel).
    _patch_todos(monkeypatch, {
        "t0": {"project_ids": ["X"]},
        "t1": {"project_ids": ["Y"]},
        "t2": {"project_ids": ["X"]}})
    chains = P._project_chains_in_layer(
        {"todo_ids": ["t0", "t1", "t2"]}, [0, 1, 2])
    assert [0, 2] in chains and [1] in chains and len(chains) == 2


def test_chains_bridging_todo_merges_all(monkeypatch):
    # A multi-project todo bridges X and Y → everything one chain.
    _patch_todos(monkeypatch, {
        "t0": {"project_ids": ["X"]},
        "t1": {"project_ids": ["X", "Y"]},
        "t2": {"project_ids": ["Y"]}})
    chains = P._project_chains_in_layer(
        {"todo_ids": ["t0", "t1", "t2"]}, [0, 1, 2])
    assert chains == [[0, 1, 2]]


# ── _run_dag_parallel_v2 — end-to-end concurrency behavior ───────────

async def _async_noop(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_parallel_driver_concurrency_and_layer_order(monkeypatch):
    """Layer 0 = t0(X), t1(Y), t2(X); Layer 1 = t3(X).

    Expect: t0‖t1 (different projects overlap); t2 after t0 (same
    project X, serial); t3 after the whole of layer 0 (layer order);
    finalize last.
    """
    todos = {
        "t0": {"id": "t0", "project_ids": ["X"], "description": "d0"},
        "t1": {"id": "t1", "project_ids": ["Y"], "description": "d1"},
        "t2": {"id": "t2", "project_ids": ["X"], "description": "d2"},
        "t3": {"id": "t3", "project_ids": ["X"], "description": "d3"},
    }
    timeline: list[tuple[str, int, float]] = []

    monkeypatch.setattr(P, "_get_todo", lambda tid: todos.get(tid))
    monkeypatch.setattr(P, "_safe_send", _async_noop)
    monkeypatch.setattr(P, "_format_todo_preview_message", lambda *a, **k: "")
    monkeypatch.setattr(P, "_resolve_spec_id_for_pool", lambda *a, **k: "spec-1")
    monkeypatch.setattr(P._ws_pool, "is_enabled", lambda: False)
    monkeypatch.setattr(P._sp, "_load_projects_json", lambda *a, **k: {})

    import v2.heartbeat as HB
    monkeypatch.setattr(HB, "try_acquire_session_kickoff", lambda sid: True)
    monkeypatch.setattr(HB, "release_session_kickoff", lambda sid: None)

    import v2.cancellation as CX
    monkeypatch.setattr(CX, "check_cancelled", lambda *a, **k: None)

    import v2.spec as VS
    monkeypatch.setattr(
        VS, "list_milestones_for_todo",
        lambda tid: [{"id": "m_" + tid, "status": "planning",
                      "project_id": todos[tid]["project_ids"][0]}])

    async def _fake_finalize(**_k):
        timeline.append(("finalize", -1, time.monotonic()))
    monkeypatch.setattr(P, "_finalize_per_todo_pipeline_v2", _fake_finalize)

    async def _fake_pipeline(*, todo, todo_idx, **_k):
        timeline.append(("start", todo_idx, time.monotonic()))
        await asyncio.sleep(0.2)
        timeline.append(("end", todo_idx, time.monotonic()))
        return {
            "todo_id": todo["id"], "ok": True,
            "milestones": [{"project_id": todo["project_ids"][0],
                            "ok": True, "branch": "b-" + todo["id"]}],
        }
    monkeypatch.setattr(P, "_run_one_todo_full_pipeline_v2", _fake_pipeline)

    def _fake_persist(sid, v2d, session=None):
        if session is not None:
            session.setdefault("data", {})["todo_pipeline_v2"] = v2d
    monkeypatch.setattr(P, "_v2_persist", _fake_persist)

    session = {"id": "sess-1", "phone": "p", "data": {"todo_pipeline_v2": {
        "todo_ids": ["t0", "t1", "t2", "t3"], "total": 4,
        "branches_per_project": [], "last_touch_per_project": [],
        "completed_todos": [],
    }}}

    await P._run_dag_parallel_v2(
        session=session, spec={"id": "spec-1"}, wa_send=None,
        layers=[[0, 1, 2], [3]],
    )

    starts = {idx: t for ev, idx, t in timeline if ev == "start"}
    ends = {idx: t for ev, idx, t in timeline if ev == "end"}

    assert set(starts) == {0, 1, 2, 3}, "every todo ran"
    # t0 and t1 — different projects — overlap.
    assert starts[1] < ends[0] and starts[0] < ends[1]
    # t0 and t2 — same project X — serial (t2 starts only after t0 ends).
    assert starts[2] >= ends[0]
    # Layer order: t3 (layer 1) starts only after ALL of layer 0 ended.
    assert starts[3] >= max(ends[0], ends[1], ends[2])
    # Finalize runs once, last.
    assert timeline[-1][0] == "finalize"
    # All four todos recorded in v2 state.
    assert len(session["data"]["todo_pipeline_v2"]["completed_todos"]) == 4


@pytest.mark.asyncio
async def test_parallel_driver_one_chain_fails_other_succeeds(monkeypatch):
    """A failing project-chain must not abort its sibling — state
    isolation. t0(X) fails every attempt; t1(Y) succeeds."""
    todos = {
        "t0": {"id": "t0", "project_ids": ["X"], "description": "d0"},
        "t1": {"id": "t1", "project_ids": ["Y"], "description": "d1"},
    }
    monkeypatch.setattr(P, "_get_todo", lambda tid: todos.get(tid))
    monkeypatch.setattr(P, "_safe_send", _async_noop)
    monkeypatch.setattr(P, "_format_todo_preview_message", lambda *a, **k: "")
    monkeypatch.setattr(P, "_resolve_spec_id_for_pool", lambda *a, **k: "spec-1")
    monkeypatch.setattr(P._ws_pool, "is_enabled", lambda: False)
    monkeypatch.setattr(P._sp, "_load_projects_json", lambda *a, **k: {})
    monkeypatch.setenv("SQ_MAX_ATTEMPTS_PER_TODO", "2")

    import v2.heartbeat as HB
    monkeypatch.setattr(HB, "try_acquire_session_kickoff", lambda sid: True)
    monkeypatch.setattr(HB, "release_session_kickoff", lambda sid: None)
    import v2.cancellation as CX
    monkeypatch.setattr(CX, "check_cancelled", lambda *a, **k: None)
    import v2.spec as VS
    monkeypatch.setattr(
        VS, "list_milestones_for_todo",
        lambda tid: [{"id": "m_" + tid, "status": "planning",
                      "project_id": todos[tid]["project_ids"][0]}])
    monkeypatch.setattr(VS, "update_milestone_status", lambda *a, **k: None)

    async def _fake_finalize(**_k):
        return None
    monkeypatch.setattr(P, "_finalize_per_todo_pipeline_v2", _fake_finalize)

    async def _fake_pipeline(*, todo, todo_idx, **_k):
        await asyncio.sleep(0.02)
        ok = todo["id"] != "t0"
        return {
            "todo_id": todo["id"], "ok": ok,
            "error": "" if ok else "boom",
            "milestones": [{"project_id": todo["project_ids"][0],
                            "ok": ok, "branch": "b-" + todo["id"]}],
        }
    monkeypatch.setattr(P, "_run_one_todo_full_pipeline_v2", _fake_pipeline)

    def _fake_persist(sid, v2d, session=None):
        if session is not None:
            session.setdefault("data", {})["todo_pipeline_v2"] = v2d
    monkeypatch.setattr(P, "_v2_persist", _fake_persist)

    session = {"id": "sess-2", "phone": "p", "data": {"todo_pipeline_v2": {
        "todo_ids": ["t0", "t1"], "total": 2,
        "branches_per_project": [], "last_touch_per_project": [],
        "completed_todos": [],
    }}}

    await P._run_dag_parallel_v2(
        session=session, spec={"id": "spec-1"}, wa_send=None,
        layers=[[0, 1]],
    )

    completed = session["data"]["todo_pipeline_v2"]["completed_todos"]
    by_id = {c["todo_id"]: c for c in completed}
    assert len(completed) == 2, "both chains recorded a result"
    assert by_id["t1"]["ok"] is True, "the healthy chain still succeeded"
    assert by_id["t0"]["ok"] is False, "the failing chain failed cleanly"
    assert by_id["t0"]["attempt_no"] == 2, "failing todo exhausted retries"
