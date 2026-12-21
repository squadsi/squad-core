"""intent-fix F8 (2026-11-04): a successful re-run recomputes the spec status and clears
the stale "exhausted retries" error — v2/orchestration/status_recompute.py.

Live case spec_ede726955cc84dfb (todo re-run succeeded, spec stayed partial_success,
milestone kept data.last_error). Synthetic rows only — no DB.
"""
from __future__ import annotations

import asyncio

import pytest

from v2 import spec as v2spec
from v2.agents import todo_state_reconcile as tsr
from v2.orchestration import resumer
from v2.orchestration import status_recompute as sr


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    pass


def _rows(rerun_ok=True):
    spec = {"id": "spec_a", "state": "partial_success"}
    todos = [{"id": "t1", "state": "completed", "data": {}},
             {"id": "t2", "state": "failed", "data": {"last_error": "exhausted retries"}}]
    ms = {"t1": [{"id": "m1", "status": "complete", "data": {}}],
          "t2": [{"id": "m2", "status": "complete" if rerun_ok else "failed",
                  "data": {"last_error": "exhausted retries"}}]}
    return spec, todos, ms


def test_plan_after_successful_rerun():
    p = sr.plan_recompute(*_rows())
    assert p["todos"] == [{"id": "t2", "from": "failed", "to": "completed"}]
    assert p["spec"] == {"from": "partial_success", "to": "completed_unverified",
                         "rollup": "completed"}
    assert p["milestones_cleared"] == [{"id": "m2", "todo_id": "t2",
                                        "last_error": "exhausted retries"}]
    assert p["todos_cleared"] == [{"id": "t2", "error": "exhausted retries"}]


def test_plan_rerun_still_failed_changes_nothing():
    p = sr.plan_recompute(*_rows(rerun_ok=False))
    assert p["spec"] is None and p["todos"] == [] and p["milestones_cleared"] == []


def test_partial_from_finalize_honesty_is_never_laundered():
    spec, todos, ms = _rows()
    todos[1] = {"id": "t2", "state": "completed", "data": {}}   # todos already all completed
    p = sr.plan_recompute(spec, todos, ms)
    assert p["spec"] is None and "set by finalize" in p["why_not"]


def test_never_downgrades_or_touches_running_specs():
    spec, todos, ms = _rows(rerun_ok=False)
    assert sr.plan_recompute({**spec, "state": "completed"}, todos, ms)["spec"] is None
    assert sr.plan_recompute({**spec, "state": "executing"}, todos, ms)["spec"] is None


def test_failed_spec_promoted_to_partial():
    spec = {"id": "s", "state": "failed"}
    todos = [{"id": "a", "state": "failed", "data": {}}, {"id": "b", "state": "failed", "data": {}}]
    ms = {"a": [{"id": "ma", "status": "complete", "data": {}}],
          "b": [{"id": "mb", "status": "failed", "data": {"last_error": "boom"}}]}
    p = sr.plan_recompute(spec, todos, ms)
    assert p["spec"]["to"] == "partial_success" and p["milestones_cleared"] == []


def test_same_rule_as_finalize_rollup():
    # the pure helpers ARE the rollup rule (roll_up_* delegate to them)
    assert v2spec.spec_state_from_todos([{"state": "completed"}, {"state": "failed"}]) == \
        "partial_success"
    assert v2spec.todo_state_from_milestones([{"status": "complete"}, {"status": "skipped"}]) == \
        "completed"
    assert tsr.derived_terminal_state({"id": "x", "state": "failed"},
                                      milestones=[{"status": "skipped"}]) is None


def test_roll_up_wrappers_still_read_the_db_helpers(monkeypatch):
    monkeypatch.setattr(v2spec, "list_milestones_for_todo", lambda tid: [{"status": "failed"}])
    monkeypatch.setattr(v2spec, "list_todos_for_spec", lambda sid: [{"state": "completed"}])
    assert v2spec.roll_up_todo_state("t") == "failed"
    assert v2spec.roll_up_spec_state("s") == "completed"
    assert tsr.derived_terminal_state({"id": "t", "state": "pending"}) == "failed"


def test_dry_run_writes_nothing(monkeypatch):
    monkeypatch.setattr(sr, "_apply", lambda *a: (_ for _ in ()).throw(AssertionError("wrote")))
    p = sr.recompute_after_rerun("spec_a", dry_run=True, loader=lambda s: _rows())
    assert p["dry_run"] is True and p["spec"]["to"] == "completed_unverified"
    assert sr.recompute_after_rerun("spec_a", dry_run=True, loader=lambda s: _rows())["spec"]


def test_apply_writes_todo_spec_and_clears_errors(monkeypatch):
    import db
    calls = {"todo": [], "spec": [], "sql": []}
    monkeypatch.setattr(v2spec, "update_todo", lambda tid, **k: calls["todo"].append((tid, k)))
    monkeypatch.setattr(v2spec, "update_spec", lambda sid, **k: calls["spec"].append((sid, k)))
    monkeypatch.setattr(db, "execute", lambda sql, params: calls["sql"].append((sql, params)))
    p = sr.recompute_after_rerun("spec_a", loader=lambda s: _rows())
    assert p["applied"] is True
    assert calls["todo"] == [("t2", {"state": "completed"})]
    assert calls["spec"] == [("spec_a", {"state": "completed_unverified"})]
    ms_sql = [s for s in calls["sql"] if s[0].startswith("UPDATE milestones")]
    assert ms_sql and "- 'last_error'" in ms_sql[0][0] and "status = 'complete'" in ms_sql[0][0]
    assert ms_sql[0][1][1] == "m2" and "exhausted retries" in ms_sql[0][1][0]


def test_after_rerun_only_on_success(monkeypatch):
    seen = []
    monkeypatch.setattr(sr, "recompute_after_rerun", lambda sid: seen.append(sid) or {})
    assert sr.after_rerun("s", {"ok": False}) is None and sr.after_rerun("s", None) is None
    sr.after_rerun("s", {"ok": True})
    assert seen == ["s"]


def test_never_raises(monkeypatch):
    def _boom(s):
        raise RuntimeError("db down")
    assert sr.recompute_after_rerun("spec_a", loader=_boom)["skipped"] == "error"


def test_resumer_seam_calls_recompute_after_successful_dispatch(monkeypatch):
    from v2.orchestration import spec_pipeline
    seen = []
    monkeypatch.setattr(resumer, "_try_spec_lock", lambda s: True)
    monkeypatch.setattr(resumer, "_release_spec_lock", lambda s: None)
    monkeypatch.setattr(resumer, "_clear_marker", lambda m: True)

    async def _resume(mid):
        return {"ok": True, "milestone_id": mid}
    monkeypatch.setattr(spec_pipeline, "resume_milestone", _resume)
    monkeypatch.setattr(sr, "recompute_after_rerun", lambda sid: seen.append(sid) or {})
    out = asyncio.run(resumer._dispatch_one({"milestone_id": "m2", "spec_id": "spec_a"}))
    assert out == "dispatched" and seen == ["spec_a"]
