"""Tests for v2/contracts/richness.py — pure, no DB.

Pins the richness ladder behavior the P2 benchmark and P3 repair-feedback
both depend on: derived floor links are excluded from the real set,
hollow `type:any` contracts are caught, both wire forms are understood,
and the classifier never raises on garbage.
"""
from __future__ import annotations

from v2.contracts import richness as R


# ── fixtures: the two wire forms the model actually emits ─────────────
def _flat_rich() -> dict:
    """Section-5 flat form, fully rich."""
    return {
        "id": "create_form",
        "type": "http_api",
        "status": "proposed",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "request_body": {"type": "object", "required": ["name"],
                         "properties": {"name": {"type": "string"}}},
        "response_status": 201,
        "response_body": {"type": "object",
                          "properties": {"id": {"type": "string"}}},
        "error_statuses": [400, 409],
        "names": {"backend_controller": "FormsController"},
        "producer": {"project_id": "backend", "todo_idx": 0},
        "consumers": [{"project_id": "frontend", "todo_idx": 1}],
    }


def _nested_rich() -> dict:
    """Example B/C nested form, fully rich."""
    return {
        "id": "opt_in_basic_submit",
        "type": "http_api",
        "status": "proposed",
        "boundary": {"method": "POST", "path": "/v1/x/submit"},
        "names": {"frontend_service": "OptInBasicApiService"},
        "schema": {
            "request_body": {"type": "object", "required": ["email"],
                             "properties": {"email": {"type": "string"}}},
            "success": {"status": 201,
                        "body": {"type": "object",
                                 "properties": {"lead_id": {"type": "string"}}}},
            "errors": [{"status": 400, "code": "VALIDATION_ERROR"}],
        },
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "panel", "todo_idx": 1}],
    }


def _derived() -> dict:
    return {"id": "derived_a__b", "type": "shared_dto", "status": "proposed",
            "_derived": True}


# ── derived exclusion (the honesty fix) ───────────────────────────────
def test_derived_shared_dto_is_tier_derived():
    r = R.classify(_derived())
    assert r.is_derived is True
    assert r.tier == R.TIER_DERIVED
    assert r.violations == ()  # never demand richness from a floor link


def test_shared_dto_without_marker_still_derived():
    # The _derived marker is stripped before persistence; type alone must
    # be enough to detect a floor link in a persisted spec.
    r = R.classify({"id": "x", "type": "shared_dto"})
    assert r.is_derived is True


# ── rich contracts reach the top tiers, both forms ────────────────────
def test_flat_rich_reaches_named_tier():
    r = R.classify(_flat_rich())
    assert not r.is_derived and r.is_http
    assert r.tier == R.TIER_NAMED
    assert r.violations == ()


def test_nested_rich_reaches_named_tier():
    r = R.classify(_nested_rich())
    assert r.tier == R.TIER_NAMED
    assert r.violations == ()


# ── hollow contracts are caught ───────────────────────────────────────
def test_type_any_request_and_response_is_hollow():
    c = _flat_rich()
    c["request_body"] = {"type": "any"}
    c["response_body"] = {"type": "any"}
    r = R.classify(c)
    assert r.tier == R.TIER_ENDPOINT  # has endpoint, but no typed shape
    codes = {v.code for v in r.violations}
    assert R.V_TYPE_ANY_ON_BOUNDARY in codes


def test_no_bodies_at_all_flags_no_schema():
    c = {"id": "bare", "type": "http_api",
         "endpoint": {"method": "GET", "path": "/x"}}
    r = R.classify(c)
    assert r.tier == R.TIER_ENDPOINT
    codes = {v.code for v in r.violations}
    assert R.V_HTTP_NO_SCHEMA in codes
    assert R.V_NO_ERROR_SHAPES in codes


def test_typed_but_no_errors_flags_missing_errors():
    c = _flat_rich()
    c.pop("error_statuses")
    r = R.classify(c)
    assert r.tier == R.TIER_TYPED  # typed but no errors → can't reach ERRORS
    codes = {v.code for v in r.violations}
    assert R.V_NO_ERROR_SHAPES in codes
    assert R.V_TYPE_ANY_ON_BOUNDARY not in codes


def test_missing_endpoint_stays_present():
    c = {"id": "noep", "type": "http_api",
         "request_body": {"type": "object", "properties": {"a": {"type": "string"}}}}
    r = R.classify(c)
    # No endpoint → cannot climb past PRESENT even though a shape exists.
    assert r.tier == R.TIER_PRESENT


# ── non-HTTP real contracts ───────────────────────────────────────────
def test_event_contract_is_present_not_flagged_for_http_schema():
    c = {"id": "evt", "type": "event", "names": {"backend_service": "Bus"}}
    r = R.classify(c)
    assert not r.is_derived and not r.is_http
    # named, but no HTTP-schema violations (those would be noise off-HTTP)
    assert r.tier == R.TIER_NAMED
    assert r.violations == ()


