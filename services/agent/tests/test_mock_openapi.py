"""Tier-1 — contract → OpenAPI mock spec unit tests."""
import importlib

import pytest

mo = importlib.import_module("v2.preview.mock_openapi")


def _otp_contract():
    """The spec_43d3d7d6 OTP contract shape (endpoint + request/response DTOs)."""
    return {
        "id": "otp_only_login",
        "type": "http_api",
        "endpoint": {"method": "POST", "path": "/account/authenticatea-otp"},
        "names": {"backend_action": "AuthenticateaOtp"},
        "schema": {
            "request_body": {
                "type": "object",
                "required": ["loginName"],
                "properties": {"loginName": {"type": "string"}},
            },
            "success": {
                "status": 200,
                "body": {
                    "type": "object",
                    "required": ["token", "expiresAt"],
                    "properties": {
                        "token": {"type": "string"},
                        "expiresAt": {"type": "string", "format": "date-time"},
                    },
                },
            },
            "errors": [{"status": 401}],
        },
    }


class TestContractsToOpenapi:
    def test_builds_path_and_method(self):
        doc = mo.contracts_to_openapi([_otp_contract()])
        assert doc["openapi"] == "3.0.3"
        assert "/account/authenticatea-otp" in doc["paths"]
        assert "post" in doc["paths"]["/account/authenticatea-otp"]

    def test_request_and_response_schema(self):
        op = mo.contracts_to_openapi([_otp_contract()])["paths"]["/account/authenticatea-otp"]["post"]
        assert op["requestBody"]["content"]["application/json"]["schema"]["properties"]["loginName"]["type"] == "string"
        resp = op["responses"]["200"]["content"]["application/json"]
        assert set(resp["schema"]["properties"]) == {"token", "expiresAt"}

    def test_realistic_example_is_emitted(self):
        # Prism serves the STATIC example (research: it does not invent data),
        # so every response must carry a realistic one.
        op = mo.contracts_to_openapi([_otp_contract()])["paths"]["/account/authenticatea-otp"]["post"]
        ex = op["responses"]["200"]["content"]["application/json"]["example"]
        assert ex["token"]  # non-empty
        assert ex["expiresAt"] == "2026-01-01T00:00:00Z"  # date-time format honored

    def test_operation_id_from_contract_name(self):
        op = mo.contracts_to_openapi([_otp_contract()])["paths"]["/account/authenticatea-otp"]["post"]
        assert op["operationId"] == "AuthenticateaOtp"

    def test_error_status_registered(self):
        op = mo.contracts_to_openapi([_otp_contract()])["paths"]["/account/authenticatea-otp"]["post"]
        assert "401" in op["responses"]

    def test_skips_non_http_contract(self):
        doc = mo.contracts_to_openapi([{
            "id": "dto1", "type": "shared_dto",
            "endpoint": {"method": "GET", "path": "/x"}}])
        assert doc["paths"] == {}

    def test_skips_empty_endpoint(self):
        doc = mo.contracts_to_openapi([{
            "id": "c", "type": "http_api", "endpoint": {"method": "GET", "path": "/"}}])
        assert doc["paths"] == {}

    def test_malformed_contract_is_skipped_not_fatal(self):
        doc = mo.contracts_to_openapi([None, "junk", _otp_contract()])
        assert "/account/authenticatea-otp" in doc["paths"]

    def test_path_params_become_parameters(self):
        doc = mo.contracts_to_openapi([{
            "id": "get_user", "type": "http_api",
            "endpoint": {"method": "GET", "path": "/users/{id}"},
        }])
        params = doc["paths"]["/users/{id}"]["get"]["parameters"]
        assert params[0]["name"] == "id"
        assert params[0]["in"] == "path"

    def test_two_contracts_two_paths(self):
        doc = mo.contracts_to_openapi([
            _otp_contract(),
            {"id": "c2", "type": "http_api",
             "endpoint": {"method": "GET", "path": "/health"}},
        ])
        assert set(doc["paths"]) == {"/account/authenticatea-otp", "/health"}

    def test_empty_input(self):
        assert mo.contracts_to_openapi([])["paths"] == {}


class TestExamples:
    def test_scalar_formats(self):
        from v2.contracts.schema import JsonShape
        assert mo._example(JsonShape.from_dict({"type": "string", "format": "email"})) == "user@example.com"
        assert mo._example(JsonShape.from_dict({"type": "string", "format": "uuid"})) == mo._FIXED_UUID
        assert mo._example(JsonShape.from_dict({"type": "integer"})) == 1
        assert mo._example(JsonShape.from_dict({"type": "boolean"})) is True

    def test_enum_takes_first(self):
        from v2.contracts.schema import JsonShape
        assert mo._example(JsonShape.from_dict({"type": "string", "enum": ["a", "b"]})) == "a"

    def test_array_of_objects(self):
        from v2.contracts.schema import JsonShape
        ex = mo._example(JsonShape.from_dict({
            "type": "array",
            "items": {"type": "object", "properties": {"n": {"type": "integer"}}}}))
        assert ex == [{"n": 1}]

    def test_nested_object_uses_field_names(self):
        from v2.contracts.schema import JsonShape
        ex = mo._example(JsonShape.from_dict({
            "type": "object", "properties": {"firstName": {"type": "string"}}}))
        assert ex == {"firstName": "firstName"}


class TestHasMockable:
    def test_true_when_http_contract(self):
        assert mo.has_mockable_contracts([_otp_contract()]) is True

    def test_false_when_none(self):
        assert mo.has_mockable_contracts([]) is False
        assert mo.has_mockable_contracts([{"id": "d", "type": "shared_dto"}]) is False
