"""Tier-1 preview — contract → OpenAPI mock spec (2026-07-22).

The moat: Squad's contract engine already produces, per cross-repo
interface, the endpoint (method + path) and the request/response DTO shapes
(`ContractSchema` → `JsonShape`). This module compiles those contracts into a
single OpenAPI 3.0 document that a mock server (Prism: `prism mock spec.json`)
serves directly — so a NEW frontend feature can be previewed against responses
that MATCH the promised interface, before any backend exists.

Because the mock is generated from the SAME contract the backend must satisfy
(and that Layer-A route-lock binds the code to), the mock can never drift from
what we will actually build — a contract-accurate mock, not hand-waved fixtures.

The research (2026-07-22) confirmed Prism serves the STATIC example from the
spec (it does NOT invent smart random data), so we emit a realistic example
for every response derived deterministically from the DTO shape.

Pure + deterministic + never raises out of the public entry points; no I/O,
no LLM. `contracts_to_openapi(contracts) -> dict`.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger
from v2.contracts.schema import Contract, JsonShape

_log = get_logger("squadcode.mock_openapi")

_HTTP_TYPES = frozenset({"http_api", "frontend_service", "webhook", "generated_client"})
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Deterministic, realistic-looking example values per (type, format).
_FIXED_UUID = "00000000-0000-4000-8000-000000000000"


def _example_scalar(shape: JsonShape, field_name: str = "") -> Any:
    t = shape.type
    if shape.enum:
        return shape.enum[0]
    if t == "boolean":
        return True
    if t in ("integer", "number"):
        return 1 if t == "integer" else 1.0
    # string (+ format hints)
    fmt = (shape.format or "").lower()
    if fmt == "uuid":
        return _FIXED_UUID
    if fmt == "email":
        return "user@example.com"
    if fmt in ("uri", "url", "iri"):
        return "https://example.com"
    if fmt == "date":
        return "2026-01-01"
    if fmt in ("date-time",):
        return "2026-01-01T00:00:00Z"
    if fmt in ("byte", "base64", "binary"):
        return "ZXhhbXBsZQ=="
    # a readable placeholder that echoes the field name when we have one
    return f"{field_name or 'string'}"


def _example(shape: Optional[JsonShape], field_name: str = "") -> Any:
    if shape is None or shape.type == "any":
        return {}
    if shape.type == "object":
        out: dict[str, Any] = {}
        for name, prop in (shape.properties or {}).items():
            out[name] = _example(prop, name)
        return out
    if shape.type == "array":
        return [_example(shape.items, field_name)] if shape.items is not None else []
    return _example_scalar(shape, field_name)


def _schema(shape: Optional[JsonShape]) -> dict:
    """JsonShape → OpenAPI 3.0 schema object (the subset our adapters prove)."""
    if shape is None or shape.type == "any":
        return {}
    out: dict[str, Any] = {"type": shape.type}
    if shape.nullable:
        out["nullable"] = True
    if shape.format:
        out["format"] = shape.format
    if shape.enum is not None:
        out["enum"] = list(shape.enum)
    if shape.type == "object":
        if shape.properties:
            out["properties"] = {k: _schema(v) for k, v in shape.properties.items()}
        if shape.required:
            out["required"] = list(shape.required)
        if shape.additional_properties is not None:
            out["additionalProperties"] = shape.additional_properties
    if shape.type == "array" and shape.items is not None:
        out["items"] = _schema(shape.items)
    return out


def _path_parameters(path: str) -> list[dict]:
    return [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in _PATH_PARAM_RE.findall(path or "")
    ]


def _operation(c: Contract) -> dict:
    op: dict[str, Any] = {
        "operationId": (c.names.backend_action if c.names else "") or c.id,
        "responses": {},
    }
    if c.notes:
        op["summary"] = c.notes[:120]
    params = _path_parameters(c.endpoint.path)
    if params:
        op["parameters"] = params
    if c.request_body is not None:
        op["requestBody"] = {
            "required": True,
            "content": {"application/json": {
                "schema": _schema(c.request_body),
                "example": _example(c.request_body),
            }},
        }
    # Success response with a realistic example (Prism serves this verbatim).
    ok: dict[str, Any] = {"description": "OK"}
    if c.response_body is not None:
        ok["content"] = {"application/json": {
            "schema": _schema(c.response_body),
            "example": _example(c.response_body),
        }}
    op["responses"][str(c.response_status or 200)] = ok
    for st in c.error_statuses:
        op["responses"].setdefault(str(st), {"description": "Error"})
    return op


def contracts_to_openapi(
    contracts: list, *, title: str = "Squad Preview Mock", version: str = "1.0.0",
) -> dict:
    """Compile a spec's contracts into one OpenAPI 3.0 doc a mock server serves.
    Skips non-HTTP contracts and any with no real endpoint. Never raises; a
    single malformed contract is skipped, not fatal."""
    paths: dict[str, dict] = {}
    for c_raw in (contracts or []):
        try:
            if not isinstance(c_raw, dict):
                continue
            c = Contract.from_dict(c_raw)
            if c.type not in _HTTP_TYPES:
                continue
            method = (c.endpoint.method or "").lower()
            path = c.endpoint.path or ""
            if not method or not path or path == "/":
                continue
            paths.setdefault(path, {})[method] = _operation(c)
        except Exception as e:
            _log.debug("mock_openapi_contract_skipped", error=str(e))
            continue
    return {
        "openapi": "3.0.3",
        "info": {"title": title, "version": version,
                 "description": "Auto-generated from Squad contracts — a "
                                "contract-accurate mock for feature preview."},
        "paths": paths,
    }


def has_mockable_contracts(contracts: list) -> bool:
    """True when at least one contract yields a real mock path. Cheap gate for
    'can we offer a mock-first preview for this spec?'."""
    return bool((contracts_to_openapi(contracts) or {}).get("paths"))
