"""Regression tests for v2.contracts.schema.

Phase 0 of the contract enforcement architecture. These tests lock
the deterministic validation that spec_gen will rely on: every
rejection message names the exact field + value so the chain-walk
gives the next model a precise correction directive.

What we lock:
  1. Valid contracts pass cleanly (no false positives).
  2. Each rejection rule fires with a clear, actionable message.
  3. Round-trip (Contract → dict → Contract) preserves shape.
  4. Inter-contract invariants (duplicate ids, duplicate endpoints).
"""

from __future__ import annotations

import pytest

from v2.contracts import (
    Contract,
    ContractParty,
    HttpEndpoint,
    JsonShape,
    validate_contract,
)
from v2.contracts.schema import validate_contracts


def _valid_contract() -> Contract:
    """A canonical contract used as the base for negative tests —
    mutate ONE field to test ONE rule at a time."""
    return Contract(
        id="smart_qual_template_create",
        transport="http",
        endpoint=HttpEndpoint(method="POST", path="/v1/magic-templates"),
        request_body=JsonShape(
            type="object",
            required=("name", "type"),
            properties={
                "name": JsonShape(type="string"),
                "type": JsonShape(
                    type="string", enum=("funnel", "magic_block"),
                ),
            },
        ),
        response_status=201,
        response_body=JsonShape(
            type="object",
            required=("id", "name", "type"),
            properties={
                "id": JsonShape(type="string", format="uuid"),
                "name": JsonShape(type="string"),
                "type": JsonShape(type="string"),
            },
        ),
        error_statuses=(400, 409),
        producer=ContractParty(project_id="proj_backend", todo_idx=0),
        consumers=(ContractParty(project_id="proj_frontend", todo_idx=1),),
    )


def test_valid_contract_passes():
    """A well-formed contract must validate clean — no false positives."""
    errors = validate_contract(_valid_contract())
    assert errors == [], f"valid contract was rejected: {errors}"


def test_empty_id_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "id": ""})
    errors = validate_contract(c)
    assert any("id is empty" in e for e in errors), errors


def test_non_alphanumeric_id_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "id": "with spaces"})
    errors = validate_contract(c)
    assert any("must be alphanumeric" in e for e in errors), errors


def test_unsupported_transport_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "transport": "grpc"})
    errors = validate_contract(c)
    assert any("transport" in e and "grpc" in e for e in errors), errors


def test_invalid_method_rejected():
    c = _valid_contract()
    c = Contract(**{
        **c.__dict__,
        "endpoint": HttpEndpoint(method="YEET", path="/x"),
    })
    errors = validate_contract(c)
    assert any("method=" in e and "YEET" in e for e in errors), errors


@pytest.mark.parametrize("bad_path", [
    "",                          # empty
    "v1/no-leading-slash",       # no leading /
    "/v1/users/:id",             # colon-param syntax — Express/Rails idiom not allowed
    "/v1/users/*",               # wildcard not allowed
    "/v1/users/{}",              # empty {} param
    "/v1//double-slash",         # double slash
])
def test_invalid_path_rejected(bad_path):
    c = _valid_contract()
    c = Contract(**{
        **c.__dict__,
        "endpoint": HttpEndpoint(method="POST", path=bad_path),
    })
    errors = validate_contract(c)
    if bad_path == "":
        assert any("path is empty" in e for e in errors), errors
    else:
        assert any("path=" in e and bad_path in e for e in errors), (
            f"bad path {bad_path!r} did not surface in error: {errors}"
        )


@pytest.mark.parametrize("good_path", [
    "/",
    "/v1/users",
    "/v1/users/{id}",
    "/v1/users/{id}/profile",
    "/api/v2/orgs/{org_id}/users/{user_id}",
])
def test_valid_path_accepted(good_path):
    c = _valid_contract()
    c = Contract(**{
        **c.__dict__,
        "endpoint": HttpEndpoint(method="GET", path=good_path),
    })
    errors = validate_contract(c)
    # Status code conflicts may surface — strip those, only path matters here.
    path_errors = [e for e in errors if "path" in e]
    assert path_errors == [], (
        f"good path {good_path!r} was rejected: {path_errors}"
    )


