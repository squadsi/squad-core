"""test_contract_law_block — Gate 3: the executor gets the FULL compiled
contract object (id·version·fingerprint·role·route·request+response fields),
not a route-only slice. Pins the fingerprint (stable + interface-sensitive),
role resolution, and the block's contents.
"""
from v2.contracts import compiler as C
from v2.contracts.schema import Contract


def _contract(**over):
    d = {
        "id": "complete-course",
        "type": "http_api",
        "version": 3,
        "endpoint": {"method": "POST", "path": "/api/course/{id}/complete"},
        "request_body": {"type": "object", "required": ["id"],
                         "properties": {"id": {"type": "string"}}},
        "response_body": {"type": "object", "required": ["completed", "certificateId"],
                          "properties": {"completed": {"type": "boolean"},
                                         "certificateId": {"type": "string"}}},
        "producer": {"project_id": "backend", "todo_idx": 0},
        "consumers": [{"project_id": "frontend", "todo_idx": 1}],
    }
    d.update(over)
    return Contract.from_dict(d)


def test_fingerprint_is_stable_and_short():
    c = _contract()
    fp = C.contract_fingerprint(c)
    assert fp == C.contract_fingerprint(_contract())   # deterministic
    assert len(fp) == 12 and all(ch in "0123456789abcdef" for ch in fp)


def test_fingerprint_changes_on_interface_change_but_not_version():
    base = C.contract_fingerprint(_contract())
    assert C.contract_fingerprint(_contract(version=99)) == base   # version-independent
    assert C.contract_fingerprint(
        _contract(endpoint={"method": "GET", "path": "/api/course/{id}/complete"})) != base
    assert C.contract_fingerprint(
        _contract(response_body={"type": "object", "required": ["completedCourses"],
                                 "properties": {"completedCourses": {"type": "array"}}})) != base


def test_party_role_resolves_producer_consumer_none():
    c = _contract()
    assert C.party_role(c, "backend") == "producer"
    assert C.party_role(c, "frontend") == "consumer"
    assert C.party_role(c, "unrelated") is None


def test_law_block_carries_the_full_object():
    c = _contract()
    block = C.contract_law_block(c, "producer")
    assert "complete-course" in block            # contract id
    assert "version 3" in block                  # version
    assert C.contract_fingerprint(c) in block    # fingerprint
    assert "PRODUCER" in block                    # role
    assert "POST /api/course/{id}/complete" in block   # route
    assert "id:" in block                         # required request field
    assert "completed" in block and "certificateId" in block   # response fields


def test_law_block_empty_for_non_http():
    c = _contract(type="event", endpoint={"method": "GET", "path": "/"})
    assert C.contract_law_block(c, "producer") == ""


def test_request_types_compiled():
    c = _contract(request_body={"type": "object", "required": ["id", "amount"],
                                "properties": {"id": {"type": "string"},
                                               "amount": {"type": "integer"}}})
    rt = C.compile_request_types(c)
    assert set(rt["fields"]) == {"id", "amount"}
    assert "Request" in rt["typescript"] and "RequestDto" in rt["csharp"]


def test_law_block_has_fingerprint_and_invalid_escape():
    c = _contract()
    block = C.contract_law_block(c, "producer")
    assert C.contract_fingerprint(c) in block
    assert "CONTRACT_INVALID" in block           # escape-hatch instruction present


def test_type_directive_stamps_fingerprint_for_planner():
    c = _contract()
    d = C.contract_type_directive(c)
    assert "CONTRACT FINGERPRINT" in d and C.contract_fingerprint(c) in d
