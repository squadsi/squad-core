"""test_repair_question_specifics.py — the clarify question NAMES the gaps.

Founder escalation 2026-07-02 ("وين الأسئلة؟"): a customer got
"a couple of areas still aren't accounted for — confirm whether those…"
with THOSE never named, even though the violation carried the component
names. The question must list them (scrubber-gated per item) and only
fall back to the old template when nothing safe survives.
"""
from __future__ import annotations

from v2.validators.repair import _question_from, _safe_items_from
from v2.validators.spec_contract import Violation


def _v(code, **details):
    return Violation(code=code, severity="block", message="llm-facing", details=details)


def test_partially_covered_lists_the_uncovered_items():
    q = _question_from([_v(
        "INVENTORY_GAPS_PARTIALLY_COVERED",
        uncovered_components=["Upsell step", "Downsell step"],
        uncovered_count=2,
    )])
    assert "• Upsell step" in q
    assert "• Downsell step" in q
    assert "aren't accounted for" not in q  # the blind template is gone
    assert q.strip().endswith("?")


def test_zero_todos_lists_gap_components():
    q = _question_from([_v(
        "INVENTORY_GAPS_WITH_ZERO_TODOS",
        gap_components=["Add Trainer page", "Trainer list"],
    )])
    assert "• Add Trainer page" in q
    assert "• Trainer list" in q


def test_items_are_capped_and_overflow_is_counted():
    q = _question_from([_v(
        "INVENTORY_GAPS_PARTIALLY_COVERED",
        uncovered_components=[f"Component {i}" for i in range(9)],
    )])
    assert q.count("•") == 4
    assert "(+5 more)" in q


def test_unsafe_items_are_dropped_not_rewritten():
    items = _safe_items_from(_v(
        "INVENTORY_GAPS_PARTIALLY_COVERED",
        uncovered_components=[
            "GET /v1/bundle-select endpoint",   # route → scrubbed out
            "Checkout page",                     # clean → kept
        ],
    ))
    assert items == ["Checkout page"]


def test_all_unsafe_falls_back_to_template():
    q = _question_from([_v(
        "INVENTORY_GAPS_PARTIALLY_COVERED",
        uncovered_components=["POST /api/orders", "OrdersController.cs"],
    )])
    # nothing safe survives → the old template, not an empty list question
    assert "•" not in q
    assert "aren't accounted for" in q


def test_missing_details_falls_back_to_template():
    q = _question_from([_v("INVENTORY_GAPS_PARTIALLY_COVERED")])
    assert "•" not in q and q.strip().endswith("?")


def test_unknown_code_still_generic():
    q = _question_from([_v("SOME_NEW_CODE")])
    assert q.startswith("I drafted a plan")


def test_arabic_component_names_survive():
    q = _question_from([_v(
        "INVENTORY_GAPS_WITH_ZERO_TODOS",
        gap_components=["صفحة إضافة مدرب", "قائمة المدربين"],
    )])
    assert "• صفحة إضافة مدرب" in q
