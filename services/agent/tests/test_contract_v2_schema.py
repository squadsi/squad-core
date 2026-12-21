"""Regression tests for the Contract v2 upgrade (2026-06-11).

The founder expanded the cross-todo contract spec from the narrow Phase-0
wire format to a 16-section spec: `type`, `version`, `status`, `boundary`,
`names`, `schema`, `behavior`, `verification`, plus richer JsonShape
(additionalProperties / minLength / maxLength / minItems / nullable).

The #1 constraint is ZERO rejected LLM calls. So the upgrade is strictly
ADDITIVE and BACKWARD-COMPATIBLE at the persistence boundary:

  • `Contract.from_dict` accepts BOTH the legacy shape (top-level
    `endpoint`) AND the new shape (`boundary{method,path}`) and resolves
    a single `.endpoint` — the 7 AST adapters read `.endpoint` unchanged.
  • Every new field is optional with a safe default; an omitting spec
    still constructs and validates.
  • Non-HTTP contract types (shared_dto / database_schema / event / …)
    carry no endpoint and skip the endpoint requirement.
  • `status` is `proposed` at spec-gen time (legitimate); the pipeline
    flips it to `locked` on validate; the executor's locking gate
    (verify_contracts_locked) honors it, shadow-gated by
    contract-lock-mode so day-1 rollout blocks nothing.

These tests pin the compat contract so a future refactor can't silently
break the narrow shape (which would fail every multi-project spec).
"""
from __future__ import annotations

import os

import pytest

from v2.contracts.schema import (
    Contract,
    JsonShape,
    validate_contract,
    validate_contracts,
)


# ─────────────────────────────────────────────────────────────────────
# Backward compatibility — the legacy wire shape must keep working.
# ─────────────────────────────────────────────────────────────────────
def _legacy_wire() -> dict:
    """The narrow Phase-0 shape: endpoint at top level, no v2 fields."""
    return {
        "id": "legacy_create",
        "transport": "http",
        "endpoint": {"method": "POST", "path": "/v1/forms"},
        "request_body": {
            "type": "object", "required": ["title"],
            "properties": {"title": {"type": "string"}},
        },
        "response_status": 201,
        "producer": {"project_id": "backend", "todo_idx": 0},
        "consumers": [{"project_id": "frontend", "todo_idx": 1}],
    }


def test_legacy_wire_still_parses_and_validates():
    c = Contract.from_dict(_legacy_wire())
    assert c.endpoint.method == "POST"
    assert c.endpoint.path == "/v1/forms"
    # v2 fields get safe defaults — legacy contracts are http_api/1/proposed.
    assert c.type == "http_api"
    assert c.version == 1
    assert c.status == "proposed"
    assert validate_contract(c) == []


def test_omitted_v2_fields_validate_clean():
    """A minimal old-shape contract with NO type/version/status/names/
    boundary/schema must validate — defaults applied, nothing forced."""
    minimal = {
        "id": "minimal",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    }
    assert validate_contract(Contract.from_dict(minimal)) == []


# ─────────────────────────────────────────────────────────────────────
# New `boundary` shape resolves the same `.endpoint` adapters read.
# ─────────────────────────────────────────────────────────────────────
def test_boundary_shape_resolves_endpoint():
    new = {
        "id": "create_form", "type": "http_api", "status": "locked",
        "boundary": {
            "method": "POST", "path": "/api/forms",
            "auth": {"required": True, "roles": ["Admin"]},
        },
        "producer": {"project_id": "backend", "todo_idx": 0},
        "consumers": [{"project_id": "frontend", "todo_idx": 1}],
    }
    c = Contract.from_dict(new)
    # The adapters read .endpoint — it MUST be populated from boundary.
    assert c.endpoint.method == "POST"
    assert c.endpoint.path == "/api/forms"
    assert c.boundary is not None
    assert c.boundary.auth is not None
    assert c.boundary.auth.required is True
    assert c.boundary.auth.roles == ("Admin",)
    assert validate_contract(c) == []


def test_boundary_method_path_validated_like_endpoint():
    """A malformed path under `boundary` must surface the SAME path
    error as a malformed top-level endpoint (the check is inherited
    via the resolved .endpoint)."""
    bad = {
        "id": "x", "type": "http_api",
        "boundary": {"method": "POST", "path": "/v1/users/:id"},  # colon param
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    }
    errors = validate_contract(Contract.from_dict(bad))
    assert any("path=" in e and ":id" in e for e in errors), errors


# ─────────────────────────────────────────────────────────────────────
# `schema` block supersedes top-level bodies; errors[] feed error_statuses.
# ─────────────────────────────────────────────────────────────────────
def test_schema_block_feeds_bodies_and_error_statuses():
    c = Contract.from_dict({
        "id": "with_schema", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "schema": {
            "request_body": {
                "type": "object", "required": ["title"],
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "description": {"type": ["string", "null"], "maxLength": 1000},
                },
            },
            "success": {
                "status": 201,
                "body": {
                    "type": "object", "required": ["id"],
                    "properties": {"id": {"type": "string", "format": "uuid"}},
                },
            },
            "errors": [
                {"status": 400, "code": "VALIDATION_ERROR"},
                {"status": 401, "code": "UNAUTHORIZED"},
            ],
        },
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    })
    # request_body/response come from schema.
    assert c.request_body is not None
    assert c.request_body.required == ("title",)
    assert c.response_status == 201
    assert c.response_body is not None
    # error_statuses are unioned in from schema.errors[].status.
    assert 400 in c.error_statuses
    assert 401 in c.error_statuses
    assert validate_contract(c) == []


