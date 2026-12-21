"""Velocity monitor wiring (cost/velocity_wiring.py).

Verifies the sync→async alert bridge and the kill state-flip, with the
async-send and DB/cancellation deps mocked so no loop, WA, or Postgres is
touched. The detector/tracker have their own suites; this pins the glue.
"""
from __future__ import annotations

import importlib
import sys
import types

from cost import velocity_wiring as W
from cost.velocity import VelocitySnapshot, VelocityVerdict


def _verdict(kind="runaway"):
    return VelocityVerdict(
        verdict=kind,
        reason="This task is making an unusually high number of requests.",
        snapshot=VelocitySnapshot("spec_demo", 130, 130, 40),
        metric="calls_in_window", observed=130.0, threshold=120.0,
    )


def test_alert_no_ops_phone_logs_not_sends(monkeypatch, capsys):
    W._alert("spec_demo", _verdict())
    out = capsys.readouterr().out
    assert "ALERT" in out and "no ops phone" in out


def test_install_registers_callbacks(monkeypatch):
    from cost import velocity_tracker as VT
    importlib.reload(VT)
    W.install()
    # configure() should have set both callbacks on the tracker.
    assert VT._alert_fn is W._alert
    assert VT._kill_fn is W._kill


def test_operator_command_non_kill_is_passthrough(monkeypatch):
    # Not a KILL message → None (flows to normal routing).
    assert W.handle_operator_command("905000000000", "fix the login bug") is None


def test_operator_command_kill_from_non_ops_is_passthrough(monkeypatch):
    # A customer literally typing "kill ..." must NOT be treated as a command.
    assert W.handle_operator_command("999999999999", "kill spec_abc") is None


def test_kill_executes_state_flip(monkeypatch):
    # Mock db.get_cursor + cascade so _kill performs the flip without PG.
    calls = {"sql": [], "cascade": None}

    class _FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): calls["sql"].append((sql, params))

    fake_db = types.ModuleType("db")
    fake_db.get_cursor = lambda: _FakeCur()
    monkeypatch.setitem(sys.modules, "db", fake_db)

    fake_canc = types.ModuleType("v2.cancellation")
    fake_canc.cascade_cancel_to_milestones = (
        lambda spec_id, *, reason="": calls.__setitem__("cascade", (spec_id, reason))
    )
    monkeypatch.setitem(sys.modules, "v2.cancellation", fake_canc)

    # _kill spawns a daemon thread — run synchronously by patching Thread.
    import threading
    real_thread = threading.Thread
    monkeypatch.setattr(
        threading, "Thread",
        lambda target, daemon=None: types.SimpleNamespace(start=target),
    )
    try:
        W._kill("spec_demo", "velocity_exceeded:calls_in_window=130/120")
    finally:
        monkeypatch.setattr(threading, "Thread", real_thread)

    assert any("UPDATE v2_sessions" in s for s, _ in calls["sql"])
    assert any("state = 'cancelled'" in s for s, _ in calls["sql"])
    assert calls["cascade"][0] == "spec_demo"
    assert "velocity_exceeded" in calls["cascade"][1]
