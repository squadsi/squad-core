"""test_plan_gate — Gate 2: deterministic plan-time contract check. Pins the
binding→contract comparison (method/path/response-field drift + missing binding),
the directive, and the shadow/strict gate.
"""
from v2.contracts import plan_gate as pg

_CONTRACT = {
    "id": "complete-course", "type": "http_api", "version": 1,
    "endpoint": {"method": "POST", "path": "/api/course/{id}/complete"},
    "response_body": {"type": "object", "required": ["completed", "certificateId"],
                      "properties": {"completed": {"type": "boolean"},
                                     "certificateId": {"type": "string"}}},
    "producer": {"project_id": "backend", "todo_idx": 0},
    "consumers": [{"project_id": "frontend", "todo_idx": 1}],
}


def _plan(binding):
    mp = {"files_to_modify": [{"path": "x", "reason": "y"}]}
    if binding is not None:
        mp["contract_bindings"] = [binding]
    return {"machine_plan": mp}


def _find(plan, monkeypatch):
    # bypass durable loading — feed the contract directly
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "test"))
    return pg.find_plan_contract_violations(
        session={}, spec=None, plan_obj=plan, project_id="backend", todo_idx=0)


def test_clean_binding_no_violation(monkeypatch):
    v = _find(_plan({"contract_id": "complete-course", "role": "producer",
                     "method": "POST", "path": "/api/course/{id}/complete",
                     "response_fields": ["completed", "certificateId"]}), monkeypatch)
    assert v == []


def test_method_and_path_drift(monkeypatch):
    v = _find(_plan({"contract_id": "complete-course", "role": "producer",
                     "method": "GET", "path": "/api/course/{id}/done",
                     "response_fields": ["completed", "certificateId"]}), monkeypatch)
    kinds = {x["kind"] for x in v}
    assert "CONTRACT_METHOD_DRIFT" in kinds
    assert "CONTRACT_PATH_DRIFT" in kinds


def test_missing_response_field(monkeypatch):
    v = _find(_plan({"contract_id": "complete-course", "role": "producer",
                     "method": "POST", "path": "/api/course/{id}/complete",
                     "response_fields": ["completed"]}), monkeypatch)
    assert any(x["kind"] == "CONTRACT_RESPONSE_FIELD_MISSING" for x in v)


def test_missing_binding_entirely(monkeypatch):
    v = _find(_plan(None), monkeypatch)
    assert any(x["kind"] == "CONTRACT_BINDING_MISSING" for x in v)


def test_directive_names_each_drift():
    d = pg.plan_drift_directive([
        {"contract_id": "c1", "kind": "CONTRACT_METHOD_DRIFT",
         "expected": "POST", "got": "GET"}])
    assert "CONTRACT_METHOD_DRIFT" in d and "c1" in d and "POST" in d


def test_enforce_returns_directive_on_drift(monkeypatch):
    # direct enforcement: drift always yields the re-plan directive
    monkeypatch.setattr(pg, "find_plan_contract_violations",
                        lambda **k: [{"contract_id": "c", "kind": "CONTRACT_METHOD_DRIFT",
                                      "expected": "POST", "got": "GET"}])
    out = pg.enforce(session={}, spec=None, plan_obj={}, project_id="p")
    assert out and "contract-drift repair" in out


def test_enforce_none_when_no_violations(monkeypatch):
    monkeypatch.setattr(pg, "find_plan_contract_violations", lambda **k: [])
    assert pg.enforce(session={}, spec=None, plan_obj={}, project_id="p") is None


def test_fingerprint_mismatch_flagged(monkeypatch):
    from v2.contracts import compiler as C
    from v2.contracts.schema import Contract
    good_fp = C.contract_fingerprint(Contract.from_dict(_CONTRACT))
    v = _find(_plan({"contract_id": "complete-course", "role": "producer",
                     "method": "POST", "path": "/api/course/{id}/complete",
                     "response_fields": ["completed", "certificateId"],
                     "fingerprint": "deadbeef00"}), monkeypatch)
    assert any(x["kind"] == "CONTRACT_FINGERPRINT_MISMATCH" for x in v)
    # correct fingerprint → no mismatch
    v2 = _find(_plan({"contract_id": "complete-course", "role": "producer",
                      "method": "POST", "path": "/api/course/{id}/complete",
                      "response_fields": ["completed", "certificateId"],
                      "fingerprint": good_fp}), monkeypatch)
    assert not any(x["kind"] == "CONTRACT_FINGERPRINT_MISMATCH" for x in v2)


def test_contract_acceptance_criteria(monkeypatch):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "t"))
    crit = pg.contract_acceptance_criteria(session={}, spec=None,
                                           project_id="backend", todo_idx=0)
    assert crit and "complete-course" in crit[0]
    assert "POST /api/course/{id}/complete" in crit[0]
    assert "completed" in crit[0] and "certificateId" in crit[0]


# ── 2026-09-13: auto-fill a MISSING binding from the contract (sync-hang root) ──
# The planner reliably fails to echo a verbatim fingerprint for a multi-party
# contract → CONTRACT_BINDING_MISSING → infinite re-plan → runaway → hang
# (Example sync request, 6× today). enforce() now fills the missing binding from
# the contract the pipeline already holds, so the hang can't happen; a PROVIDED
# drifting binding is still caught.

