"""P3-T1 (PHP adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import php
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
    diff = {"app/Http/Controllers/XController.php": (
        "+abort(409);\n"
        "+return response()->json($x, 400);\n"
        "+$r->setStatusCode(201);\n"
        "+http_response_code(503);\n"
        "+return new JsonResponse($x, 422);\n"
        "+return response($x, 404);\n"
        "+return new Response('', Response::HTTP_CONFLICT);\n"
        "+throw new HttpException(Response::HTTP_NOT_FOUND);\n"
    )}
    found = php._extract_php_status_codes(diff)
    # 409 from abort + Response::HTTP_CONFLICT, 404 from response() + HTTP_NOT_FOUND
    assert {409, 400, 201, 503, 422, 404} <= found


def test_ignores_non_php_files():
    assert php._extract_php_status_codes({"x.ts": "+res.status(404)\n"}) == set()


def test_extract_only_valid_range():
    # 999 is out of range; 200 is in range.
    found = php._extract_php_status_codes(
        {"x.php": "+abort(999);\n+$r->setStatusCode(200);\n"},
    )
    assert 999 not in found
    assert 200 in found


def test_producer_status_present_passes():
    diff = {"app/Http/Controllers/XController.php": (
        "+Route::post('/v1/x', [XController::class, 'create']);\n"
        "+public function create() {\n"
        "+  $r->setStatusCode(201);\n"
        "+  abort(400);\n"
        "+  throw new ConflictHttpException(Response::HTTP_CONFLICT);\n"
        "+}\n"
    )}
    verdicts = php.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"app/Http/Controllers/XController.php": (
        "+Route::post('/v1/x', [XController::class, 'create']);\n"
        "+$r->setStatusCode(201);\n"
        "+abort(400);\n"  # 409 missing
    )}
    sv = [v for v in php.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail


def test_no_expected_statuses_no_advisory_verdict():
    contract = Contract.from_dict({
        "id": "c", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "response_status": 200, "error_statuses": [],
        "producer": {"project_id": "web", "todo_idx": 0},
        "consumers": [{"project_id": "api", "todo_idx": 1}],
    })
    diff = {"app/Http/Controllers/XController.php": (
        "+Route::get('/v1/x', [XController::class, 'index']);\n"
    )}
    verdicts = php.verify_producer(contract, diff)
    assert [v for v in verdicts if v.check == "status_codes_declared"] == []
