"""Q1 (shadow): acceptance check that catches the 2026-06-20 Website-bundle
skip — a todo carrying acceptance criteria that changed ZERO files."""
from __future__ import annotations

from v2.feature_acceptance import acceptance_shadow, criteria_for_todo


def test_zero_files_with_criteria_is_flagged():
    # the Website case: criteria bound, but the planner produced an empty plan
    v = acceptance_shadow(
        ["Buyers can select bundle courses at checkout"], changed_files=[])
    assert v["ok"] is False and v["reason"] == "no_files_changed"


def test_no_criteria_is_ok():
    assert acceptance_shadow([], changed_files=[])["ok"] is True


def test_code_shape_absent_is_flagged():
    # criterion names a concrete symbol/file absent from the delivered code
    v = acceptance_shadow(
        ["the BundleController endpoint is registered"],
        changed_files=["src/app/cart.service.ts"])
    assert v["ok"] is False and v["reason"] == "criteria_absent"


def test_code_shape_present_passes():
    v = acceptance_shadow(
        ["the BundleController endpoint is registered"],
        changed_files=["api/BundleController.cs"])
    assert v["ok"] is True


def test_criteria_for_todo_binds_by_title():
    ac = [{"criterion": "Website checkout supports bundles",
           "covered_by_todo_titles": ["Build Website bundle selection and checkout"]}]
    got = criteria_for_todo(ac, "Build Website bundle selection and checkout")
    assert got == ["Website checkout supports bundles"]
    assert criteria_for_todo(ac, "Unrelated backend todo") == []
