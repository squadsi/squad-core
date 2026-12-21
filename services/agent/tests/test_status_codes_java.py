"""P3-T1 (Java adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import java
from v2.contracts.schema import Contract


def _contract() -> Contract:
    return Contract.from_dict({
        "id": "c", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/v1/x"},
        "response_status": 201, "error_statuses": [400, 409],
        "producer": {"project_id": "web", "todo_idx": 0},
        "consumers": [{"project_id": "api", "todo_idx": 1}],
    })


def test_extract_numeric_and_symbolic():
    diff = {"src/XController.java": (
        "+return ResponseEntity.status(HttpStatus.CONFLICT).build();\n"
        "+@ResponseStatus(HttpStatus.CREATED)\n"
        "+return ResponseEntity.badRequest().build();\n"
        "+return ResponseEntity.notFound().build();\n"
        "+return ResponseEntity.status(503).build();\n"
        "+HttpStatus.valueOf(422);\n"
    )}
    found = java._extract_java_status_codes(diff)
    # 409 from HttpStatus.CONFLICT, 201 from CREATED, 400 from badRequest(),
    # 404 from notFound(), 503 numeric, 422 from valueOf.
    assert {409, 201, 400, 404, 503, 422} <= found


def test_extract_response_entity_builders():
    diff = {"src/XController.java": (
        "+return ResponseEntity.ok(body);\n"
        "+return ResponseEntity.created(uri).build();\n"
        "+return ResponseEntity.noContent().build();\n"
        "+return ResponseEntity.accepted().build();\n"
        "+return ResponseEntity.internalServerError().build();\n"
        "+return ResponseEntity.unprocessableEntity().build();\n"
    )}
    found = java._extract_java_status_codes(diff)
    assert {200, 201, 204, 202, 500, 422} <= found


def test_ignores_non_java_files():
    assert java._extract_java_status_codes(
        {"x.ts": "+res.status(404)\n"}
    ) == set()
    # .kt files are out of scope for status-code extraction.
    assert java._extract_java_status_codes(
        {"X.kt": "+call.respond(HttpStatusCode.NotFound)\n"}
    ) == set()


def test_ignores_out_of_range_codes():
    diff = {"src/XController.java": (
        "+int port = 999;\n"
        "+return ResponseEntity.status(700).build();\n"
    )}
    assert java._extract_java_status_codes(diff) == set()


def test_producer_status_present_passes():
    diff = {"src/XController.java": (
        "+@ResponseStatus(HttpStatus.CREATED)\n"
        "+public ResponseEntity<?> create() {\n"
        "+  if (bad) return ResponseEntity.badRequest().build();\n"
        "+  return ResponseEntity.status(HttpStatus.CONFLICT).build();\n"
        "+}\n"
    )}
    verdicts = java.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"src/XController.java": (
        "+@ResponseStatus(HttpStatus.CREATED)\n"
        "+return ResponseEntity.badRequest().build();\n"  # 409 missing
    )}
    sv = [v for v in java.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail
