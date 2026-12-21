"""The finalize contract receipt must record WHICH residual contract(s) stayed
in violation — not just the count.

Before this fix the event logged `xspec_enforce_residual: <int>` only, so a real
violation (found 2026-10-19 on an Example cert-export spec) gave no way to see
which contract / endpoint / reason drifted without hand-querying the registry.
The event now carries `xspec_enforce_residual_detail` built by
`_xspec_residual_detail`, whose whitelist matches the ACTUAL residual-row schema
(= raw drift rows from contract_registry). These are BEHAVIORAL tests on that
helper against realistic drift-row fixtures (a prior source-grep version missed
a wrong-schema whitelist — fable review 2026-10-19)."""
from v2.contracts.residual_detail import (
    xspec_residual_detail as _xspec_residual_detail,
)


def _consumer_drift_row():
    # Shape of a real residual row (contract_registry drift builders).
    return {
        "contract_id": "granted_certificates_by_course",
        "side": "consumer",
        "party_key": "proj_858f9245fd99",
        "reason": "unverifiable",
        "unverifiable": True,
        "no_facts": True,
        "param_only": False,
        "treaty_endpoint": "GET /api/report/grantedcertificates/{certificateId}",
        "emitted_endpoint": "",
        "directive": "x" * 5000,  # bulky — must be excluded
    }


def test_detail_surfaces_contract_and_endpoint_and_reason():
    d = _xspec_residual_detail([_consumer_drift_row()])
    assert len(d) == 1
    row = d[0]
    assert row["contract_id"] == "granted_certificates_by_course"
    assert row["reason"] == "unverifiable"
    assert row["side"] == "consumer"
    # the endpoint the contract expected — the field the PR's whole point is to surface
    assert row["treaty_endpoint"].startswith("GET /api/report/grantedcertificates")
    assert row["no_facts"] == "True"


def test_bulky_directive_excluded():
    d = _xspec_residual_detail([_consumer_drift_row()])
    assert "directive" not in d[0]
    # nothing in the row exceeds the 200-char cap
    assert all(len(v) <= 200 for v in d[0].values())


def test_enforce_crashed_row_keeps_error():
    d = _xspec_residual_detail([{"reason": "enforce_crashed", "contract_id": "",
                                 "error": "boom traceback"}])
    assert d[0]["reason"] == "enforce_crashed"
    assert d[0]["error"] == "boom traceback"


def test_field_drift_row_shape():
    d = _xspec_residual_detail([{"contract_id": "c1", "side": "producer",
                                 "reason": "field_drift", "party_key": "pA"}])
    assert d[0] == {"contract_id": "c1", "side": "producer",
                    "reason": "field_drift", "party_key": "pA"}


def test_cap_20_rows_and_non_dicts_skipped():
    rows = [{"contract_id": f"c{i}", "reason": "unverifiable"} for i in range(30)]
    rows.append("not-a-dict")  # must be skipped, never raise
    d = _xspec_residual_detail(rows)
    assert len(d) == 20


def test_empty_and_none_safe():
    assert _xspec_residual_detail([]) == []
    assert _xspec_residual_detail(None) == []
