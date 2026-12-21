"""Tests for the cancel guard in update_milestone_status.

Regression: a customer cancelled a spec mid-run (2026-05-20); the
executor finished anyway and flipped the milestone `cancelled →
complete`, so finalize opened a PR for a cancelled spec. The guard
refuses to move a cancelled milestone to any non-cancelled state
except `planning` (the revise/reopen flow).
"""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from v2 import spec as _spec


class _RecordingCursor:
    """Stub cursor that records whether an UPDATE was executed."""
    executed = False

    def execute(self, sql, params=None):
        type(self).executed = True
        self._sql = sql

    def fetchone(self):
        return {"id": "ms_x", "status": "complete"}


@contextmanager
def _fake_cursor():
    yield _RecordingCursor()


def _run(prev_status: str, new_status: str):
    """Call update_milestone_status with get_milestone mocked to a
    milestone in `prev_status`. Returns (result, update_ran)."""
    _RecordingCursor.executed = False
    prev = {"id": "ms_x", "status": prev_status, "data": {}}
    with patch.object(_spec, "get_milestone", return_value=prev), \
         patch.object(_spec.db, "get_cursor", _fake_cursor):
        result = _spec.update_milestone_status("ms_x", new_status)
    return result, _RecordingCursor.executed


# ── The bug: cancelled → complete must be refused ────────────────────────

def test_cancelled_to_complete_is_refused():
    result, update_ran = _run("cancelled", "complete")
    assert update_ran is False, "no DB UPDATE — the cancel must stand"
    assert result["status"] == "cancelled", "milestone stays cancelled"


def test_cancelled_to_executing_is_refused():
    # A stale worker re-claiming a cancelled milestone.
    _result, update_ran = _run("cancelled", "executing")
    assert update_ran is False


def test_cancelled_to_failed_is_refused():
    _result, update_ran = _run("cancelled", "failed")
    assert update_ran is False


# ── Allowed transitions ──────────────────────────────────────────────────

def test_cancelled_to_planning_is_allowed():
    # The revise/reopen flow legitimately resets milestones to planning.
    _result, update_ran = _run("cancelled", "planning")
    assert update_ran is True


def test_cancelled_to_cancelled_is_allowed():
    # Idempotent re-cancel — harmless.
    _result, update_ran = _run("cancelled", "cancelled")
    assert update_ran is True


def test_normal_executing_to_complete_is_allowed():
    # The guard must not touch non-cancelled milestones.
    _result, update_ran = _run("executing", "complete")
    assert update_ran is True


def test_planning_to_executing_is_allowed():
    _result, update_ran = _run("planning", "executing")
    assert update_ran is True
