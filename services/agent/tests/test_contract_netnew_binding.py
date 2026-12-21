"""P2.6 of the contract-100% program (2026-07-22): a NET-NEW cross-project
contracted endpoint is a BINDING promise, even if grounding tagged it 'invented'.

OTP incident: the frontend depended on POST /account/verify-otp; the backend
never built it. The contract was tagged grounding='invented' (verify-otp is
net-new → absent from the OLD backend code), and audit_producer_implementation
SKIPPED invented contracts — so the 'promise never built' catch never fired and
the divergence shipped a merge-blocked-but-broken feature via a different path.
Now the never-built check honors the promise; the positive-evidence guard still
prevents false catches on unparsed producers.
"""
from v2.contracts.contract_registry import audit_producer_implementation
from v2.contracts.resolve import _cmp_key

# Real consumer demand for verify-otp (the frontend calls it).
_DEMAND = {("POST", _cmp_key("/account/verify-otp"))}

_VERIFY_OTP = {
    "id": "verify_otp",
    "type": "http_api",
    "status": "locked",
    "grounding": "invented",  # net-new → not in the OLD backend code
    "endpoint": {"method": "POST", "path": "/account/verify-otp"},
    "producer": {"project_id": "proj_api", "todo_idx": 0},
    "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
}


def test_promised_but_unbuilt_netnew_endpoint_is_caught():
    # backend delivered authenticate-otp but NOT the promised verify-otp, and a
    # consumer DEMANDS verify-otp → the invented tag must NOT disarm the catch.
    index = {"proj_api": {("POST", "/account/authenticate-otp")}}
    out = audit_producer_implementation(
        contracts=[_VERIFY_OTP], producer_routes_by_project=index,
        consumer_demand=_DEMAND)
    assert out["checked"] == 1
    reasons = [c["reason"] for c in out["catches"]]
    assert "no_producer_impl" in reasons


def test_promised_and_built_netnew_endpoint_is_clean():
    index = {"proj_api": {("POST", "/account/verify-otp")}}
    out = audit_producer_implementation(
        contracts=[_VERIFY_OTP], producer_routes_by_project=index,
        consumer_demand=_DEMAND)
    assert out["catches"] == []


def test_invented_with_NO_consumer_demand_stays_skipped():
    # A true hallucination nobody calls (founder 2026-07-13 'no garbage
    # contracts') → no demand → skipped, never blocks.
    index = {"proj_api": {("POST", "/account/authenticate-otp")}}
    out = audit_producer_implementation(
        contracts=[_VERIFY_OTP], producer_routes_by_project=index,
        consumer_demand=set())
    assert out["checked"] == 0 and out["catches"] == []


def test_unparsed_producer_never_fabricates_a_catch():
    # positive-evidence only: empty index for the producer → no violation
    out = audit_producer_implementation(
        contracts=[_VERIFY_OTP], producer_routes_by_project={},
        consumer_demand=_DEMAND)
    assert out["catches"] == []
