"""test_contract_finalize_gate — honest end-state when a contract stays unmet.

spec_d70647e5: 6 promised endpoints, backend built 0, repair fixed nothing, yet
the spec shipped `completed`. These pin the gate: in STRICT mode a clean spec with
surviving contract violations is downgraded to `partial_success`; in shadow it only
observes; an already-honest spec is never touched.
"""
from v2.contracts.finalize_gate import (
    contract_downgrade_verdict,
    unbuilt_contracts,
)

_CATCHES = [
    {"reason": "no_registered_producer", "contract_id": "search_users"},
    {"reason": "no_producer_impl", "contract_id": "search_users"},   # dup id
    {"reason": "no_producer_impl", "contract_id": "delete_user"},
    {"reason": "field_drift", "contract_id": "other"},               # not unbuilt
]


def test_unbuilt_contracts_dedupes_and_filters():
    u = unbuilt_contracts(_CATCHES, None)
    assert u == ["delete_user", "search_users"]           # sorted, deduped
    assert "other" not in u                                 # field_drift excluded


def test_residual_counts_only_unbuilt_reasons():
    # a residual row that is UNBUILT counts…
    u = unbuilt_contracts(None, {"residual": [
        {"contract_id": "x", "reason": "no_producer_impl"}]})
    assert u == ["x"]
    # …but a drift/unverifiable residual must NOT (fable must-fix 1: else strict
    # would tell the customer a dynamic route "wasn't built" — a false claim).
    u2 = unbuilt_contracts(None, {"residual": [
        {"contract_id": "dyn", "reason": "unverifiable"},
        {"contract_id": "wep", "reason": "wrong_endpoint"}]})
    assert u2 == []


def test_unverifiable_only_does_not_downgrade(monkeypatch):
    v = contract_downgrade_verdict(
        enforce_result={"resolved": False,
                        "residual": [{"contract_id": "dyn", "reason": "unverifiable"}]},
        audit_catches=[], current_spec_state="completed")
    assert v["downgrade"] is False        # resolved=False alone must NOT trip


def test_strict_downgrades_clean_completed(monkeypatch):
    v = contract_downgrade_verdict(
        enforce_result={"resolved": False, "residual": []},
        audit_catches=_CATCHES, current_spec_state="completed")
    assert v["downgrade"] is True
    assert v["new_state"] == "partial_success"
    assert "search_users" in v["unbuilt"] and "delete_user" in v["unbuilt"]


def test_no_violation_no_downgrade(monkeypatch):
    v = contract_downgrade_verdict(
        enforce_result={"resolved": True, "residual": []}, audit_catches=[],
        current_spec_state="completed")
    assert v["downgrade"] is False


def test_already_honest_state_untouched(monkeypatch):
    for st in ("partial_success", "failed", "completed_unverified",
               "no_changes_needed"):
        v = contract_downgrade_verdict(
            enforce_result={"resolved": False}, audit_catches=_CATCHES,
            current_spec_state=st)
        assert v["downgrade"] is False, st
        assert v["reason"].startswith("not_clean:")
