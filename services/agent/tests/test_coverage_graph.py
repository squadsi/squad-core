"""System-owned inventory ids + coverage as an id graph (2026-09-15).

The coverage gate used to reconnect discovery's inventory to the spec through
strings written by two model calls — component names, todo titles, and todo ids
the pipeline slugifies after output — and the live spec prompt never showed the
inventory. Valid specs were rejected and a duplicated id could credit the wrong
todo. These tests pin the replacement: the system owns ids, the model picks
relationships through `todos[].covers`, legacy rows get unique-match
normalization that fails closed, and a genuinely missing item still blocks.
"""
from __future__ import annotations

import copy

import pytest

from v2.agents.spec_generator import _build_inventory_hint, _validate_spec_json
from v2.tool_schemas import SUBMIT_SPEC_TOOL, submit_spec_tool_for_inventory
from v2.validators import build_repair_feedback
from v2.validators.coverage_graph import (
    apply_covers_to_coverage,
    derive_coverage_rows,
    ensure_inventory_ids,
    norm_key,
    resolve_inventory_coverage,
    todo_covers,
)
from v2.validators.spec_contract import Violation, validate_spec_contract

pytestmark = pytest.mark.unit

TABLE = {"component": "sales_report_details_table", "status": "missing"}
EXPORT = {"component": "sales_report_excel_export", "status": "missing"}
FILTERS = {"component": "sales_report_date_filters", "status": "partial"}
DONE = {"component": "sales_report_total_card", "status": "complete"}
INV = [TABLE, EXPORT, FILTERS, DONE]   # ids: inv_001 … inv_004


def _todo(title, desc, covers=None, tid=None):
    t = {"title": title, "description": desc, "todo_type": "code_change",
         "edit_project_ids": ["p1"]}
    if covers is not None:
        t["covers"] = covers
    if tid is not None:
        t["id"] = tid
    return t


def _harden(todos, coverage=None, inventory=None):
    spec = {"intent": "Add the report table, export and filters.", "request_type": "work",
            "confidence": 0.9, "todos": todos, "coverage": coverage or []}
    ok, reason = _validate_spec_json(spec, {"p1"}, inventory=inventory)
    assert ok, reason
    return spec


