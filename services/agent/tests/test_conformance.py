"""test_conformance — Gate 4: one structured conformance verifier + the
dto_mismatch→field_drift catch mapping that makes within-spec field drift RED.
"""
from types import SimpleNamespace as F

from v2.contracts import conformance as cf

_CONTRACT = {
    "id": "c1", "type": "http_api", "version": 1,
    "endpoint": {"method": "POST", "path": "/api/x"},
    "response_body": {"type": "object", "required": ["completed", "certificateId"],
                      "properties": {"completed": {"type": "boolean"},
                                     "certificateId": {"type": "string"}}},
    "producer": {"project_id": "be", "todo_idx": 0},
    "consumers": [{"project_id": "fe", "todo_idx": 1}],
}


def test_clean_when_both_sides_built():
    v = cf.verify_contract_conformance(
        _CONTRACT,
        producer_facts=[F(method="POST", url="/api/x")],
        consumer_facts=[F(method="POST", url="/api/x")])
    assert v == []


def test_missing_producer_and_consumer():
    v = cf.verify_contract_conformance(_CONTRACT, producer_facts=[], consumer_facts=[])
    kinds = {x["kind"] for x in v}
    assert "CONTRACT_MISSING_PRODUCER" in kinds
    assert "CONTRACT_MISSING_CONSUMER" in kinds


def test_none_side_not_checked():
    # a side we have no facts for is not a violation
    v = cf.verify_contract_conformance(_CONTRACT,
                                       producer_facts=[F(method="POST", url="/api/x")])
    assert v == []


def test_fingerprint_mismatch():
    v = cf.verify_contract_conformance(_CONTRACT, expect_fingerprint="deadbeef")
    assert any(x["kind"] == "CONTRACT_FINGERPRINT_MISMATCH" for x in v)


def test_response_field_missing():
    v = cf.verify_contract_conformance(
        _CONTRACT,
        producer_facts=[F(method="POST", url="/api/x")],
        producer_response_fields={"completed"})   # certificateId missing
    assert any(x["kind"] == "CONTRACT_RESPONSE_FIELD_MISSING" for x in v)


def test_dto_mismatches_to_field_drift_catches():
    # real code-vs-code drift → blocking field_drift catch
    catches = cf.dto_mismatches_to_catches(
        [{"contract_id": "c1", "source": "diff_vs_diff", "consumer_only": ["certId"]}])
    assert catches and catches[0]["reason"] == "field_drift"
    assert catches[0]["contract_id"] == "c1"
    # these are the shape contract_status.contracts_ok blocks on
    from v2.contracts.contract_status import contracts_ok
    assert contracts_ok({}, catches) is False


def test_underdeclared_treaty_does_not_block():
    # bare contract_treaty (consumer reads a field the treaty under-declared) is
    # a routine FP — must NOT turn the PR RED
    assert cf.dto_mismatches_to_catches(
        [{"contract_id": "c1", "source": "contract_treaty",
          "consumer_only": ["certId"]}]) == []
