"""Coverage check must ignore gaps in OUT-OF-SCOPE projects (spec_0e908e6f,
2026-07-13).

The panel-tickets request ("متابعة التذاكر من لوحة التحكم") was asked THREE
times "should I include the New-Panel / Student-Portal tickets UI too, or leave
for later?" — surfaces the customer never requested. Those components are
`missing` in projects NOT among discovery's affected_project_ids, yet the
coverage validator counted them as uncovered gaps and turned them into a
question the spec-generator is explicitly forbidden to ask.

Fix: the coverage check drops a gap when its project is KNOWN (explicit
`project_id`, else derived from the first evidence path) AND not among the
affected projects. Unknown-project gaps are KEPT (never hide a possibly-in-scope
drop — the Magic-Block under-coverage guard stays intact).
"""
from __future__ import annotations

from v2.validators.spec_contract import validate_spec_contract


def _codes(violations):
    return {v.code for v in violations}


def test_out_of_scope_gap_is_not_asked_about():
    """A missing component in a project the request never touched must NOT
    produce a coverage violation."""
    spec = {
        "todos": [{"id": "t1", "title": "panel ticket list"}],
        "coverage": [{"component": "Panel ticket list",
                      "addressed_by_todo_id": "t1"}],
    }
    inventory = [
        {"component": "Panel ticket list", "status": "partial",
         "project_id": "proj_panel",
         "evidence": ["proj_panel/Panel/src/x.ts"]},
        # out-of-scope: New-Panel is NOT in affected projects
        {"component": "New Panel tickets UI", "status": "missing",
         "project_id": "proj_newpanel", "evidence": []},
        {"component": "Student Portal tickets UI", "status": "missing",
         "project_id": "proj_studentportal", "evidence": []},
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory,
        affected_project_ids=["proj_panel", "proj_v1api"])
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in _codes(violations), (
        "out-of-scope New-Panel / Student-Portal gaps must not be counted "
        "as uncovered — the customer never requested those surfaces"
    )


def test_in_scope_uncovered_gap_STILL_fires():
    """Regression guard: an uncovered gap in an IN-SCOPE project must still be
    flagged (the Magic-Block under-coverage protection)."""
    spec = {"todos": [{"id": "t1", "title": "only the list"}], "coverage": []}
    inventory = [
        {"component": "ticket reply box", "status": "broken",
         "project_id": "proj_panel", "evidence": ["proj_panel/Panel/reply.ts"]},
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory,
        affected_project_ids=["proj_panel"])
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" in _codes(violations)


def test_project_derived_from_evidence_when_id_absent():
    """No explicit project_id → derive it from the first evidence path."""
    spec = {"todos": [{"id": "t1", "title": "x"}], "coverage": []}
    inventory = [
        {"component": "other-app widget", "status": "missing",
         "evidence": ["proj_other/OtherApp/w.ts"]},  # out of scope, from evidence
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory,
        affected_project_ids=["proj_panel"])
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in _codes(violations)


def test_unknown_project_gap_is_kept_safe():
    """A gap with NO project_id and NO evidence (unknown project) must be KEPT
    — we never hide a possibly-in-scope drop."""
    spec = {"todos": [{"id": "t1", "title": "x"}], "coverage": []}
    inventory = [
        {"component": "mystery gap", "status": "missing", "evidence": []},
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory,
        affected_project_ids=["proj_panel"])
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" in _codes(violations)


def test_no_affected_projects_keeps_all_gaps():
    """When discovery didn't decide scope (empty affected), fall back to the
    old behavior — count every gap (no scope info to filter on)."""
    spec = {"todos": [{"id": "t1", "title": "x"}], "coverage": []}
    inventory = [
        {"component": "some gap", "status": "broken",
         "project_id": "proj_whatever", "evidence": []},
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory, affected_project_ids=[])
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" in _codes(violations)
