"""2026-07-23 founder directive: the cross-repo contract is produced BEFORE any
execution, so the executor must build the contracted route right the FIRST time
(prevent-by-construction) — not diverge and be caught/re-done at finalize.
_contract_law_for_executor prepends the exact route as LAW to the executor task.
"""
import inspect

import claude_runner as cr


def _spec(monkeypatch, contracts):
    import v2.spec as vs
    monkeypatch.setattr(vs, "get_spec", lambda sid: {"contracts": contracts})


_C = {
    "id": "otp_req", "type": "http_api",
    "endpoint": {"method": "POST", "path": "/account/authenticate-otp"},
    "producer": {"project_id": "proj_api", "todo_id": "t0"},
    "consumers": [{"project_id": "proj_panel", "todo_id": "t1"}],
}


def test_producer_repo_gets_exact_route_law(monkeypatch):
    _spec(monkeypatch, [_C])
    law = cr._contract_law_for_executor({"spec_id": "s"}, "proj_api")
    assert "POST /account/authenticate-otp" in law
    assert "NON-NEGOTIABLE" in law and "FIRST" in law


def test_consumer_repo_gets_law(monkeypatch):
    _spec(monkeypatch, [_C])
    assert "authenticate-otp" in cr._contract_law_for_executor({"spec_id": "s"}, "proj_panel")


def test_unrelated_repo_gets_nothing(monkeypatch):
    _spec(monkeypatch, [_C])
    assert cr._contract_law_for_executor({"spec_id": "s"}, "proj_other") == ""


def test_no_spec_or_no_contracts_is_empty(monkeypatch):
    _spec(monkeypatch, [])
    assert cr._contract_law_for_executor({"spec_id": "s"}, "proj_api") == ""
    assert cr._contract_law_for_executor({}, "proj_api") == ""


def test_never_raises_on_junk(monkeypatch):
    _spec(monkeypatch, ["not-a-dict", {"no": "endpoint"}])
    assert cr._contract_law_for_executor({"spec_id": "s"}, "proj_api") == ""


def test_injection_wired_into_run_claude_code():
    src = inspect.getsource(cr.run_claude_code)
    assert "_contract_law_for_executor" in src
    assert "task = _contract_law + task" in src


def test_sibling_endpoints_block_mimicry(monkeypatch):
    # inject a fake atlas.db so the import inside _sibling_endpoints_block picks
    # it up without triggering atlas/__init__ (langchain) in the test env.
    import sys
    import types
    fake = types.ModuleType("atlas.db")
    fake.producer_routes_for = lambda t, workspace_id, project_id, limit=200: [
        {"method": "POST", "path": "/account/signin"},
        {"method": "POST", "path": "/account/2facheck"},
        {"method": "POST", "path": "/account/signin"},   # dup → deduped
        {"method": "GET", "path": "/account/confirmemail"},
    ]
    monkeypatch.setitem(sys.modules, "atlas.db", fake)
    b = cr._sibling_endpoints_block("t", "w", "p")
    assert "EXISTING ENDPOINTS" in b
    assert "POST /account/signin" in b
    assert "GET /account/confirmemail" in b
    assert b.count("/account/signin") == 1          # deduped
    assert "match their" in b or "SAME way" in b     # the mimicry instruction


def test_sibling_block_empty_on_no_atlas(monkeypatch):
    import sys
    import types
    fake = types.ModuleType("atlas.db")
    fake.producer_routes_for = lambda *a, **k: []
    monkeypatch.setitem(sys.modules, "atlas.db", fake)
    assert cr._sibling_endpoints_block("t", "w", "p") == ""
    assert cr._sibling_endpoints_block("", "", "") == ""


def test_law_wires_project_for_siblings():
    import inspect
    src = inspect.getsource(cr.run_claude_code)
    assert "_contract_law_for_executor(pr_meta, project_id, project)" in src
