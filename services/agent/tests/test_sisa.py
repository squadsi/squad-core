"""test_sisa — the SISA orchestrator's flag gate + no-op-when-off contract.

SISA's dossier-only lane must be completely inert unless sisa is shadow/on
(the kill switch), and run_sisa_cycle must never act (never mark a cooldown /
never call the ledger) when off.
"""
from v2.sisa import (
    maybe_dispatch_execute,
    run_sisa_cycle,
    sisa_enabled,
    sisa_execute_enabled,
    sisa_mode,
)


def test_cycle_is_a_pure_noop_when_off(monkeypatch):
    out = run_sisa_cycle()
    assert out["mode"] == "off"
    assert out["acted"] is False
    assert out["target"] is None


def test_execute_lane_off_by_default(monkeypatch):
    assert sisa_execute_enabled() is False


def test_dispatch_is_noop_when_execute_off(monkeypatch):
    out = maybe_dispatch_execute(
        {"owner": "planner", "cause": "planner_blocked"}, "brief", "2026-08-12")
    assert out["dispatched"] is False
    assert out["reason"] == "execute_off_or_no_target"