def _enforce(plan, monkeypatch, project_id="backend", todo_idx=0):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "test"))
    return pg.enforce(session={}, spec=None, plan_obj=plan,
                      project_id=project_id, todo_idx=todo_idx)


def test_autofill_fills_missing_binding_from_contract(monkeypatch):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "test"))
    plan = _plan(None)
    n = pg.autofill_missing_bindings(session={}, spec=None, plan_obj=plan,
                                     project_id="backend", todo_idx=0)
    assert n == 1
    b = plan["machine_plan"]["contract_bindings"][0]
    assert b["contract_id"] == "complete-course" and b["role"] == "producer"
    assert b["method"] == "POST" and b["path"] == "/api/course/{id}/complete"
    assert b["autofilled"] is True
    assert set(b["response_fields"]) == {"completed", "certificateId"}


def test_enforce_no_replan_when_binding_missing_is_autofilled(monkeypatch):
    # THE sync-hang fix: a plan with NO binding must NOT trigger a re-plan directive
    assert _enforce(_plan(None), monkeypatch) is None


def test_autofill_leaves_a_provided_drifting_binding_to_be_caught(monkeypatch):
    # a planner-PROVIDED binding that drifts is NOT overwritten → still re-planned
    directive = _enforce(_plan({"contract_id": "complete-course", "role": "producer",
                                "method": "GET", "path": "/api/course/{id}/WRONG",
                                "response_fields": ["completed", "certificateId"]}),
                         monkeypatch)
    assert directive is not None
    assert "CONTRACT_PATH_DRIFT" in directive or "PATH_DRIFT" in directive


def test_autofill_noop_when_todo_not_party(monkeypatch):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "test"))
    plan = _plan(None)
    # a project that isn't the producer or a consumer → nothing to bind
    n = pg.autofill_missing_bindings(session={}, spec=None, plan_obj=plan,
                                     project_id="unrelated-proj", todo_idx=9)
    assert n == 0
    assert not plan["machine_plan"].get("contract_bindings")


# ── fable tweaks: fingerprint copy-noise reconcile, per-contract isolation ──

def test_fingerprint_copy_noise_is_reconciled_no_replan(monkeypatch):
    # provided binding: method/path/fields all correct, only the fingerprint
    # mis-copied (the LLM's actual weakness) → must NOT re-plan; fp overwritten.
    plan = _plan({"contract_id": "complete-course", "role": "producer",
                  "method": "POST", "path": "/api/course/{id}/complete",
                  "response_fields": ["completed", "certificateId"],
                  "fingerprint": "WRONG-HASH"})
    assert _enforce(plan, monkeypatch) is None
    b = plan["machine_plan"]["contract_bindings"][0]
    assert b["fingerprint"] != "WRONG-HASH" and b.get("fingerprint_reconciled") is True


def test_genuine_path_drift_still_caught_even_with_bad_fingerprint(monkeypatch):
    # wrong PATH + wrong fingerprint → NOT copy-noise → drift directive still fires
    d = _enforce(_plan({"contract_id": "complete-course", "role": "producer",
                        "method": "POST", "path": "/api/course/{id}/WRONG",
                        "response_fields": ["completed", "certificateId"],
                        "fingerprint": "WRONG-HASH"}), monkeypatch)
    assert d is not None and "PATH_DRIFT" in d


def test_autofill_idempotent_no_duplicate_entries(monkeypatch):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT], "test"))
    plan = _plan(None)
    pg.autofill_missing_bindings(session={}, spec=None, plan_obj=plan, project_id="backend", todo_idx=0)
    pg.autofill_missing_bindings(session={}, spec=None, plan_obj=plan, project_id="backend", todo_idx=0)
    assert len(plan["machine_plan"]["contract_bindings"]) == 1


_CONTRACT_B = {
    "id": "list-courses", "type": "http_api", "version": 1,
    "endpoint": {"method": "GET", "path": "/api/courses"},
    "response_body": {"type": "object", "required": ["items"],
                      "properties": {"items": {"type": "array"}}},
    "producer": {"project_id": "backend", "todo_idx": 0},
    "consumers": [{"project_id": "frontend", "todo_idx": 1}],
}


def test_partial_echo_fills_only_the_omitted_contract(monkeypatch):
    from v2.contracts import route_lock as rl
    monkeypatch.setattr(rl, "load_contracts_durable", lambda *a, **k: ([_CONTRACT, _CONTRACT_B], "t"))
    # planner echoed A (complete-course) but OMITTED B (list-courses)
    plan = _plan({"contract_id": "complete-course", "role": "producer",
                  "method": "POST", "path": "/api/course/{id}/complete",
                  "response_fields": ["completed", "certificateId"]})
    n = pg.autofill_missing_bindings(session={}, spec=None, plan_obj=plan, project_id="backend", todo_idx=0)
    assert n == 1
    ids = {b["contract_id"] for b in plan["machine_plan"]["contract_bindings"]}
    assert ids == {"complete-course", "list-courses"}
    b_filled = next(b for b in plan["machine_plan"]["contract_bindings"] if b["contract_id"] == "list-courses")
    assert b_filled.get("autofilled") is True