def test_missing_producer_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "producer": None})
    errors = validate_contract(c)
    assert any("producer is missing" in e for e in errors), errors


def test_empty_consumers_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "consumers": ()})
    errors = validate_contract(c)
    assert any(
        "consumers is empty" in e for e in errors
    ), errors


def test_self_consume_rejected():
    """The same (project, todo) cannot be both producer and consumer."""
    party = ContractParty(project_id="proj_x", todo_idx=0)
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "producer": party, "consumers": (party,)})
    errors = validate_contract(c)
    assert any("self-consume" in e for e in errors), errors


def test_duplicate_consumer_rejected():
    party = ContractParty(project_id="proj_frontend", todo_idx=1)
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "consumers": (party, party)})
    errors = validate_contract(c)
    assert any("duplicates an earlier party" in e for e in errors), errors


@pytest.mark.parametrize("status", [0, 99, 600, 1000])
def test_invalid_response_status_rejected(status):
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "response_status": status})
    errors = validate_contract(c)
    assert any("response_status" in e for e in errors), errors


def test_response_status_in_error_statuses_rejected():
    c = _valid_contract()
    c = Contract(**{
        **c.__dict__,
        "response_status": 400,
        "error_statuses": (400, 409),
    })
    errors = validate_contract(c)
    assert any("also appears in error_statuses" in e for e in errors), errors


def test_non_4xx_5xx_error_rejected():
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "error_statuses": (200, 201)})
    errors = validate_contract(c)
    assert any(
        "error_statuses" in e and "must be 4xx or 5xx" in e
        for e in errors
    ), errors


def test_required_field_not_in_properties_auto_repaired():
    """2026-06-18: a required key absent from properties is AUTO-REPAIRED at
    parse time (stubbed as {type:any}), not rejected. The model commonly
    lists a real endpoint's full required set but only declares the field
    it's adding — hard-failing the spec over that slip was the wrong call
    (same class as the binary/decomposition over-strict gates). Goes through
    from_dict (the real wire path the model hits)."""
    body = JsonShape.from_dict({
        "type": "object",
        "required": ["missing_field", "name"],
        "properties": {"name": {"type": "string"}},
    })
    # auto-repaired: the undeclared required key is now a stub property
    assert "missing_field" in body.properties
    assert body.properties["missing_field"].type == "any"
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "request_body": body})
    errors = validate_contract(c)
    assert not any("missing from properties" in e for e in errors), errors


def test_nationalId_prod_failure_now_passes():
    """The exact prod failure (sid 7a0d5d24): customer asked to add
    nationalId to POST Account/new-user; the model declared only nationalId
    but kept the endpoint's real `email` in required → 'email is missing
    from properties' → spec hard-failed. Auto-repair makes it pass."""
    body = JsonShape.from_dict({
        "type": "object",
        "required": ["email", "password", "nationalId"],
        "properties": {"nationalId": {"type": "string"}},
    })
    assert {"email", "password", "nationalId"} <= set(body.properties)
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "request_body": body})
    assert validate_contract(c) == [], "nationalId contract should validate clean"


def test_required_on_non_object_rejected():
    c = _valid_contract()
    bad_body = JsonShape(type="string", required=("x",))
    c = Contract(**{**c.__dict__, "request_body": bad_body})
    errors = validate_contract(c)
    assert any(
        "required" in e and "only valid on type=object" in e
        for e in errors
    ), errors


def test_array_without_items_rejected():
    c = _valid_contract()
    bad_body = JsonShape(type="array", items=None)
    c = Contract(**{**c.__dict__, "request_body": bad_body})
    errors = validate_contract(c)
    assert any(
        "array shape must declare `items`" in e
        for e in errors
    ), errors


def test_enum_on_non_scalar_rejected():
    c = _valid_contract()
    bad_body = JsonShape(type="object", enum=("a", "b"))
    c = Contract(**{**c.__dict__, "request_body": bad_body})
    errors = validate_contract(c)
    assert any(
        "enum constraint only valid on scalar" in e
        for e in errors
    ), errors


