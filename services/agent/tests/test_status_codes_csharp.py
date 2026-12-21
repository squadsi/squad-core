"""P3-T1 (C# adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import csharp as cs
from v2.contracts.schema import Contract


def _contract() -> Contract:
    return Contract.from_dict({
        "id": "c", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/v1/x"},
        "response_status": 201, "error_statuses": [400, 409],
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "web", "todo_idx": 1}],
    })


def test_extract_numeric_symbolic_and_named_helpers():
    diff = {"Controllers/XController.cs": (
        "+return StatusCode(400);\n"
        "+[ProducesResponseType(404)]\n"
        "+return Results.StatusCode(409);\n"
        "+return StatusCodes.Status422UnprocessableEntity;\n"
        "+return HttpStatusCode.ServiceUnavailable;\n"
        "+return NotFound();\n"
        "+return Results.Conflict();\n"
        "+return TypedResults.Created(uri, body);\n"
        "+return Ok(payload);\n"
    )}
    found = cs._extract_csharp_status_codes(diff)
    assert {400, 404, 409, 422, 503, 201, 200} <= found  # 404 from NotFound(), 409 from Conflict()


def test_ignores_non_csharp_files():
    assert cs._extract_csharp_status_codes({"x.py": "+abort(404)\n"}) == set()


def test_out_of_range_codes_ignored():
    # 600+ and sub-100 numeric values must not leak in.
    assert cs._extract_csharp_status_codes(
        {"X.cs": "+return StatusCode(600);\n+return StatusCode(99);\n"}
    ) == set()


def test_producer_status_present_passes():
    diff = {"Controllers/XController.cs": (
        "+public IActionResult Create() {\n"
        "+  return Created(uri, dto);\n"          # 201
        "+  return BadRequest();\n"               # 400
        "+  return Conflict();\n"                 # 409
        "+}\n"
    )}
    verdicts = cs.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"Controllers/XController.cs": (
        "+return StatusCode(201);\n"
        "+return BadRequest();\n"                 # 409 missing
    )}
    sv = [v for v in cs.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail


def test_no_status_verdict_when_contract_declares_none():
    plain = Contract.from_dict({
        "id": "c", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "response_status": 200, "error_statuses": [],
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "web", "todo_idx": 1}],
    })
    diff = {"Controllers/XController.cs": "+return Ok();\n"}
    verdicts = cs.verify_producer(plain, diff)
    assert [v for v in verdicts if v.check == "status_codes_declared"] == []
