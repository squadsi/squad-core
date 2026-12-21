"""No garbage contracts (founder 2026-07-13: "توليد عقد زبالة ممنوع").

A hallucinated endpoint — one the model declared that exists in NO real code,
is created by NO todo in this spec, and is produced by NO other spec — must
carry no binding force. Prod spec_0e908e6f invented `/v1/tickets…` (the backend
had none; the real feature was support-team), then everything downstream either
"violated" a fake treaty or shipped green against it.

Two layers, both covered:
  1. `_ground_contracts` tags such a contract `grounding: "invented"`.
  2. The enforcement surface (all three finalize audits) skips any contract
     tagged `invented`, so garbage can neither falsely block a merge nor read
     as a real treaty.
"""
from __future__ import annotations

from v2.contracts.contract_registry import (
    audit_consumer_endpoints,
    audit_producer_implementation,
    verify_endpoints_against_treaty,
)


def _invented_contract() -> dict:
    return {
        "id": "ghost_ep", "type": "http_api", "status": "locked",
        "grounding": "invented",
        "endpoint": {"path": "/v1/tickets", "method": "GET"},
        "producer": {"todo_idx": 0, "project_id": "proj_backend"},
        "consumers": [{"todo_idx": 2, "project_id": "proj_frontend"}],
    }


def test_consumer_audit_skips_invented():
    res = audit_consumer_endpoints(
        tenant_id="t", contracts=[_invented_contract()],
        todo_diffs={}, todo_projects={}, producer_lookup=lambda *a, **k: [])
    assert res["checked"] == 0 and res["catches"] == []


def test_producer_impl_audit_skips_invented():
    res = audit_producer_implementation(
        contracts=[_invented_contract()],
        producer_routes_by_project={"proj_backend": {("GET", "/other")}})
    assert res["checked"] == 0 and res["catches"] == []


def test_treaty_verify_skips_invented():
    res = verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_invented_contract()],
        todo_diffs={}, todo_projects={}, producer_lookup=lambda *a, **k: [])
    assert res["checked"] == 0 and res["drift"] == []


def test_grounded_contract_is_NOT_skipped():
    """A contract WITHOUT the invented tag is still audited (regression guard —
    the skip must be specific to garbage, not all contracts)."""
    c = _invented_contract()
    c.pop("grounding")  # a normal, grounded/untagged contract
    res = audit_producer_implementation(
        contracts=[c],
        producer_routes_by_project={"proj_backend": {("GET", "/other")}})
    assert res["checked"] == 1
    assert res["catches"] and res["catches"][0]["reason"] == "no_producer_impl"


def test_ground_contracts_tags_invented(monkeypatch):
    """_ground_contracts must tag a hallucinated endpoint `invented` when the
    atlas has real routes, none match, no todo creates it, and no repair
    target exists."""
    from v2.agents import spec_generator as sg

    parsed = {
        "contracts": [{
            "id": "ghost", "type": "http_api",
            "endpoint": {"method": "GET", "path": "/v1/tickets"},
            "producer": {"todo_idx": 0, "project_id": "proj_backend"},
            "consumers": [{"todo_idx": 2, "project_id": "proj_frontend"}],
        }],
        "todos": [{"title": "backend"}, {}, {"title": "frontend"}],
        "coverage": [],
    }
    # Atlas HAS real backend routes, but NONE is /v1/tickets → invented.
    monkeypatch.setattr(
        "atlas.db.producer_routes_for",
        lambda *a, **k: [{"method": "GET", "path": "/api/settings/other",
                          "indexed_at": None}])
    monkeypatch.setattr("atlas.db.http_calls_for", lambda *a, **k: [])
    # No cross-spec producer, and no atlas route to repair onto.
    monkeypatch.setattr(
        "v2.contracts.contract_registry.find_producers_for_endpoint",
        lambda *a, **k: [])
    monkeypatch.setattr(
        "v2.contracts.resolve.repair_invented_endpoint", lambda *a, **k: None)
    # freshness: treat routes as fresh so they count as evidence
    monkeypatch.setattr(sg, "_route_fresh", lambda *a, **k: True)

    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    assert parsed["contracts"][0].get("grounding") == "invented"
