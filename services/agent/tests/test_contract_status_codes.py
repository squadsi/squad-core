"""Tests for P3-T1: advisory status-code conformance (Python adapter)
and the advisory-verdict roll-up in verify_todo_against_contracts.

Pins the guarantee that a new richness check ships SHADOW: it is
recorded + measurable but NEVER flips ok/block, while a real endpoint
failure still blocks.
"""
from __future__ import annotations

from v2.contracts import python
from v2.contracts.schema import Contract
from v2.contracts.verifier import verify_todo_against_contracts


def _contract_wire() -> dict:
    return {
        "id": "c1", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/v1/x"},
        "response_status": 201,
        "error_statuses": [400, 409],
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "web", "todo_idx": 1}],
    }


# ── status-code extraction ────────────────────────────────────────────
def test_extract_status_codes_across_idioms():
    diff = {
        "api/x.py": (
            "+@router.post('/v1/x', status_code=201)\n"
            "+def x():\n"
            "+    raise HTTPException(status_code=400)\n"
            "+    abort(409)\n"
            "+    return Response(status=status.HTTP_404_NOT_FOUND)\n"
            "+    return jsonify(err), 422\n"
        )
    }
    found = python._extract_python_status_codes(diff)
    assert {201, 400, 409, 404, 422} <= found


def test_extract_ignores_non_python_and_out_of_range():
    diff = {"web/x.ts": "+const s = 201;\n", "api/y.py": "+x = 999\n+n = 12\n"}
    found = python._extract_python_status_codes(diff)
    assert found == set()  # .ts skipped; 999/12 out of 100-599 or not a status idiom


# ── verify_producer emits an advisory status verdict ──────────────────
def test_producer_status_all_present_passes():
    contract = Contract.from_dict(_contract_wire())
    diff = {"api/x.py": (
        "+@router.post('/v1/x', status_code=201)\n"
        "+def x():\n"
        "+    raise HTTPException(status_code=400)\n"
        "+    raise HTTPException(status_code=409)\n"
    )}
    verdicts = python.verify_producer(contract, diff)
    status_v = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(status_v) == 1
    assert status_v[0].advisory is True
    assert status_v[0].passed is True


def test_producer_status_missing_flags_advisory_fail():
    contract = Contract.from_dict(_contract_wire())
    diff = {"api/x.py": (
        "+@router.post('/v1/x', status_code=201)\n"
        "+def x():\n"
        "+    raise HTTPException(status_code=400)\n"  # 409 missing
    )}
    verdicts = python.verify_producer(contract, diff)
    status_v = [v for v in verdicts if v.check == "status_codes_declared"][0]
    assert status_v.advisory is True
    assert status_v.passed is False
    assert "409" in status_v.detail


def test_no_expected_statuses_emits_no_status_verdict():
    # Only a default-200 success, no errors → nothing explicit to check.
    contract = Contract.from_dict({
        "id": "c2", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/y"},
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "web", "todo_idx": 1}],
    })
    diff = {"api/y.py": "+@router.get('/v1/y')\n+def y():\n+    return []\n"}
    verdicts = python.verify_producer(contract, diff)
    assert not any(v.check == "status_codes_declared" for v in verdicts)


# ── the roll-up: advisory NEVER flips ok; real failure does ───────────
_PROJ = {"id": "api", "settings": {"languages": ["python"]}}


def test_advisory_status_miss_does_not_flip_ok():
    diff = {"api/x.py": (
        "+@router.post('/v1/x', status_code=201)\n"
        "+def x():\n"
        "+    raise HTTPException(status_code=400)\n"  # 409 missing → advisory fail
    )}
    r = verify_todo_against_contracts(
        contracts=[_contract_wire()], todo_idx=0, project=_PROJ, diff_files=diff,
    )
    assert r.ok is True  # endpoint registered; only advisory status failed
    status_v = [v for v in r.verdicts if v.get("check") == "status_codes_declared"]
    assert status_v and status_v[0]["advisory"] is True
    assert status_v[0]["passed"] is False


def test_real_endpoint_failure_still_blocks():
    diff = {"api/x.py": "+def unrelated():\n+    return 1\n"}  # no route registered
    r = verify_todo_against_contracts(
        contracts=[_contract_wire()], todo_idx=0, project=_PROJ, diff_files=diff,
    )
    assert r.ok is False  # endpoint_registered is non-advisory
    assert any(
        v.get("check") == "endpoint_registered" and not v.get("passed")
        for v in r.verdicts
    )