# ── default type ──────────────────────────────────────────────────────
def test_type_defaults_to_http_api():
    c = {"id": "d", "endpoint": {"method": "GET", "path": "/y"},
         "response_body": {"type": "object", "properties": {"a": {"type": "string"}}},
         "error_statuses": [404]}
    r = R.classify(c)
    assert r.contract_type == "http_api"
    assert r.is_http and r.tier == R.TIER_ERRORS


# ── robustness: never raises on garbage ───────────────────────────────
def test_garbage_inputs_do_not_raise():
    for bad in [None, [], "x", 5, {"type": 5}, {"endpoint": "nope"}]:
        r = R.classify(bad)  # type: ignore[arg-type]
        assert isinstance(r, R.RichnessReport)


# ── summary: the honest denominator ───────────────────────────────────
def test_summary_excludes_derived_from_real():
    contracts = [_flat_rich(), _nested_rich(), _derived(), _derived()]
    s = R.summarize(contracts)
    assert s.total == 4
    assert s.derived == 2
    assert s.real == 2          # derived NOT counted as real
    assert s.http == 2
    assert s.typed == 2
    assert s.with_errors == 2
    assert s.tier_histogram["named"] == 2
    assert s.tier_histogram["derived"] == 2


def test_summary_collects_violations_from_hollow_only():
    hollow = {"id": "h", "type": "http_api",
              "endpoint": {"method": "GET", "path": "/z"}}
    s = R.summarize([_flat_rich(), hollow, _derived()])
    assert s.real == 2
    assert s.typed == 1  # only the rich one
    codes = {v.code for v in s.violations}
    assert R.V_HTTP_NO_SCHEMA in codes
    assert R.V_NO_ERROR_SHAPES in codes


def test_summary_handles_non_list():
    s = R.summarize(None)  # type: ignore[arg-type]
    assert s.total == 0 and s.real == 0


# ── P3-T2: richness violations surfaced as warn-severity Violations ───
def test_contract_richness_violations_warn_only():
    from v2.validators.spec_contract import contract_richness_violations
    hollow = {"id": "hollow", "type": "http_api",
              "endpoint": {"method": "GET", "path": "/x"}}
    spec = {"contracts": [hollow, _flat_rich(), _derived()]}
    vs = contract_richness_violations(spec)
    assert vs, "the hollow contract must produce richness warnings"
    assert all(v.severity == "warn" for v in vs)
    # rich contract → no violations; derived → excluded; only hollow remains
    assert all(v.details.get("contract_id") == "hollow" for v in vs)
    codes = {v.code for v in vs}
    assert R.V_HTTP_NO_SCHEMA in codes
    assert R.V_NO_ERROR_SHAPES in codes


def test_contract_richness_violations_empty_when_no_contracts():
    from v2.validators.spec_contract import contract_richness_violations
    assert contract_richness_violations({}) == []
    assert contract_richness_violations({"contracts": []}) == []
    assert contract_richness_violations(None) == []  # type: ignore[arg-type]


# ── Execution policy: untyped consumer-facing response (Tier 1b) ───────────

def _http_consumer(resp=None, cid="bundle_select"):
    c = {"id": cid, "type": "http_api",
         "endpoint": {"method": "POST", "path": "/api/bundle/select"},
         "consumers": [{"project_id": "web", "todo_idx": 1}]}
    if resp is not None:
        c["response_body"] = resp
    return c


def test_untyped_consumer_contract_is_flagged():
    assert R.response_untyped_consumer_contracts([_http_consumer()]) == ["bundle_select"]


def test_type_any_response_still_flagged():
    got = R.response_untyped_consumer_contracts([_http_consumer(resp={"type": "any"})])
    assert got == ["bundle_select"]


def test_typed_response_is_not_flagged():
    typed = {"type": "object", "properties": {"orderId": {"type": "number"}}}
    assert R.response_untyped_consumer_contracts([_http_consumer(resp=typed)]) == []


def test_no_consumer_is_not_flagged():
    c = _http_consumer()
    c["consumers"] = []                      # producer-only → nothing reads the response
    assert R.response_untyped_consumer_contracts([c]) == []


def test_non_http_derived_excluded_and_never_raises():
    contracts = [
        {"id": "d", "type": "shared_dto", "consumers": [{"project_id": "w", "todo_idx": 1}]},
        {"id": "e", "type": "event", "consumers": [{"project_id": "w", "todo_idx": 1}]},
    ]
    assert R.response_untyped_consumer_contracts(contracts) == []
    assert R.response_untyped_consumer_contracts(None) == []
    assert R.response_untyped_consumer_contracts([{"junk": True}]) == []
