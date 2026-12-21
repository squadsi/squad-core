"""Regression: spec_4092b8c49d98435b (2026-08-18) — repaired 0 / residual 2.

The producer (v1API) shipped a migration + service-layer edit but never
registered the treaty endpoint `PATCH /v1/users/{userId}/certificate`; the
consumer (newpanel) calls exactly that route. STEP C verify correctly flagged
both sides, but flagged them `unverifiable` via the NO-FACTS branches — and the
P1.5 skip treated every unverifiable row as an unrepairable dynamic route, so
`by_party` emptied, the loop broke after 1 attempt, and the entirely-repairable
missing-endpoint drift shipped as residual (RED) with ZERO repair attempts.

The fix: no-facts unverifiable rows carry `no_facts=True` and ARE re-executed
with a missing-endpoint conform directive; dynamic-route unverifiable rows keep
the P1.5 skip. Fail-closed intact: repaired only on proof (row drops out of the
re-verified drift set), otherwise residual → RED.
"""
import pytest

from v2.contracts import contract_registry as cr


@pytest.fixture(autouse=True)
def _legacy_verdict_semantics(monkeypatch):
    """These tests pin the LEGACY (pre-tri-state) verdict: UNVERIFIED blocks,
    no_facts rows re-execute, legacy wording. contract-tristate off keeps
    that behaviour reachable; the tri-state default is covered by
    tests/test_contract_tristate.py."""

_NO_FACTS = {
    "party_key": "todo_producer",
    "unverifiable": True,
    "no_facts": True,
    "reason": "unverifiable",
    "directive": "CONFORM: implement PATCH /v1/users/{userId}/certificate",
    "treaty_endpoint": ("PATCH", "/v1/users/{userId}/certificate"),
    "contract_id": "update_user_certificate",
    "emitted_endpoint": ("", ""),
}

_DYNAMIC = {
    "party_key": "todo_consumer",
    "unverifiable": True,
    "reason": "unverifiable",
    "directive": "CONFORM: use POST /account/x",
    "treaty_endpoint": ("POST", "/account/x"),
    "contract_id": "c1",
    "emitted_endpoint": ("POST", "/${dynamic}"),
}


@pytest.mark.asyncio()
async def test_dynamic_route_unverifiable_still_p15_skipped():
    calls = {"n": 0}

    def fake_verify(**_k):
        return {"drift": [dict(_DYNAMIC)]}

    async def fake_reexec(**_k):
        calls["n"] += 1
        return {"todo_consumer": {"x.ts": "+ changed"}}

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}],
        todo_diffs={"todo_consumer": {"f": "d"}}, todo_projects={},
        re_execute=fake_reexec, re_verify=fake_verify, max_attempts=3,
    )
    assert calls["n"] == 0, "dynamic-route unverifiable keeps the P1.5 skip"
    assert out["resolved"] is False
    assert out["residual"] and out["residual"][0]["unverifiable"] is True


class _Fact:
    def __init__(self, method, url):
        self.method, self.url = method, url


class TestVerifierTagsNoFacts:
    def _contract(self):
        return {"id": "update_user_certificate", "type": "http_api",
                "status": "locked", "transport": "http",
                "endpoint": {"method": "PATCH",
                             "path": "/v1/users/{userId}/certificate"},
                "producer": {"project_id": "api", "todo_idx": 0},
                "consumers": [{"project_id": "web", "todo_idx": 1}]}

    def test_producer_no_route_facts_is_no_facts(self, monkeypatch):
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: [])
        monkeypatch.setattr(cr, "_cons_facts_from_diff", lambda d, p=None: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {"APIService.cs": "+ service-layer edit only"}},
            todo_projects={0: {"id": "api", "settings": {}}})
        rows = [d for d in res["drift"] if d["side"] == "producer"]
        assert rows and rows[0]["unverifiable"] is True
        assert rows[0]["no_facts"] is True
        assert "MISSING" in rows[0]["directive"]

    def test_consumer_no_call_facts_is_no_facts(self, monkeypatch):
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: [])
        monkeypatch.setattr(cr, "_cons_facts_from_diff", lambda d, p=None: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={1: {"users-api.service.ts": "+ this.http.patch<T>("}},
            todo_projects={1: {"id": "web", "settings": {}}})
        rows = [d for d in res["drift"] if d["side"] == "consumer"]
        assert rows and rows[0]["unverifiable"] is True
        assert rows[0]["no_facts"] is True

    def test_dynamic_route_is_not_tagged_no_facts(self, monkeypatch):
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: [])
        monkeypatch.setattr(
            cr, "_cons_facts_from_diff",
            lambda d, p=None: [_Fact("PATCH", "${BASE}/${Routes.Cert}")])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={1: {"users-api.service.ts": "+ call"}},
            todo_projects={1: {"id": "web", "settings": {}}})
        rows = [d for d in res["drift"] if d["side"] == "consumer"]
        assert rows and rows[0]["unverifiable"] is True
        assert not rows[0].get("no_facts")


def test_missing_endpoint_directive_text():
    d = cr._endpoint_conform_directive(
        "producer", "PATCH", "/v1/users/{userId}/certificate", "", "")
    assert "MISSING" in d
    assert "PATCH /v1/users/{userId}/certificate" in d
    assert "route registration" in d
    d2 = cr._endpoint_conform_directive(
        "consumer", "PATCH", "/v1/users/{userId}/certificate", "", "")
    assert "HTTP call to" in d2
    # divergence (non-empty got) keeps the original wording
    d3 = cr._endpoint_conform_directive(
        "producer", "PATCH", "/v1/x", "POST", "/v1/y")
    assert "diverges" in d3 and "POST /v1/y" in d3
