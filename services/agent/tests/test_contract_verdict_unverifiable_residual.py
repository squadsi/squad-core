import pytest

"""An all-`unverifiable` residual must read as UNVERIFIED, not VIOLATED.

2026-10-19 (Example spec_074ba33c): the finalize contract engine promoted ANY
unrepaired residual to 'violated' regardless of reason (contract_status.py:73-74).
A residual whose only reason was `unverifiable` (repair went unproductive on a
consumer call the extractor couldn't statically resolve — the code was actually
correct) got mislabeled 'Contract violated'. The engine's own rule is
'can't see ≠ violation'. Real breaks (field_drift / route_not_served / …) and
unknown/None reasons still escalate (fail-closed).
"""
import importlib


@pytest.fixture(autouse=True)
def _legacy_verdict_semantics(monkeypatch):
    """These tests pin the LEGACY (pre-tri-state) verdict: UNVERIFIED blocks,
    no_facts rows re-execute, legacy wording. contract-tristate off keeps
    that behaviour reachable; the tri-state default is covered by
    tests/test_contract_tristate.py."""

cs = importlib.import_module("v2.contracts.contract_status")


def _er(*reasons, resolved=False):
    return {"resolved": resolved, "residual": [{"reason": r} for r in reasons]}


def test_all_unverifiable_residual_is_unverified_not_violated():
    assert cs.contract_verdict(_er("unverifiable"), []) == "unverified"
    assert cs.contract_verdict(_er("unverifiable", "unverifiable"), []) == "unverified"


def test_proven_reason_residual_still_violated():
    assert cs.contract_verdict(_er("field_drift"), []) == "violated"
    assert cs.contract_verdict(_er("route_not_served"), []) == "violated"


def test_mixed_residual_escalates_to_violated():
    # one real break among can't-see rows → still violated (fail-closed)
    assert cs.contract_verdict(_er("unverifiable", "field_drift"), []) == "violated"


def test_holds_when_no_residual_and_no_reasons():
    assert cs.contract_verdict({"resolved": True, "residual": []}, []) == "holds"


def test_wrong_endpoint_residual_still_violated():
    # wrong_endpoint is NOT in _PROVEN_REASONS — it only ever blocked via the
    # residual_drift promotion, so it's the reason most at risk from this change.
    assert cs.contract_verdict(_er("wrong_endpoint"), []) == "violated"


def test_mixed_unverifiable_wrong_endpoint_still_violated():
    assert cs.contract_verdict(_er("unverifiable", "wrong_endpoint"), []) == "violated"
