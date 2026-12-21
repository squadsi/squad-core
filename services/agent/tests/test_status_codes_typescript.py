"""P3-T1 (TypeScript adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import typescript as ts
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
    diff = {"src/x.controller.ts": (
        "+res.status(404).json(x)\n"
        "+reply.code(503)\n"
        "+@HttpCode(201)\n"
        "+throw new HttpException('m', 400)\n"
        "+throw new ConflictException()\n"
        "+return new Response(b, { status: 422 })\n"
        "+throw new HttpException('m', HttpStatus.NOT_FOUND)\n"
    )}
    found = ts._extract_ts_status_codes(diff)
    assert {404, 503, 201, 400, 409, 422} <= found  # 409 from ConflictException, 404 from HttpStatus


def test_ignores_non_ts_files():
    assert ts._extract_ts_status_codes({"x.py": "+abort(404)\n"}) == set()


def test_producer_status_present_passes():
    diff = {"src/x.controller.ts": (
        "+@HttpCode(201)\n"
        "+create() {\n"
        "+  throw new HttpException('bad', 400)\n"
        "+  throw new ConflictException()\n"
        "+}\n"
    )}
    verdicts = ts.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"src/x.controller.ts": (
        "+@HttpCode(201)\n"
        "+throw new HttpException('bad', 400)\n"  # 409 missing
    )}
    sv = [v for v in ts.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail
