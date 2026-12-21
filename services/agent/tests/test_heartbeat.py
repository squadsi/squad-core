"""Tests for v2.heartbeat — container fingerprint + claim helper.

The DB-touching paths (`_bump_heartbeats`, `claim_milestone`) are
covered by the recovery_agent integration test; this file covers the
pure pieces.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from v2 import heartbeat


def test_container_fingerprint_stable_within_process() -> None:
    """The fingerprint is generated once at import time and never
    changes within the same Python process — every claim from this
    container shares the same identity."""
    a = heartbeat.container_fingerprint()
    b = heartbeat.container_fingerprint()
    assert a == b
    assert a.startswith("ct_") or a == heartbeat.CONTAINER_FINGERPRINT


def test_fingerprint_env_override() -> None:
    """Operator can pin the fingerprint via env var for log correlation."""
    # _resolve_fingerprint is called at import; verify the resolver itself
    # honors the env var when given a fresh call.
    with patch.dict("os.environ", {"SQ_CONTAINER_FINGERPRINT": "operator-pinned"}):
        assert heartbeat._resolve_fingerprint() == "operator-pinned"


def test_fingerprint_default_when_env_empty() -> None:
    """Empty env var → auto-generated UUID-based fingerprint."""
    with patch.dict("os.environ", {"SQ_CONTAINER_FINGERPRINT": ""}):
        fp = heartbeat._resolve_fingerprint()
        assert fp.startswith("ct_")
        assert len(fp) > 5


def test_stranded_after_s_default() -> None:
    """The "definitely dead" threshold must be > heartbeat interval × 3
    so a brief task hiccup doesn't false-positive into recovery."""
    assert heartbeat.STRANDED_AFTER_S >= heartbeat.HEARTBEAT_INTERVAL_S * 3


def test_kickoff_stale_after_s_longer_than_heartbeat() -> None:
    """The session-level kickoff lock TTL (047) must be much longer than
    the heartbeat interval — otherwise a live holder's lock would expire
    between heartbeats and a sibling container could steal mid-execution.
    """
    assert heartbeat.KICKOFF_STALE_AFTER_S >= heartbeat.HEARTBEAT_INTERVAL_S * 20


def test_try_acquire_session_kickoff_dedups_when_lock_held() -> None:
    """Two containers race on the same session: first wins, second sees
    the live claim and is suppressed. This is the 2026-05-17 SCORM
    incident's permanent fix — without it, both containers run
    `_kickoff_todo_v2` and post conflicting outcomes to the customer.
    """
    import types
    from contextlib import contextmanager
    from unittest.mock import patch

    # In-memory "DB" backing the stub cursor: one v2_sessions row.
    state = {"kickoff_lock": None, "kickoff_locked_at": None, "exists": True}

    class _StubCursor:
        def __init__(self):
            self._row = None
        def execute(self, sql: str, params=()):
            sql_l = sql.lower()
            if "update v2_sessions" in sql_l and "kickoff_lock = null" in sql_l:
                # Release path — 2 params (sid, fp). Match BEFORE the
                # claim branch because both contain "set kickoff_lock".
                _sid, fp = params
                if state["kickoff_lock"] == fp:
                    state["kickoff_lock"] = None
                self._row = None
            elif "update v2_sessions" in sql_l and "set kickoff_lock" in sql_l:
                # UPDATE...RETURNING claim: succeeds only if free or stale.
                fp, _sid, _ttl = params
                if state["kickoff_lock"] is None:
                    state["kickoff_lock"] = fp
                    self._row = {"kickoff_lock": fp}
                else:
                    self._row = None
            elif "select id, kickoff_lock" in sql_l:
                self._row = (
                    {"id": params[0], "kickoff_lock": state["kickoff_lock"]}
                    if state["exists"] else None
                )
            else:
                self._row = None
        def fetchone(self):
            return self._row

    @contextmanager
    def _cursor():
        yield _StubCursor()

    fake_db = types.ModuleType("db")
    fake_db.get_cursor = _cursor

    with patch.dict("sys.modules", {"db": fake_db}), \
         patch.object(heartbeat, "CONTAINER_FINGERPRINT", "ct_container_A"):
        # First container: lock is free → acquires.
        assert heartbeat.try_acquire_session_kickoff("sid-1") is True
        assert state["kickoff_lock"] == "ct_container_A"

    # Second container with a different fingerprint sees the live lock.
    with patch.dict("sys.modules", {"db": fake_db}), \
         patch.object(heartbeat, "CONTAINER_FINGERPRINT", "ct_container_B"):
        # Second container: lock held → suppressed.
        assert heartbeat.try_acquire_session_kickoff("sid-1") is False

    # Container A releases.
    with patch.dict("sys.modules", {"db": fake_db}), \
         patch.object(heartbeat, "CONTAINER_FINGERPRINT", "ct_container_A"):
        heartbeat.release_session_kickoff("sid-1")
        assert state["kickoff_lock"] is None

    # Now B can acquire fresh.
    with patch.dict("sys.modules", {"db": fake_db}), \
         patch.object(heartbeat, "CONTAINER_FINGERPRINT", "ct_container_B"):
        assert heartbeat.try_acquire_session_kickoff("sid-1") is True


def test_try_acquire_session_kickoff_fail_open_when_session_missing() -> None:
    """When the v2_sessions row doesn't exist (rare prod, common in
    tests with stub DBs), the helper fails-OPEN so the caller's own
    "missing v2 state" branch handles the error path. Without this,
    every test that stubs `db.get_cursor` would silently kill all
    kickoffs.
    """
    import types
    from contextlib import contextmanager
    from unittest.mock import patch

    class _StubCursor:
        def execute(self, *_a, **_kw): pass
        def fetchone(self): return None  # always: no rows

    @contextmanager
    def _cursor():
        yield _StubCursor()

    fake_db = types.ModuleType("db")
    fake_db.get_cursor = _cursor

    with patch.dict("sys.modules", {"db": fake_db}):
        assert heartbeat.try_acquire_session_kickoff("nonexistent-sid") is True


def test_heartbeat_loop_yields_on_cancel() -> None:
    """The heartbeat task must cooperatively cancel — no infinite loops
    that block container shutdown."""

    async def run():
        task = asyncio.create_task(heartbeat.heartbeat_loop())
        await asyncio.sleep(0.1)  # let it enter the sleep
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except asyncio.CancelledError:
            pass
        return task.cancelled() or task.done()

    assert asyncio.run(run())