# ─────────────────────────────────────────────────────────────────────
# Enum / version rejections (ADDITIVE — never fire on the legacy shape).
# ─────────────────────────────────────────────────────────────────────
def test_invalid_type_rejected():
    c = Contract(**{**Contract.from_dict(_legacy_wire()).__dict__, "type": "telepathy"})
    errors = validate_contract(c)
    assert any("type=" in e and "telepathy" in e for e in errors), errors


def test_invalid_status_rejected():
    c = Contract(**{**Contract.from_dict(_legacy_wire()).__dict__, "status": "vibing"})
    errors = validate_contract(c)
    assert any("status=" in e and "vibing" in e for e in errors), errors


def test_version_below_one_rejected():
    c = Contract(**{**Contract.from_dict(_legacy_wire()).__dict__, "version": 0})
    errors = validate_contract(c)
    assert any("version=" in e and ">= 1" in e for e in errors), errors


# ─────────────────────────────────────────────────────────────────────
# Non-HTTP types skip the endpoint requirement.
# ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("non_http_type", [
    "shared_dto", "database_schema", "event", "queue_message",
    "config", "package_export",
])
def test_non_http_type_skips_endpoint_requirement(non_http_type):
    """A shared_dto/event/etc. contract has no endpoint — it must
    validate WITHOUT a method/path so the LLM is never forced to
    invent one."""
    c = Contract.from_dict({
        "id": f"{non_http_type}_x", "type": non_http_type,
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    })
    errors = validate_contract(c)
    endpoint_errors = [e for e in errors if "endpoint" in e]
    assert endpoint_errors == [], (
        f"{non_http_type} should skip endpoint checks, got: {endpoint_errors}"
    )


def test_two_non_http_contracts_dont_collide_on_default_endpoint():
    """Two shared_dto contracts both default to GET / — they must NOT
    be flagged as duplicate endpoints (endpoint-uniqueness is http-only)."""
    d1 = {
        "id": "dto_a", "type": "shared_dto",
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    }
    d2 = {
        "id": "dto_b", "type": "shared_dto",
        "producer": {"project_id": "b", "todo_idx": 2},
        "consumers": [{"project_id": "f", "todo_idx": 3}],
    }
    errors = validate_contracts([Contract.from_dict(d1), Contract.from_dict(d2)])
    assert not any("same endpoint" in e for e in errors), errors


# ─────────────────────────────────────────────────────────────────────
# Round-trip — rich shape must survive to_dict → from_dict identically.
# ─────────────────────────────────────────────────────────────────────
def test_rich_contract_round_trips():
    rich = Contract.from_dict({
        "id": "rich", "type": "http_api", "version": 2, "status": "locked",
        "boundary": {"method": "POST", "path": "/api/forms",
                     "auth": {"required": True, "roles": ["Admin"]}},
        "names": {"backend_controller": "FormsController",
                  "frontend_method": "createForm",
                  "custom_extra_name": "Whatever"},
        "schema": {
            "request_body": {"type": "object", "required": ["title"],
                             "additionalProperties": False,
                             "properties": {"title": {"type": "string", "minLength": 1}}},
            "success": {"status": 201,
                        "body": {"type": "object", "properties": {"id": {"type": "string"}}}},
            "errors": [{"status": 400, "code": "VALIDATION_ERROR"}],
        },
        "behavior": {"idempotency": "not_required", "side_effects": ["creates_form"]},
        "verification": {"producer_must": ["implement_exact_method_and_path"],
                         "forbidden": ["different_dto_name"]},
        "producer": {"project_id": "backend", "todo_idx": 0},
        "consumers": [{"project_id": "frontend", "todo_idx": 1}],
    })
    c2 = Contract.from_dict(rich.to_dict())
    assert c2 == rich, f"rich round-trip mismatch:\n{rich}\n→\n{c2}"


def test_names_extra_keys_preserved_on_round_trip():
    c = Contract.from_dict({
        "id": "n", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/n"},
        "names": {"backend_controller": "FooCtl", "weird_name": "Bar"},
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    })
    assert c.names is not None
    assert c.names.backend_controller == "FooCtl"
    assert ("weird_name", "Bar") in c.names.extra
    # Unknown name survives the wire round-trip.
    assert Contract.from_dict(c.to_dict()).names.extra == c.names.extra


# ─────────────────────────────────────────────────────────────────────
# JsonShape extras.
# ─────────────────────────────────────────────────────────────────────
def test_nullable_union_round_trips():
    shape = JsonShape.from_dict({"type": ["string", "null"], "maxLength": 100})
    assert shape.type == "string"
    assert shape.nullable is True
    assert shape.max_length == 100
    # to_dict re-emits the union form.
    out = shape.to_dict()
    assert out["type"] == ["string", "null"]
    assert out["maxLength"] == 100
    assert JsonShape.from_dict(out) == shape


def test_additional_properties_and_min_items_round_trip():
    shape = JsonShape.from_dict({
        "type": "array", "minItems": 1,
        "items": {"type": "object", "additionalProperties": False,
                  "properties": {"x": {"type": "string"}}},
    })
    assert shape.min_items == 1
    assert shape.items is not None
    assert shape.items.additional_properties is False
    assert JsonShape.from_dict(shape.to_dict()) == shape
