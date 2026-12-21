"""P3.8 of the contract-100% program (2026-07-22): prevent-by-construction for
the ROUTE surface.

The Tier-3 compiler pinned response FIELD NAMES so the two repos can't diverge
on the body. But the OTP class diverges on the ROUTE itself (backend built
authenticate-otp; frontend called verify-otp). compile_endpoint_directive pins
the contract's ONE canonical (method, path) as a character-exact directive for
BOTH sides + a shared constant, so both repos build the endpoint from one source
of truth (with route_lock binding the emitted route to the same literal).
"""
from v2.contracts.compiler import (
    compile_endpoint_directive,
    contract_type_directive,
)
from v2.contracts.schema import Contract


def _c(cid, method, path, ctype="http_api", response=None):
    d = {
        "id": cid, "type": ctype, "status": "locked",
        "endpoint": {"method": method, "path": path},
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
    }
    if response:
        d["response_body"] = response
    return Contract.from_dict(d)


def test_route_directive_pins_exact_method_and_path():
    d = compile_endpoint_directive(_c("verify_otp", "POST", "/account/verify-otp"))
    assert "POST /account/verify-otp" in d
    assert "PRODUCER" in d and "CONSUMER" in d
    # offers a shared constant both repos can mirror
    assert "VERIFY_OTP = '/account/verify-otp'" in d


def test_route_only_contract_still_emits_directive():
    # no response body → the OLD compiler emitted nothing; now the ROUTE alone
    # produces a directive.
    d = contract_type_directive(_c("verify_otp", "POST", "/account/verify-otp"))
    assert "POST /account/verify-otp" in d


def test_endpointless_or_nonhttp_is_empty():
    # endpoint-less default (GET /) → nothing
    c = Contract.from_dict({
        "id": "x", "type": "shared_dto",
        "producer": {"project_id": "q", "todo_idx": 0},
        "consumers": [{"project_id": "p", "todo_idx": 1}]})
    assert compile_endpoint_directive(c) == ""
    # non-HTTP type → nothing even with a path
    assert compile_endpoint_directive(_c("y", "POST", "/z", ctype="event")) == ""


def test_route_and_response_both_present_when_typed():
    resp = {"type": "object", "properties": {"token": {"type": "string"}},
            "required": ["token"]}
    d = contract_type_directive(_c("verify_otp", "POST", "/account/verify-otp",
                                   response=resp))
    assert "POST /account/verify-otp" in d      # route
    assert "RESPONSE TYPE" in d and "token" in d  # response fields


def test_producer_directive_is_framework_aware_no_double_prefix():
    # 2026-07-23 founder bug: the LAW told the producer to emit the FULL path in
    # the method attribute → `[HttpPost("/account/authenticate-otp")]` under
    # `[Route("Account")]` = double /account. The directive must instead tell it
    # to put only the remaining segment and never repeat the controller prefix.
    d = compile_endpoint_directive(_c("otp", "POST", "/account/authenticate-otp"))
    assert "NEVER repeat the prefix" in d
    assert 'HttpPost("authenticate-otp")' in d       # relative segment, not full path
    assert "Do NOT add any OTHER endpoint" in d       # consumer: no invented extras
