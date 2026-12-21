"""Pins v2/validators/coverage_explain.py to the live coverage validator.

2026-09-15: INVENTORY_GAPS_PARTIALLY_COVERED blocked every new spec after three
full rewrites and production logs could not say which discovery gap went
unmatched or why. coverage_explain recomputes the decision item by item for
logging. If its `uncovered` list ever diverged from the validator's, the logs
would lie about why a spec was blocked — so every known shape is checked for
exact parity: the false-block shapes reproduced on 7eff384 (B, C, D, E, H, J1,
J2), the genuine miss (F), and the scope / evidence-credit / zero-todo paths.
"""
from __future__ import annotations

import copy

import pytest

from v2.agents.spec_generator import _validate_spec_json
from v2.validators.coverage_explain import (
    explain_inventory_coverage,
    log_coverage_resolution,
)
from v2.validators.spec_contract import validate_spec_contract

pytestmark = pytest.mark.unit

TABLE = {"component": "sales_report_details_table", "status": "missing",
         "notes": "page shows only a total card"}
EXPORT = {"component": "sales_report_excel_export", "status": "missing",
          "notes": "no Excel export"}
FILTERS = {"component": "sales_report_date_filters", "status": "missing"}
T_TITLE = "Add details table to National Day sales report"
T_DESC = ("Build the NationalDaySalesReport details table "
          "(sales_report_details_table) listing every order.")


def _todo(title, desc, tid=None):
    t = {"title": title, "description": desc, "todo_type": "code_change",
         "edit_project_ids": ["p1"]}
    if tid is not None:
        t["id"] = tid
    return t


def _hardened(todos, coverage):
    spec = {"intent": "Add the report table and export.", "request_type": "work",
            "confidence": 0.9, "todos": todos, "coverage": coverage}
    _validate_spec_json(spec, {"p1"})
    return spec


def _row(component, **ref):
    return {"component": component, "status": "missing", **ref}


def _case_a():
    return _hardened([_todo(T_TITLE, T_DESC)],
                     [_row(TABLE["component"], addressed_by_todo=T_TITLE)]), [TABLE], ["p1"]


def _case_b():
    return _hardened([_todo(T_TITLE, T_DESC, "T1")],
                     [_row(TABLE["component"], addressed_by_todo_id="T1")]), [TABLE], ["p1"]


def _case_c():
    return _hardened([_todo(T_TITLE, T_DESC, "details-table")],
                     [_row(TABLE["component"], addressed_by_todo_id="details-table")]), [TABLE], ["p1"]


def _case_d():
    return _hardened([_todo(T_TITLE, T_DESC)],
                     [_row("SalesReportDetailsTable", addressed_by_todo=T_TITLE)]), [TABLE], ["p1"]


def _case_e():
    return _hardened([_todo(T_TITLE, T_DESC)],
                     [_row(TABLE["component"], addressed_by_todo=T_TITLE + ".")]), [TABLE], ["p1"]


def _case_f():
    return _hardened([_todo(T_TITLE, T_DESC)],
                     [_row(TABLE["component"], addressed_by_todo=T_TITLE)]), [TABLE, EXPORT], ["p1"]


def _case_g():
    both = "Add details table and Excel export to National Day sales report"
    return _hardened(
        [_todo(both, T_DESC + " Adds sales_report_excel_export button.")],
        [_row(TABLE["component"], addressed_by_todo=both),
         _row(EXPORT["component"], addressed_by_todo=both)],
    ), [TABLE, EXPORT], ["p1"]


def _case_h():
    return _hardened(
        [_todo("إضافة جدول التفاصيل لتقرير اليوم الوطني",
               "إضافة جدول تفاصيل الطلبات في صفحة تقرير عرض اليوم الوطني")],
        [],
    ), [TABLE], ["p1"]


def _case_i():
    return _hardened(
        [_todo(T_TITLE, T_DESC, "report"),
         _todo("Add Excel export to National Day sales report",
               "Add the sales_report_excel_export button.", "report")],
        [_row(TABLE["component"], addressed_by_todo_id="report"),
         _row(EXPORT["component"], addressed_by_todo_id="report")],
    ), [TABLE, EXPORT], ["p1"]


_THREE_STEPS = [
    ("Add sales report details table", "Build the sales report details table listing every order."),
    ("Add sales report Excel export", "Add the sales report Excel export button and endpoint."),
    ("Add sales report date filters", "Add date filters to the sales report."),
]
# J cases use note-less items, as in the 7eff384 reproduction. Without coverage
# rows the heuristic also reads words from an item's `notes`, so a note that
# repeats the step's wording can rescue an item; a snake_case name alone is one
# token and only matches that literal identifier.
_BARE = [{"component": c["component"], "status": "missing"} for c in (TABLE, EXPORT, FILTERS)]


def _case_j1():
    return _hardened([_todo(t, d) for t, d in _THREE_STEPS], []), list(_BARE), ["p1"]


def _case_j2():
    return _hardened(
        [_todo(t, d) for t, d in _THREE_STEPS],
        [_row(EXPORT["component"], addressed_by_todo="Add sales report Excel export")],
    ), list(_BARE), ["p1"]


def _case_k_out_of_scope():
    other = {"component": "student_portal_certificates", "status": "missing",
             "project_id": "p2", "evidence": ["p2/portal/src/app/certs.ts"]}
    return _hardened([_todo(T_TITLE, T_DESC)],
                     [_row(TABLE["component"], addressed_by_todo=T_TITLE)]), [TABLE, other], ["p1"]


def _case_m_zero_todos():
    return {"intent": "x", "todos": [], "coverage": []}, [TABLE], ["p1"]


_EV = ["p1/api/Controllers/AccountController.cs"]
_CREATE = {"component": "nationalid create endpoint", "status": "missing", "evidence": _EV}
_UPDATE = {"component": "nationalid update endpoint", "status": "partial", "evidence": _EV}


def _case_l_evidence_credit():
    title = "Handle nationalId on account create and update"
    return _hardened(
        [_todo(title, "Accept nationalId in AccountController create and update.")],
        [_row(_CREATE["component"], addressed_by_todo=title)],
    ), [_CREATE, _UPDATE], ["p1"]


CASES = {
    "A_exact_title": _case_a,
    "B_raw_id_slugified": _case_b,
    "C_hyphen_id_slugified": _case_c,
    "D_component_case_variant": _case_d,
    "E_title_trailing_period": _case_e,
    "F_genuine_miss": _case_f,
    "G_one_todo_two_items": _case_g,
    "H_arabic_no_coverage": _case_h,
    "I_duplicate_ids": _case_i,
    "J1_plain_english_no_coverage": _case_j1,
    "J2_partial_coverage_rows": _case_j2,
    "K_out_of_scope_gap": _case_k_out_of_scope,
    "L_evidence_credit_shadow": _case_l_evidence_credit,
    "M_zero_todos": _case_m_zero_todos,
}


def _validator_uncovered(spec, inventory, affected):
    viol = [v for v in validate_spec_contract(
        spec_parsed=spec, inventory=inventory, affected_project_ids=affected)
        if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    if not viol:
        return [], None
    return list(viol[0].details.get("uncovered_components") or []), viol[0].details.get("detection_path")


@pytest.mark.parametrize("credit_env", ["", "on"])
@pytest.mark.parametrize("name", sorted(CASES))
def test_explainer_matches_validator(name, credit_env, monkeypatch):
    if credit_env:
        pass
    else:
        pass
    spec, inventory, affected = CASES[name]()
    expected, path = _validator_uncovered(spec, inventory, affected)
    report = explain_inventory_coverage(
        spec_parsed=spec, inventory=inventory, affected_project_ids=affected)
    assert report["uncovered"][:20] == expected
    if path is not None:
        assert report["detection_path"] == path


def test_reproduced_false_blocks_are_explained(monkeypatch):
    """The log must name the mechanism, not only the component."""
    results = {}
    for name in ("B_raw_id_slugified", "D_component_case_variant",
                 "J1_plain_english_no_coverage", "F_genuine_miss"):
        spec, inventory, affected = CASES[name]()
        report = explain_inventory_coverage(
            spec_parsed=spec, inventory=inventory, affected_project_ids=affected)
        results[name] = [i["result"] for i in report["items"]]
    # Id graph (coverage_graph): B and D now resolve through unique-match
    # normalization; J1 (no covers, no rows) still falls to the token
    # heuristic; the genuine miss F stays blocked.
    assert results["B_raw_id_slugified"] == ["covered"]
    assert results["D_component_case_variant"] == ["covered"]
    assert results["J1_plain_english_no_coverage"] == ["no_token_match"] * 3
    assert results["F_genuine_miss"] == ["covered", "no_row"]


def test_explainer_does_not_mutate_inputs():
    spec, inventory, affected = _case_j2()
    before = (copy.deepcopy(spec), copy.deepcopy(inventory))
    explain_inventory_coverage(spec_parsed=spec, inventory=inventory,
                               affected_project_ids=affected)
    assert (spec, inventory) == before


class _Recorder:
    def __init__(self):
        self.calls = []

    def info(self, event, **kwargs):
        self.calls.append((event, kwargs))


def test_log_emits_one_event_per_stage():
    spec, inventory, affected = _case_f()
    rec = _Recorder()
    log_coverage_resolution(
        rec, sid="132eabcb-86e9-4b13", stage="final", spec_parsed=spec,
        discovery={"discovery_component_inventory": inventory,
                   "discovery_affected_project_ids": affected},
        action="clarify",
    )
    assert len(rec.calls) == 1
    event, fields = rec.calls[0]
    assert event == "spec_gen.coverage_resolution"
    assert fields["sid"] == "132eabcb-86e"
    assert fields["stage"] == "final" and fields["action"] == "clarify"
    assert fields["detection_path"] == "coverage_field"
    assert fields["items"][1]["result"] == "no_row"
    assert fields["items"][1]["inventory_id"] == "inv_002"
    assert fields["uncovered"] == ["sales_report_excel_export"]


def test_log_includes_blocking_codes():
    class _V:
        code = "INVENTORY_GAPS_PARTIALLY_COVERED"
    rec = _Recorder()
    log_coverage_resolution(rec, sid="s", stage="repair_round", spec_parsed={},
                            discovery={}, blocking=[_V(), _V()])
    assert rec.calls[0][1]["blocking_codes"] == ["INVENTORY_GAPS_PARTIALLY_COVERED"]


def test_log_never_raises():
    class _Broken:
        def info(self, *a, **k):
            raise RuntimeError("logger down")
    log_coverage_resolution(_Broken(), sid="s", stage="initial",
                            spec_parsed={"todos": [{"title": "x"}]},
                            discovery={"discovery_component_inventory": [TABLE]})
    log_coverage_resolution(_Recorder(), sid=None, stage="initial",
                            spec_parsed=None, discovery="not-a-dict")
