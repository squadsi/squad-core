"""P3: acceptance-criterion ledger — pure render + safe guards.

The DB read/write paths are best-effort and exercised in integration; here we
unit-test the pure report renderer and the no-DB guard paths.
"""
from __future__ import annotations

from v2.feature_ledger import _render_report, fulfillment_report, record_results


def test_render_report_counts_and_sections():
    rows = [
        {"criterion": "A exists", "verdict": "verified", "todo_title": "T1"},
        {"criterion": "B endpoint", "verdict": "failed", "todo_title": "T2"},
        {"criterion": "feels nice", "verdict": "unverifiable", "todo_title": "T3"},
    ]
    out = _render_report(rows)
    assert "1/3 criteria verified" in out
    assert "Unmet:" in out and "❌ B endpoint" in out
    assert "not machine-verifiable" in out


def test_render_report_empty():
    assert _render_report([]) == ""
    assert _render_report(None) == ""


def test_render_report_all_verified_has_no_unmet():
    rows = [{"criterion": "A", "verdict": "verified", "todo_title": "T"}]
    out = _render_report(rows)
    assert "1/1 criteria verified" in out
    assert "Unmet" not in out


def test_record_results_guards_no_db():
    # empty spec_id → no-op; empty verdict → no-op (neither touches the DB)
    assert record_results("", "t", "title", {"failed": ["x"]}) is None
    assert record_results("spec1", "t", "title", {}) is None
    assert record_results("spec1", "t", "title", {"verified": []}) is None


def test_fulfillment_report_empty_spec_no_db():
    assert fulfillment_report("") == ""
