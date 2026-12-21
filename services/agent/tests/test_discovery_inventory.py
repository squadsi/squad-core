"""test_discovery_inventory — current-state component inventory (Step 1).

Discovery now emits, per piece of the requested feature, a current-
state verdict (missing/partial/broken/complete). This is the input
that lets the spec generator diff desired-vs-current instead of
treating everything as a from-scratch build.
"""
from __future__ import annotations

import json

from v2.agents.discovery.report_parser import parse_discovery_report


def test_inventory_parsed_from_report_json():
    raw = json.dumps({
        "summary": "opt-in step",
        "component_inventory": [
            {"component": "Opt-In Basic endpoint", "status": "partial",
             "evidence": ["p1/repo/FunnelsController.cs"],
             "notes": "creates Lead but no Rate"},
            {"component": "Opt-In Advanced form", "status": "broken",
             "evidence": ["p2/repo/opt-in-pane.component.ts"]},
            {"component": "Automation hook", "status": "complete"},
            {"component": "Booking redirect", "status": "missing"},
        ],
    })
    rep = parse_discovery_report(raw)
    inv = {c.component: c for c in rep.component_inventory}
    assert len(inv) == 4
    assert inv["Opt-In Basic endpoint"].status == "partial"
    assert inv["Opt-In Basic endpoint"].evidence == ["p1/repo/FunnelsController.cs"]
    assert inv["Opt-In Basic endpoint"].notes == "creates Lead but no Rate"
    assert inv["Opt-In Advanced form"].status == "broken"
    assert inv["Automation hook"].status == "complete"
    assert inv["Booking redirect"].status == "missing"


def test_inventory_invalid_status_normalized_to_missing():
    rep = parse_discovery_report(json.dumps({
        "summary": "x",
        "component_inventory": [{"component": "thing", "status": "kinda-there"}],
    }))
    assert rep.component_inventory[0].status == "missing"


def test_inventory_item_without_component_dropped():
    rep = parse_discovery_report(json.dumps({
        "summary": "x",
        "component_inventory": [
            {"status": "partial", "notes": "no component name"},
            {"component": "real one", "status": "partial"},
        ],
    }))
    assert len(rep.component_inventory) == 1
    assert rep.component_inventory[0].component == "real one"


def test_inventory_absent_yields_empty_list():
    rep = parse_discovery_report(json.dumps({"summary": "no inventory key"}))
    assert rep.component_inventory == []


def test_inventory_bad_evidence_type_tolerated():
    rep = parse_discovery_report(json.dumps({
        "summary": "x",
        "component_inventory": [
            {"component": "thing", "status": "partial", "evidence": "not-a-list"},
        ],
    }))
    assert rep.component_inventory[0].evidence == []
