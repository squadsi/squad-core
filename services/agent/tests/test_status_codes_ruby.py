"""P3-T1 (Ruby adapter): advisory status-code conformance. No DB."""
from __future__ import annotations

from v2.contracts import ruby
from v2.contracts.schema import Contract


def _contract() -> Contract:
    return Contract.from_dict({
        "id": "c", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/v1/x"},
        "response_status": 201, "error_statuses": [400, 409],
        "producer": {"project_id": "web", "todo_idx": 0},
        "consumers": [{"project_id": "api", "todo_idx": 1}],
    })


def test_extract_symbolic_and_numeric():
    diff = {"app/controllers/x_controller.rb": (
        "+render json: x, status: :conflict\n"        # 409
        "+render status: 400\n"                        # 400
        "+head :no_content\n"                          # 204
        "+render json: y, status: :created\n"          # 201
        "+render json: z, status: 422\n"               # 422
        "+head :unprocessable_entity\n"                # 422
    )}
    found = ruby._extract_ruby_status_codes(diff)
    assert {409, 400, 204, 201, 422} <= found


def test_ignores_non_ruby_files():
    assert ruby._extract_ruby_status_codes({"x.py": "+abort(404)\n"}) == set()


def test_out_of_range_symbol_ignored():
    # Unknown symbol maps to nothing; bogus numeric out of 100-599 dropped.
    diff = {"app/x.rb": "+status: :teapot\n+status: 999\n"}
    assert ruby._extract_ruby_status_codes(diff) == set()


def test_producer_status_present_passes():
    diff = {"app/controllers/x_controller.rb": (
        "+def create\n"
        "+  render json: obj, status: :created\n"      # 201
        "+  render json: e, status: :bad_request\n"    # 400
        "+  render json: c, status: :conflict\n"       # 409
        "+end\n"
    )}
    verdicts = ruby.verify_producer(_contract(), diff)
    sv = [v for v in verdicts if v.check == "status_codes_declared"]
    assert len(sv) == 1 and sv[0].advisory is True and sv[0].passed is True


def test_producer_status_missing_flags_advisory():
    diff = {"app/controllers/x_controller.rb": (
        "+render json: obj, status: :created\n"        # 201 ok
        "+render status: 400\n"                        # 400 ok; 409 missing
    )}
    sv = [v for v in ruby.verify_producer(_contract(), diff)
          if v.check == "status_codes_declared"][0]
    assert sv.advisory is True and sv.passed is False and "409" in sv.detail
