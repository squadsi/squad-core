"""Regression: finalize reconciles todo rows to their milestone-derived terminal
state (``v2/agents/todo_state_reconcile.reconcile_spec_todo_states``).

RED before the module exists (ImportError on collection) → GREEN after.

Grounded in prod spec_12542639ee554e9b: 5 milestones ``complete`` + real PRs, yet
the 5 todos were left non-terminal and the zombie sweep flipped them all to
``failed`` a day after the spec ``completed``. The reconcile brings each row to
milestone truth (real ``roll_up_todo_state``) so a shipped, completed spec no
longer reads all-failed — while never fabricating success for a todo that
shipped nothing.
"""
from __future__ import annotations

import v2.spec as _spec
from v2.agents.todo_state_reconcile import reconcile_spec_todo_states


def _install(monkeypatch, todos, milestones_by_todo):
    """Fake only the DB accessors; the REAL roll_up_todo_state runs on top of
    these fakes (it reads milestones via the same monkeypatched name)."""
    monkeypatch.setattr(_spec, "list_todos_for_spec", lambda sid: list(todos))
    monkeypatch.setattr(
        _spec, "list_milestones_for_todo",
        lambda tid: list(milestones_by_todo.get(tid, [])),
    )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        _spec, "update_todo",
        lambda tid, **kw: calls.append((tid, kw.get("state"))),
    )
    return calls


def test_pending_todo_with_complete_milestones_becomes_completed(monkeypatch):
    # The spec_12542639 shape: milestone shipped (complete + PR), todo stranded.
    todos = [{"id": "t1", "state": "pending"}]
    ms = {"t1": [{"status": "complete", "pr_url": "https://x/pull/1"}]}
    calls = _install(monkeypatch, todos, ms)
    n = reconcile_spec_todo_states("spec_x")
    assert calls == [("t1", "completed")]
    assert n == 1


def test_todo_with_a_failed_milestone_becomes_failed(monkeypatch):
    todos = [{"id": "t1", "state": "executing"}]
    ms = {"t1": [{"status": "complete"}, {"status": "failed"}]}
    calls = _install(monkeypatch, todos, ms)
    reconcile_spec_todo_states("spec_x")
    assert calls == [("t1", "failed")]


def test_all_cancelled_milestones_not_stamped_completed(monkeypatch):
    # roll_up_todo_state returns "completed" for all-cancelled/skipped todos,
    # but nothing shipped — the guard must leave the row untouched (no false win).
    todos = [{"id": "t1", "state": "pending"}]
    ms = {"t1": [{"status": "cancelled"}, {"status": "skipped"}]}
    calls = _install(monkeypatch, todos, ms)
    n = reconcile_spec_todo_states("spec_x")
    assert calls == []
    assert n == 0


def test_cancelled_todo_row_left_untouched(monkeypatch):
    todos = [{"id": "t1", "state": "cancelled"}]
    ms = {"t1": [{"status": "complete"}]}
    calls = _install(monkeypatch, todos, ms)
    reconcile_spec_todo_states("spec_x")
    assert calls == []


def test_already_terminal_todo_not_rewritten(monkeypatch):
    # new == cur → no redundant write.
    todos = [{"id": "t1", "state": "completed"}]
    ms = {"t1": [{"status": "complete"}]}
    calls = _install(monkeypatch, todos, ms)
    reconcile_spec_todo_states("spec_x")
    assert calls == []


def test_still_executing_milestone_leaves_todo_untouched(monkeypatch):
    # A non-terminal milestone at finalize → non-terminal rollup → leave as-is
    # (don't fabricate a terminal; the sweep owns genuinely stuck work).
    todos = [{"id": "t1", "state": "executing"}]
    ms = {"t1": [{"status": "complete"}, {"status": "executing"}]}
    calls = _install(monkeypatch, todos, ms)
    reconcile_spec_todo_states("spec_x")
    assert calls == []
