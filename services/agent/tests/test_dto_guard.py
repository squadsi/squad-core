"""Response-DTO field consistency guard (QUALITY_PLAN P3) — pure core.

Regression for prod spec_77d21d: backend returned skippedCourses/extendedCourses
while the frontend read skippedCourseIds/extendedCourseIds — same endpoint,
mismatched response field NAMES → the toasts silently never fired.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts.dto_guard import (  # noqa: E402
    consumer_response_fields,
    contract_response_field_names,
    detect_dto_mismatch,
    detect_treaty_violation,
    dto_repair_directive,
    producer_response_fields,
    treaty_repair_directive,
)

_PROD = {"C.cs": (
    "+            return Ok(new\n+            {\n"
    "+                orderId = orderId,\n"
    "+                selectedCourseIds = allSelected,\n"
    "+                skippedCourses = skippedCourses,\n"
    "+                extendedCourses = extendedCourses\n+            });"
)}
_CONS = {"m.ts": (
    "+export interface BundleSelectResponse {\n"
    "+  orderId: number;\n"
    "+  selectedCourseIds: number[];\n"
    "+  skippedCourseIds?: number[];\n"
    "+  extendedCourseIds?: number[];\n+}"
)}


def test_extracts_producer_and_consumer_response_fields():
    assert {"orderId", "skippedCourses", "extendedCourses"} <= producer_response_fields(_PROD)
    assert {"orderId", "skippedCourseIds", "extendedCourseIds"} <= consumer_response_fields(_CONS)


def test_flags_the_real_field_name_mismatch():
    mm = detect_dto_mismatch(producer_response_fields(_PROD), consumer_response_fields(_CONS))
    assert mm["mismatch"] is True
    assert set(mm["consumer_only"]) == {"skippedCourseIds", "extendedCourseIds"}
    d = dto_repair_directive(mm)
    assert "skippedCourseIds" in d and "same names" in d.lower()


def test_aligned_fields_are_clean():
    p = {"orderId", "skippedCourses"}
    assert detect_dto_mismatch(p, p)["mismatch"] is False


def test_no_overlap_is_not_flagged_two_unrelated_dtos():
    # No shared field → likely two different DTOs; don't guess a mismatch.
    assert detect_dto_mismatch({"a", "b"}, {"c", "d"})["mismatch"] is False


def test_one_side_empty_is_silent():
    assert detect_dto_mismatch(set(), {"a"})["mismatch"] is False
    assert detect_dto_mismatch({"a"}, set())["mismatch"] is False


def test_never_raises_on_junk():
    assert producer_response_fields(None) == set()
    assert consumer_response_fields(None) == set()
    assert detect_dto_mismatch(None, None)["mismatch"] is False


# ── Contract-grounded treaty (Tier 1a) ────────────────────────────────────

# The contract's response_body as a JsonShape dict (the spec_77d21d treaty,
# had it been pinned): the endpoint promises `skippedCourses`/`extendedCourses`.
_TREATY_OBJ = {"type": "object", "required": ["orderId"], "properties": {
    "orderId": {"type": "number"}, "selectedCourseIds": {"type": "array"},
    "skippedCourses": {"type": "array"}, "extendedCourses": {"type": "array"}}}
_TREATY_ARR = {"type": "array", "items": _TREATY_OBJ}


def test_contract_field_names_object_and_array():
    got = contract_response_field_names(_TREATY_OBJ)
    assert {"orderId", "skippedCourses", "extendedCourses"} <= got
    # a list response carries the fields on its items
    assert contract_response_field_names(_TREATY_ARR) == got


def test_contract_field_names_any_or_missing_is_empty():
    assert contract_response_field_names({"type": "any"}) == set()
    assert contract_response_field_names(None) == set()
    assert contract_response_field_names({"type": "object"}) == set()


def test_treaty_catches_consumer_drift_off_the_contract():
    # Consumer read *Ids names the contract never promised → undefined.
    cons = consumer_response_fields(_CONS)          # skippedCourseIds, extendedCourseIds…
    tv = detect_treaty_violation(contract_response_field_names(_TREATY_OBJ), set(), cons)
    assert tv["violation"] is True
    assert set(tv["consumer_undeclared"]) == {"skippedCourseIds", "extendedCourseIds"}
    d = treaty_repair_directive(tv)
    assert "skippedCourseIds" in d and "contract" in d.lower()


def test_treaty_catches_producer_omitting_a_promised_field():
    cf = {"orderId", "skippedCourses", "extendedCourses"}
    prod = {"orderId", "skippedCourses"}            # forgot extendedCourses
    tv = detect_treaty_violation(cf, prod, set())
    assert tv["violation"] is True
    assert tv["producer_missing"] == ["extendedCourses"]


def test_treaty_clean_when_both_sides_conform():
    cf = {"orderId", "skippedCourses"}
    tv = detect_treaty_violation(cf, cf, cf)
    assert tv["violation"] is False


def test_treaty_silent_without_overlap_or_treaty():
    cf = {"orderId", "skippedCourses"}
    # consumer shares nothing with the treaty → different DTO, don't guess
    assert detect_treaty_violation(cf, set(), {"x", "y"})["violation"] is False
    # no treaty at all → nothing to enforce
    assert detect_treaty_violation(set(), {"a"}, {"b"})["violation"] is False
    assert detect_treaty_violation(None, None, None)["violation"] is False