def _uncovered(spec, inventory=INV, affected=("p1",)):
    viol = [v for v in validate_spec_contract(
        spec_parsed=spec, inventory=inventory, affected_project_ids=list(affected))
        if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    return list(viol[0].details["uncovered_components"]) if viol else []


# ── identity ─────────────────────────────────────────────────────────────

def test_inventory_ids_are_positional_stable_and_never_mutate_input():
    source = copy.deepcopy(INV)
    ensured = ensure_inventory_ids(source)
    assert [c["id"] for c in ensured] == ["inv_001", "inv_002", "inv_003", "inv_004"]
    assert source == INV, "input must not be mutated"
    assert ensure_inventory_ids(ensured) == ensured, "idempotent"


def test_valid_ids_are_kept_and_broken_ids_are_reassigned():
    kept = [dict(TABLE, id="inv_007"), dict(EXPORT, id="inv_002")]
    assert [c["id"] for c in ensure_inventory_ids(kept)] == ["inv_007", "inv_002"]
    duplicated = [dict(TABLE, id="inv_002"), dict(EXPORT, id="inv_002")]
    assert [c["id"] for c in ensure_inventory_ids(duplicated)] == ["inv_001", "inv_002"]
    partial = [dict(TABLE, id="inv_005"), dict(EXPORT)]
    assert [c["id"] for c in ensure_inventory_ids(partial)] == ["inv_001", "inv_002"]


def test_norm_key_ignores_case_separators_punctuation_any_script():
    assert norm_key("SalesReportDetailsTable") == norm_key("sales_report_details_table")
    assert norm_key("Add details table.") == norm_key("add details table")
    assert norm_key("جدول-التفاصيل") == "جدولالتفاصيل"
    assert norm_key("  ") == ""


def test_todo_covers_reads_top_level_then_data_and_dedupes():
    assert todo_covers({"covers": ["inv_001", " inv_001 ", "inv_002", 3]}) == ["inv_001", "inv_002"]
    assert todo_covers({"data": {"covers": ["inv_003"]}}) == ["inv_003"]
    assert todo_covers({"covers": "inv_001"}) == []


# ── graph mode ───────────────────────────────────────────────────────────

def test_graph_every_required_id_covered_ships_even_in_arabic():
    spec = _harden([
        _todo("إضافة جدول التفاصيل", "إضافة جدول تفاصيل الطلبات في صفحة التقرير", ["inv_001"]),
        _todo("إضافة التصدير والفلاتر", "زر تصدير Excel وفلاتر التاريخ", ["inv_002", "inv_003"]),
    ], inventory=INV)
    assert _uncovered(spec) == []
    res = resolve_inventory_coverage(gaps=[TABLE, EXPORT, FILTERS], todos=spec["todos"],
                                     coverage_entries=spec["coverage"], inventory=INV)
    assert res.detection_path == "covers_graph"
    assert [i.via for i in res.items] == ["covers"] * 3


def test_graph_genuine_miss_still_blocks():
    spec = _harden([_todo("Add details table", "Build the details table.", ["inv_001"])],
                   inventory=INV)
    assert _uncovered(spec) == ["sales_report_excel_export", "sales_report_date_filters"]


def test_graph_one_todo_may_cover_several_ids():
    spec = _harden([_todo("Complete the sales report page", "Table, export and filters.",
                          ["inv_001", "inv_002", "inv_003"])], inventory=INV)
    assert _uncovered(spec) == []


def test_graph_ignores_unknown_ids_and_model_written_rows():
    todos = [_todo("Report page", "Table, export, filters.", ["inv_001", "inv_002", "inv_003", "inv_999"])]
    bogus_rows = [{"component": "sales_report_details_table", "status": "missing",
                   "addressed_by_todo": "No such todo"}]
    spec = _harden(todos, coverage=bogus_rows, inventory=INV)
    assert _uncovered(spec) == []
    assert all(r.get("source") == "covers" for r in spec["coverage"]), "model rows replaced"
    res = resolve_inventory_coverage(gaps=[TABLE, EXPORT, FILTERS], todos=spec["todos"],
                                     coverage_entries=spec["coverage"], inventory=INV)
    assert res.unknown_cover_ids == ["inv_999"]


def test_graph_a_dropped_todo_takes_its_edges_with_it():
    spec = _harden([
        _todo("Add details table", "Build the details table.", ["inv_001", "inv_003"]),
        _todo("Add Excel export", "Build the Excel export.", ["inv_002"]),
    ], inventory=INV)
    assert _uncovered(spec) == []
    spec["todos"] = spec["todos"][:1]      # e.g. the drop tier removed the export todo
    assert _uncovered(spec) == ["sales_report_excel_export"]


def test_hardening_keeps_covers_and_raw_id_and_derives_rows():
    spec = _harden([_todo("Add details table", "Build the details table.", ["inv_001"], tid="T1")],
                   inventory=INV)
    todo = spec["todos"][0]
    assert todo["id"] == "t1"
    assert todo["covers"] == ["inv_001"] and todo["data"]["covers"] == ["inv_001"]
    assert todo["data"]["raw_id"] == "T1"
    assert spec["coverage"] == [{
        "inventory_id": "inv_001", "component": "sales_report_details_table",
        "status": "missing", "source": "covers", "covered_by_todo_ids": ["t1"],
        "addressed_by_todo_id": "t1",
    }]


def test_derive_and_apply_are_noops_without_covers():
    spec = {"todos": [{"title": "x"}], "coverage": [{"component": "c"}]}
    assert apply_covers_to_coverage(spec, INV) is False
    assert spec["coverage"] == [{"component": "c"}]
    assert derive_coverage_rows([], INV) == []


# ── legacy rows (no covers): normalization is a fallback that fails closed ──

T_TITLE = "Add details table to the sales report"


@pytest.mark.parametrize("todo_id, row_ref", [
    ("T1", {"addressed_by_todo_id": "T1"}),                      # id slugified after output
    ("details-table", {"addressed_by_todo_id": "details-table"}),
    (None, {"addressed_by_todo": T_TITLE + "."}),                # title punctuation
])
def test_legacy_reference_variants_resolve(todo_id, row_ref):
    spec = _harden([_todo(T_TITLE, "Build the details table.", tid=todo_id)],
                   coverage=[dict({"component": "sales_report_details_table", "status": "missing"}, **row_ref)])
    assert _uncovered(spec, inventory=[TABLE]) == []


def test_legacy_component_case_variant_resolves():
    spec = _harden([_todo(T_TITLE, "Build the details table.")],
                   coverage=[{"component": "SalesReportDetailsTable", "status": "missing",
                              "addressed_by_todo": T_TITLE}])
    assert _uncovered(spec, inventory=[TABLE]) == []


def test_legacy_duplicate_model_ids_fail_closed():
    spec = _harden([
        _todo(T_TITLE, "Build the details table.", tid="report"),
        _todo("Add Excel export", "Build the export.", tid="report"),
    ], coverage=[
        {"component": "sales_report_details_table", "status": "missing", "addressed_by_todo_id": "report"},
        {"component": "sales_report_excel_export", "status": "missing", "addressed_by_todo_id": "report"},
    ])
    uncovered = _uncovered(spec, inventory=[TABLE, EXPORT])
    assert len(uncovered) == 2 and all("is ambiguous" in u for u in uncovered)


def test_legacy_genuine_miss_still_blocks():
    spec = _harden([_todo(T_TITLE, "Build the details table.")],
                   coverage=[{"component": "sales_report_details_table", "status": "missing",
                              "addressed_by_todo": T_TITLE}])
    assert _uncovered(spec, inventory=[TABLE, EXPORT]) == ["sales_report_excel_export"]


def test_legacy_ambiguous_component_names_do_not_resolve():
    twins = [{"component": "Sales Report", "status": "missing"},
             {"component": "sales_report", "status": "missing"}]
    spec = _harden([_todo(T_TITLE, "Build it.")],
                   coverage=[{"component": "SALES-REPORT", "status": "missing",
                              "addressed_by_todo": T_TITLE}])
    assert _uncovered(spec, inventory=twins) == ["Sales Report", "sales_report"]


# ── what the model is shown and told ─────────────────────────────────────

def test_inventory_hint_lists_every_item_with_id_and_status():
    hint = _build_inventory_hint({"discovery_component_inventory": INV})
    assert "inv_001 · missing · sales_report_details_table" in hint
    assert "inv_004 · complete · sales_report_total_card" in hint
    assert "covers" in hint
    assert _build_inventory_hint({}) == "" and _build_inventory_hint(None) == ""


def test_submit_spec_tool_restricts_covers_to_session_ids_without_touching_the_original():
    tool = submit_spec_tool_for_inventory(["inv_001", "inv_002", "inv_001"])
    covers = tool["function"]["parameters"]["properties"]["todos"]["items"]["properties"]["covers"]
    assert covers["items"]["enum"] == ["inv_001", "inv_002"]
    original = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]["todos"]["items"]["properties"]["covers"]
    assert "enum" not in original["items"]
    plain = submit_spec_tool_for_inventory([])
    assert "enum" not in plain["function"]["parameters"]["properties"]["todos"]["items"]["properties"]["covers"]["items"]


def test_repair_feedback_names_inventory_ids_and_covers():
    v = Violation(code="INVENTORY_GAPS_PARTIALLY_COVERED", severity="block", message="...",
                  details={"uncovered_components": ["sales_report_excel_export"]})
    fb = build_repair_feedback([v], {"discovery_component_inventory": INV})
    assert "«sales_report_excel_export» [inv_002]" in fb
    assert "`covers`" in fb
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in fb
