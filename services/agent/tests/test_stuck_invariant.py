"""Pillar E: the stuck-sessions invariant.

For every non-terminal session, ONE of must be true:
  1. Recently active (updated_at within 2 min)
  2. Intentionally parked (state in awaiting_approval / pending_approval / ...)
  3. In motion (milestone heartbeat fresh)
  4. Operator-visible (returned by list_stuck_sessions)

The invariant test is what makes #4 the "catch-all" — any session
fitting none of #1-#3 MUST appear in #4 so an operator can see it.

This file covers the pure shape (no DB). The full integration test
that hits real Postgres lives in tests/integration/ and is gated
behind `pytest -m integration`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from v2.stuck_invariant import (
    _PARKED_STATES,
    _TERMINAL_STATES,
    SUSPECT_AFTER_SECONDS,
    StuckSession,
    _classify,
    invariant_holds,
    list_stuck_sessions,
)


def test_terminal_states_complete_set() -> None:
    """The invariant must skip terminal states — they're the customer-
    visible end-of-life signal."""
    assert "completed" in _TERMINAL_STATES
    assert "expired" in _TERMINAL_STATES
    assert "failed" in _TERMINAL_STATES
    assert "cancelled" in _TERMINAL_STATES


def test_parked_states_include_awaiting_approval() -> None:
    """The new approval-gate state is intentionally indefinite — must
    be in the parked set so the invariant doesn't flag it stuck."""
    assert "awaiting_approval" in _PARKED_STATES
    # Legacy customer-reply gates also parked.
    assert "spec_pending_approval" in _PARKED_STATES
    assert "spec_awaiting_preview_approval" in _PARKED_STATES


def test_suspect_threshold_longer_than_heartbeat_interval() -> None:
    """If SUSPECT_AFTER_SECONDS <= HEARTBEAT_INTERVAL_S we'd false-
    positive every healthy session right after a heartbeat tick."""
    from v2.heartbeat import HEARTBEAT_INTERVAL_S
    assert SUSPECT_AFTER_SECONDS > HEARTBEAT_INTERVAL_S * 2


def test_classify_recognizes_executing_stall() -> None:
    """The classifier produces operator-actionable labels — most
    important is recognizing the "executor crashed mid-execute"
    case (Stuck #1 before Pillar A landed)."""
    label = _classify("spec_executing_parallel", 700)
    assert "executor" in label.lower()


def test_classify_recognizes_spec_generating_stall() -> None:
    label = _classify("spec_generating", 1200)
    assert "spec generator" in label.lower()


def test_classify_recognizes_analyzing_stall() -> None:
    label = _classify("analyzing", 600)
    assert "background task" in label.lower()


def test_list_stuck_returns_empty_on_clean_db() -> None:
    """When no sessions are stuck, the list is empty — used by the
    nightly assertion in integration tests."""
    fake_cur = MagicMock()
    fake_cur.__enter__ = lambda s: s
    fake_cur.__exit__ = lambda s, *a: False
    fake_cur.execute = MagicMock()
    fake_cur.fetchall = MagicMock(return_value=[])
    fake_db = MagicMock()
    fake_db.get_cursor = MagicMock(return_value=fake_cur)
    import sys
    sys.modules["db"] = fake_db
    try:
        out = list_stuck_sessions()
        assert out == []
    finally:
        del sys.modules["db"]


def test_invariant_holds_when_empty() -> None:
    fake_cur = MagicMock()
    fake_cur.__enter__ = lambda s: s
    fake_cur.__exit__ = lambda s, *a: False
    fake_cur.execute = MagicMock()
    fake_cur.fetchall = MagicMock(return_value=[])
    fake_db = MagicMock()
    fake_db.get_cursor = MagicMock(return_value=fake_cur)
    import sys
    sys.modules["db"] = fake_db
    try:
        ok, stuck = invariant_holds()
        assert ok is True
        assert stuck == []
    finally:
        del sys.modules["db"]


def test_invariant_breaks_when_stuck_session_found() -> None:
    """If the scan returns a row, the invariant must fail (so the
    nightly test red-flags it for the operator)."""
    now = datetime.now(timezone.utc)
    stale = now - timedelta(seconds=600)
    fake_cur = MagicMock()
    fake_cur.__enter__ = lambda s: s
    fake_cur.__exit__ = lambda s, *a: False
    fake_cur.execute = MagicMock()
    fake_cur.fetchall = MagicMock(return_value=[
        {
            "session_id": "sid_stuck",
            "tenant_id":  "t_x",
            "state":      "spec_executing_parallel",
            "updated_at": stale,
            "spec_id":    "spec_x",
        }
    ])
    fake_db = MagicMock()
    fake_db.get_cursor = MagicMock(return_value=fake_cur)
    import sys
    sys.modules["db"] = fake_db
    try:
        ok, stuck = invariant_holds()
        assert ok is False
        assert len(stuck) == 1
        assert stuck[0].session_id == "sid_stuck"
        assert stuck[0].age_seconds >= 590
        assert "executor" in stuck[0].reason.lower()
    finally:
        del sys.modules["db"]


def test_stuck_session_age_calculated_correctly() -> None:
    """Age in seconds must match the time-since-updated_at, not
    some other timestamp."""
    now = datetime.now(timezone.utc)
    fake_cur = MagicMock()
    fake_cur.__enter__ = lambda s: s
    fake_cur.__exit__ = lambda s, *a: False
    fake_cur.execute = MagicMock()
    fake_cur.fetchall = MagicMock(return_value=[
        {
            "session_id": "sid",
            "tenant_id":  "t",
            "state":      "spec_executing_parallel",
            "updated_at": now - timedelta(minutes=15),
            "spec_id":    "spec",
        }
    ])
    fake_db = MagicMock()
    fake_db.get_cursor = MagicMock(return_value=fake_cur)
    import sys
    sys.modules["db"] = fake_db
    try:
        stuck = list_stuck_sessions()
        assert len(stuck) == 1
        # 15 min = 900s, allow small drift for the wall clock.
        assert 870 < stuck[0].age_seconds < 1000
    finally:
        del sys.modules["db"]
