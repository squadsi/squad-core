"""P3-T1 (Go adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import go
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
    diff = {"handler.go": (
        "+c.JSON(http.StatusBadRequest, gin.H{\"e\": err})\n"
        "+w.WriteHeader(http.StatusConflict)\n"
        "+c.AbortWithStatus(404)\n"
        "+c.Status(http.StatusNoContent)\n"
        "+c.JSON(201, payload)\n"
        "+w.WriteHeader(http.StatusInternalServerError)\n"
    )}
    found = go._extract_go_status_codes(diff)
    # 400 + 409 symbolic, 404 numeric, 204 symbolic, 201 numeric, 500 symbolic
    assert {400, 409, 404, 204, 201, 500} <= found


def test_ignores_non_go_files():
    assert go._extract_go_status_codes({"x.py": "+abort(404)\n"}) == set()


def test_producer_status_present_passes():
    diff = {"handler.go": (
        "+func Create(c *gin.Context) {\n"
        "+  c.JSON(http.StatusCreated, obj)\n"
        "+  c.JSON(http.StatusBadRequest, gin.H{\"e\": 1})\n"
        "+  w.WriteHeader(http.StatusConflict)\n"
        "+}\n"
    )}
    verdicts = go.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"handler.go": (
        "+c.JSON(http.StatusCreated, obj)\n"
        "+c.JSON(http.StatusBadRequest, gin.H{\"e\": 1})\n"  # 409 missing
    )}
    sv = [v for v in go.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail
