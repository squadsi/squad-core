"""test_spec_traceability — every acceptance criterion maps to a todo (step 3).

`_uncovered_criteria` flags criteria the spec promises but no todo
delivers — the "missing Basic-frontend todo" failure class, made
deterministic.
"""
from __future__ import annotations

from v2.agents.spec_generator import _uncovered_criteria


def test_all_criteria_covered_returns_empty():
    structured = [
        {"criterion": "Opt-In Basic creates a Lead", "covered_by_todo_titles": ["Complete Basic endpoint"]},
        {"criterion": "Advanced computes a Rate", "covered_by_todo_titles": ["Complete Advanced endpoint"]},
    ]
    assert _uncovered_criteria(structured) == []


def test_uncovered_criterion_is_flagged():
    structured = [
        {"criterion": "Opt-In Basic creates a Lead", "covered_by_todo_titles": ["Complete Basic endpoint"]},
        {"criterion": "Basic Opt-In page renders", "covered_by_todo_titles": []},
    ]
    assert _uncovered_criteria(structured) == ["Basic Opt-In page renders"]


def test_legacy_plain_criterion_with_no_cover_is_flagged():
    # Plain-string criteria are stored with covered_by_todo_titles=[]
    structured = [
        {"criterion": "some legacy criterion", "covered_by_todo_titles": []},
    ]
    assert _uncovered_criteria(structured) == ["some legacy criterion"]


def test_blank_and_nondict_entries_ignored():
    structured = [
        {"criterion": "  ", "covered_by_todo_titles": []},
        "a bare string",
        {"criterion": "real", "covered_by_todo_titles": ["t"]},
    ]
    assert _uncovered_criteria(structured) == []


def test_empty_input():
    assert _uncovered_criteria([]) == []
    assert _uncovered_criteria(None) == []  # type: ignore[arg-type]
