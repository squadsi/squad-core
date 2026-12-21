"""Intent-coverage judge (QUALITY v3, axis 1) — pure core.

Pins the confidence-FLOOR doctrine (never act on a low-evidence verdict), the
fail-soft parse (unparseable → covered, never a false re-do), and the prompt.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.agents.intent_coverage import (  # noqa: E402
    COVERAGE_FLOOR,
    ambiguity_question,
    build_coverage_prompt,
    is_ambiguous,
    missed_asks,
    parse_coverage_verdict,
)


def test_confident_ambiguity_with_two_readings_is_actionable():
    v = parse_coverage_verdict(
        '{"covered": true, "missing": [], "ambiguous": true, '
        '"readings": ["add to courses table", "add to selections only"], '
        '"confidence": 0.9}')
    assert is_ambiguous(v) is True
    q = ambiguity_question(v)
    assert "courses table" in q and "selections only" in q


def test_low_confidence_ambiguity_is_floored_out():
    v = parse_coverage_verdict('{"ambiguous": true, "readings": ["a","b"], "confidence": 0.4}')
    assert is_ambiguous(v) is False       # below floor → no clarify-storm


def test_ambiguous_without_two_readings_is_not_actionable():
    v = parse_coverage_verdict('{"ambiguous": true, "readings": ["only one"], "confidence": 0.95}')
    assert is_ambiguous(v) is False


def test_ambiguity_and_coverage_are_independent():
    # A spec can miss an ask AND be unambiguous, or vice-versa — same call.
    v = parse_coverage_verdict(
        '{"covered": false, "missing": ["x"], "ambiguous": false, "confidence": 0.9}')
    assert missed_asks(v) == ["x"] and is_ambiguous(v) is False


def test_confident_miss_is_actioned():
    v = parse_coverage_verdict('{"covered": false, "missing": ["add country code"], "confidence": 0.9}')
    assert v["covered"] is False
    assert missed_asks(v) == ["add country code"]


def test_low_confidence_miss_is_floored_out():
    v = parse_coverage_verdict('{"covered": false, "missing": ["x"], "confidence": 0.4}')
    assert float(v["confidence"]) < COVERAGE_FLOOR
    assert missed_asks(v) == []          # below floor → no re-do


def test_covered_yields_nothing():
    v = parse_coverage_verdict('{"covered": true, "missing": [], "confidence": 0.95}')
    assert missed_asks(v) == []


def test_unparseable_is_fail_soft_covered():
    v = parse_coverage_verdict("the model rambled, no json here")
    assert v["covered"] is True and missed_asks(v) == []


def test_missing_present_but_covered_true_is_treated_as_miss():
    # Defensive: if the model says covered=true but lists misses, trust the list.
    v = parse_coverage_verdict('{"covered": true, "missing": ["y"], "confidence": 0.9}')
    assert v["covered"] is False and missed_asks(v) == ["y"]


def test_prompt_contains_request_and_todos():
    system, user = build_coverage_prompt("add phone + country code", [{"description": "add phone field"}])
    assert "coverage judge" in system
    assert "REQUEST" in user and "add phone field" in user


def test_missed_asks_never_raises_on_junk():
    assert missed_asks(None) == [] and missed_asks({}) == []
