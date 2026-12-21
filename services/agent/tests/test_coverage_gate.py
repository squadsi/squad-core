"""Hard coverage gate (2026-06-17, enforce mode).

The spec-gen model systematically under-covered discovered scope and every
backstop was toothless (shadow log-only / zero-todos-only / accept-any-ok-
regen), so under-covering specs shipped to customers (sid d68e14c9 dropped
4/5 affected projects; sid 137e5287 degraded 3 projects → 1 todo).

SpecOrchestrator._enforce_coverage_gate re-runs the contract validator after
the backstops and flips result.ok=False on any remaining block-severity
coverage violation, making the already-computed severity load-bearing.
"""
from __future__ import annotations

import pytest

from v2.orchestration.spec_orchestrator import SpecOrchestrator


def _orch() -> SpecOrchestrator:
    return SpecOrchestrator(lambda *a, **k: None)


def _disc(affected=None, inventory=None) -> dict:
    return {
        "discovery_affected_project_ids": affected or [],
        "discovery_component_inventory": inventory or [],
    }


def test_gate_blocks_dropped_affected_project():
    """Spec touches only p1; discovery said p1+p2 affected → gate blocks."""
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [{"description": "X", "edit_project_ids": ["p1"]}]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is False
    assert "scope" in out["error"].lower()
    assert parsed["error"].startswith("UNDER_COVERAGE:")


def test_gate_passes_full_coverage():
    """Every affected project covered → gate is a no-op, spec ships."""
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [
        {"description": "A", "edit_project_ids": ["p1"]},
        {"description": "B", "edit_project_ids": ["p2"]},
    ]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is True


def test_gate_does_not_mask_already_failed_spec():
    """If the spec already failed (e.g. binary-format error), the gate keeps
    the original error — it must not overwrite it."""
    orch = _orch()
    result = {"ok": False, "error": "contract validation failed — binary"}
    parsed = {"todos": []}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is False
    assert "binary" in out["error"]  # original error preserved


def test_gate_kill_switch(monkeypatch):
    """SQ_COVERAGE_GATE=off reverts to log-only (no block)."""
    monkeypatch.setenv("SQ_COVERAGE_GATE", "off")
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [{"description": "X", "edit_project_ids": ["p1"]}]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is True  # not blocked when gate is off


def test_gate_no_affected_no_block():
    """No discovery routing → nothing to enforce, gate is a no-op."""
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [{"description": "X", "edit_project_ids": ["p1"]}]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed, disc_data=_disc(), sid="sid_test",
    )
    assert out["ok"] is True


# ── framework levers control the LIVE gate (Phase 2 migration) ────────

def test_per_code_env_lever_flips_live_gate(monkeypatch):
    """SQ_GATE_<CODE>=shadow demotes a coverage code so the gate stops
    blocking on it — proves the gate now obeys the unified framework, not a
    hand-rolled severity filter."""
    monkeypatch.setenv("SQ_GATE_AFFECTED_PROJECT_DROPPED", "shadow")
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [{"description": "X", "edit_project_ids": ["p1"]}]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is True  # demoted to shadow → no longer blocks


def test_global_shadow_switch_disables_live_gate(monkeypatch):
    """SQ_GATE_MODE=shadow (panic switch) makes every code shadow → the gate
    never blocks."""
    monkeypatch.setenv("SQ_GATE_MODE", "shadow")
    orch = _orch()
    result = {"ok": True, "parsed": {}}
    parsed = {"todos": [{"description": "X", "edit_project_ids": ["p1"]}]}
    out = orch._enforce_coverage_gate(
        result=result, parsed=parsed,
        disc_data=_disc(affected=["p1", "p2"]), sid="sid_test",
    )
    assert out["ok"] is True