def test_unknown_format_no_longer_rejected():
    """Behavior changed 2026-06-17: `format` is an informational hint the
    AST verifier never enforces, so an unrecognized value is a no-op, NOT a
    hard error. (Pre-change this rejected — it blocked a real customer spec
    on format='binary'.) See test_unknown_format_is_not_a_hard_error /
    test_standard_openapi_formats_accepted above."""
    c = _valid_contract()
    bad_body = JsonShape(type="string", format="quasi-uuid-but-not-really")
    c = Contract(**{**c.__dict__, "response_body": bad_body})
    errors = validate_contract(c)
    assert not any("format=" in e for e in errors), errors


def test_any_type_disables_shape_check():
    """type='any' is a deliberate escape hatch — adapters skip the
    shape check entirely on `any`. Validation must accept it without
    requiring properties/items/etc."""
    c = _valid_contract()
    c = Contract(**{**c.__dict__, "request_body": JsonShape(type="any")})
    errors = validate_contract(c)
    body_errors = [e for e in errors if "request_body" in e]
    assert body_errors == [], (
        f"type='any' should disable shape checks but got: {body_errors}"
    )


def test_round_trip_preserves_shape():
    """Contract → to_dict → Contract.from_dict must round-trip
    identically. The wire format is JSON; equality must hold."""
    c1 = _valid_contract()
    d = c1.to_dict()
    c2 = Contract.from_dict(d)
    assert c2 == c1, f"round-trip mismatch:\n{c1}\n→\n{d}\n→\n{c2}"


def test_validate_contracts_catches_duplicate_ids():
    c1 = _valid_contract()
    c2 = _valid_contract()
    errors = validate_contracts([c1, c2])
    assert any("duplicates an earlier contract" in e for e in errors), errors


def test_validate_contracts_catches_duplicate_endpoints():
    c1 = _valid_contract()
    c2 = Contract(**{**c1.__dict__, "id": "other_id"})
    errors = validate_contracts([c1, c2])
    assert any(
        "already declared by contracts" in e
        and "Two contracts cannot share the same endpoint" in e
        for e in errors
    ), errors


def test_validate_contracts_empty_list_clean():
    """No contracts == no errors. Common case for single-project specs."""
    assert validate_contracts([]) == []


# ── format-hint regression (2026-06-17) ─────────────────────────────────
# A real customer spec (sid d68e14c9, 5 projects) hard-failed with
# "format='binary' is not in the allowed hint set" — binary is a standard
# OpenAPI format for file/sitemap downloads. `format` is an informational
# hint the AST verifier never enforces, so a valid-but-rare value must NOT
# block the whole spec.

def _contract_with_format(fmt: str) -> Contract:
    """Canonical contract whose response_body carries a `format` hint."""
    base = _valid_contract()
    import dataclasses
    new_resp = dataclasses.replace(
        base.response_body,
        properties={
            **base.response_body.properties,
            "payload": JsonShape(type="string", format=fmt),
        },
    )
    return dataclasses.replace(base, response_body=new_resp)


@pytest.mark.parametrize("fmt", [
    "binary", "byte", "base64",          # the failure + its encoding cousins
    "int32", "int64", "float", "double",  # OpenAPI numeric formats
    "password", "hostname", "duration",   # other standard formats
])
def test_standard_openapi_formats_accepted(fmt):
    errors = validate_contract(_contract_with_format(fmt))
    assert errors == [], f"format={fmt!r} was wrongly rejected: {errors}"


def test_unknown_format_is_not_a_hard_error():
    """An unrecognized format is an informational hint, never a blocker —
    the AST verifier ignores it, so it must not fail the spec."""
    errors = validate_contract(_contract_with_format("some-future-format"))
    assert errors == [], f"unknown format hard-failed the spec: {errors}"


def test_known_format_still_accepted():
    """Sanity: the pre-existing allowed values still pass."""
    for fmt in ("uuid", "date-time", "email", "uri", ""):
        assert validate_contract(_contract_with_format(fmt)) == []
