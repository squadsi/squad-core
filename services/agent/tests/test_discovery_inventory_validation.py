"""P0: _validate_component_inventory — inventory verdicts must be grounded.

A hallucinated "complete"/"partial" verdict silently suppresses a spec_gen
todo (CURRENT_STATE_INVENTORY gap-diff), so the requested feature never gets
built. The validator WARNS on ungrounded evidence + unverified complete/partial
verdicts, but must NEVER hard-error (that would discard the whole discovery).
"""
from __future__ import annotations

from v2.agents.discovery.models import (
    ComponentInventoryItem,
    DiscoveryReport,
    DiscoverySessionState,
    WorkspaceProject,
)
from v2.agents.discovery.report_validator import validate_report


def _state(read_files) -> DiscoverySessionState:
    s = DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id="p1")],
    )
    s.read_files = set(read_files)
    return s


def _report(inventory) -> DiscoveryReport:
    return DiscoveryReport(summary="x", component_inventory=inventory)


def test_grounded_complete_verdict_no_warning():
    state = _state({"p1/app/coach.py"})
    report = _report([
        ComponentInventoryItem(
            component="CoachEndpoint", status="complete",
            evidence=["p1/app/coach.py"],
        ),
    ])
    res = validate_report(report, state)
    assert res.hard_errors == []          # never discards discovery
    assert not any("CoachEndpoint" in w for w in res.warnings)


def test_complete_without_grounded_evidence_warns_untrusted():
    state = _state({"p1/app/coach.py"})
    report = _report([
        ComponentInventoryItem(
            component="CoachPersistence", status="complete", evidence=[],
        ),
    ])
    res = validate_report(report, state)
    assert res.hard_errors == []
    assert any("CoachPersistence" in w and "untrusted" in w for w in res.warnings)


def test_ungrounded_evidence_path_warns():
    state = _state({"p1/app/coach.py"})
    report = _report([
        ComponentInventoryItem(
            component="CoachUI", status="partial",
            evidence=["p1/ghost/missing.py"],
        ),
    ])
    res = validate_report(report, state)
    assert res.hard_errors == []
    assert any("ghost/missing.py" in w and "ungrounded evidence" in w
               for w in res.warnings)


def test_missing_status_never_warns_on_absent_evidence():
    # "missing" → spec_gen CREATEs it; no evidence expected, so no noise.
    state = _state({"p1/app/coach.py"})
    report = _report([
        ComponentInventoryItem(component="CoachAnalytics", status="missing"),
    ])
    res = validate_report(report, state)
    assert res.hard_errors == []
    assert not any("CoachAnalytics" in w for w in res.warnings)
