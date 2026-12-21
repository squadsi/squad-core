"""P3a: acceptance-criterion primitives + lossless criteria handoff.

classify_criterion picks the cheapest verifier tier; check_code_shape is the
deterministic L1 presence check; build_spec_request now carries the design's
criteria into the build so spec_gen inherits (not invents) them.
"""
from __future__ import annotations

from v2.feature_acceptance import (
    acceptance_gate_enabled,
    check_code_shape,
    classify_criterion,
    criteria_for_todo,
    evaluate_acceptance,
)
from v2.feature_design import build_spec_request


def test_classify_criterion_tiers():
    assert classify_criterion("the endpoint returns 200") == "test"
    assert classify_criterion("unit tests pass") == "test"
    assert classify_criterion("POST /api/coach endpoint exists") == "code_shape"
    assert classify_criterion("CoachService class is added") == "code_shape"
    assert classify_criterion("Coach AI should feel encouraging") == "semantic"


# ── 2026-10-07 hardening (plan↔verify apply-gate prerequisite) ───────
# The hardening is OPT-IN (hardened=True) so the live acceptance gate keeps the
# legacy tiering. These two pins guard that isolation.
def test_classify_legacy_default_unchanged():
    # The DEFAULT (hardened=False) must be byte-identical to the historical
    # classifier — it drives the LIVE feature-acceptance-gate. Edu prose that
    # the hardened path fixes still reads `test` here ON PURPOSE (no prod drift).
    assert classify_criterion("the student passes the quiz") == "test"
    assert classify_criterion("insurance coverage is displayed") == "test"
    assert classify_criterion("lists the tests available") == "test"
    # Arabic still `semantic` in the legacy default (English-only regexes).
    assert classify_criterion("يرجع رمز الحالة 200") == "semantic"


# REGRESSION PINS (hardened=True): education / business prose must NOT
# false-classify as a runnable `test`, or an apply-gate would false-ADMIT an
# unverifiable spec.
def test_classify_edu_prose_is_not_falsifiable():
    for c in (
        "the student passes the quiz",
        "a student who passes the exam receives a certificate",
        "the trainee passes to the next level",
        "lists the tests available",
        "insurance coverage is displayed",
    ):
        assert classify_criterion(c, hardened=True) != "test", c


def test_classify_genuine_tests_stay_falsifiable():
    # A real automated test / status code / assertion is still `test`.
    for c in (
        "the endpoint returns 200",
        "the status code is 200",
        "the unit test passes",
        "unit tests pass",
        "the tests pass",
        "the test passes",
        "integration test suite passes",
        "the suite is green",
        "CI pipeline passes",
        "assert the total equals 5",
        "test coverage is above 80%",
    ):
        assert classify_criterion(c, hardened=True) == "test", c


# Arabic REGRESSION PINS: under the hardened path Arabic criteria must NOT always
# classify `none` (English-only regexes did) — else the apply-gate rejects every
# Arabic spec and Example/Acme (Arabic-heavy) is the main customer.
def test_classify_arabic_falsifiable():
    assert classify_criterion("يرجع رمز الحالة 200", hardened=True) == "test"
    assert classify_criterion("يمرّ الاختبار بنجاح", hardened=True) == "test"
    assert classify_criterion("HTTP 200 تُعاد", hardened=True) == "test"


def test_classify_arabic_code_shape():
    # names a code artifact (function/field + path) → weak/shape, not none.
    assert classify_criterion("تُضاف دالة التحقق في الملف", hardened=True) == "code_shape"
    assert classify_criterion("يُضاف المسار /api/leads", hardened=True) == "code_shape"


def test_classify_arabic_edu_prose_is_none():
    # "the student passes the exam" — Arabic edu prose, NOT a test (mirrors the
    # English edu-prose fix: "ينجح"/passes alone is not a falsifiable check).
    assert classify_criterion("الطالب ينجح بالامتحان", hardened=True) == "semantic"


def test_classify_caps_criterion_length():
    # A pathological multi-KB criterion must not raise / hang; the real cue
    # before the cap still classifies, junk after it is ignored.
    assert classify_criterion("returns 200 " + ("x " * 5000), hardened=True) == "test"
    assert classify_criterion("x" * 10000, hardened=True) == "semantic"


def test_hardened_classifier_is_not_slow_on_pathological_input():
    # MUST-FIX 2 (ReDoS): the Arabic test regex had an unbounded \w* adjacent to
    # the Arabic window class → O(n²). Bounded now; a dense pathological input
    # (even past the cap) must classify well under a second.
    import time
    big = ("فحص" * 2000) + ("x " * 3000)
    t0 = time.perf_counter()
    classify_criterion(big, hardened=True)
    assert (time.perf_counter() - t0) < 0.2, "hardened classify too slow (ReDoS?)"


def test_check_code_shape_symbol_present():
    assert check_code_shape(
        "CoachService class added",
        ["p1/app/coach_service.py"], symbols=["CoachService"],
    ) is True


def test_check_code_shape_absent():
    assert check_code_shape(
        "CoachService class added", ["p1/app/other.py"], symbols=[],
    ) is False


def test_check_code_shape_path_token():
    assert check_code_shape(
        "endpoint /api/coach/ask exists",
        ["p1/api/coach.py"], symbols=["/api/coach/ask"],
    ) is True


def test_check_code_shape_none_for_semantic():
    assert check_code_shape("should feel friendly", ["p1/x.py"]) is None


def test_build_spec_request_inherits_criteria():
    req = build_spec_request(
        "coach ai", [], "design",
        acceptance_criteria=["returns 200", "logs each call"],
    )
    assert "ACCEPTANCE_CRITERIA" in req
    assert "returns 200" in req and "logs each call" in req


def test_build_spec_request_no_block_when_no_criteria():
    req = build_spec_request("coach ai", [], "design")
    assert "ACCEPTANCE_CRITERIA" not in req


# ── P3b: per-todo acceptance evaluator + flag ────────────────────────
def test_evaluate_acceptance_fails_on_missing_code_shape():
    v = evaluate_acceptance(
        ["POST /api/coach endpoint exists"], changed_files=["p1/app/other.py"])
    assert v["passed"] is False
    assert v["failed"] == ["POST /api/coach endpoint exists"]


def test_evaluate_acceptance_passes_when_code_shape_present():
    v = evaluate_acceptance(
        ["CoachService class added"],
        changed_files=["p1/app/coach_service.py"], symbols=["CoachService"])
    assert v["passed"] is True
    assert v["verified"] == ["CoachService class added"]


def test_evaluate_acceptance_does_not_block_on_semantic_or_test():
    v = evaluate_acceptance(
        ["Coach AI should feel encouraging", "unit tests pass"],
        changed_files=["p1/x.py"])
    assert v["passed"] is True               # not auto-failable in L1
    assert len(v["unverifiable"]) == 2


def test_evaluate_acceptance_empty_is_pass():
    assert evaluate_acceptance([], changed_files=[])["passed"] is True


def test_criteria_for_todo_binds_by_title():
    ac = [
        {"criterion": "Rate filter works for >100",
         "covered_by_todo_titles": ["Fix Leads rate filter for values >100"]},
        {"criterion": "Unrelated thing",
         "covered_by_todo_titles": ["Some other todo"]},
    ]
    assert criteria_for_todo(
        ac, "Fix Leads rate filter for values >100"
    ) == ["Rate filter works for >100"]
    assert criteria_for_todo(ac, "totally different todo") == []
    assert criteria_for_todo([], "x") == []
