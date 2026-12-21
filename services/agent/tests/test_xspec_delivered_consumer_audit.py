"""Cross-spec consumer audit must see the DELIVERED Angular call, not fall
back to the planned contract path (prod spec_0e908e6f152b4695, 2026-07-13).

The ticket-follow-up spec planned 7 contracts on `/v1/tickets…`, but the
executors delivered something else entirely: the backend built
`/api/settings/ticketsupportteam` and the frontend called
`/api/settings/supportteam` — a 404 mismatch that shipped "complete" with
a green contract receipt (`contracts_checked: 0`, `xspec_catches: []`).

Root cause, in two layers, both covered here:
  1. The Angular HttpClient extractor only matched a BARE string-literal
     first arg (`this.http.post('/url', …)`). Real services build the URL
     from a base member (`this.http.post(this.apiUrl + '/api/settings/
     supportteam', …)`), so extract_consumer_facts returned [].
  2. With no extracted call, `audit_consumer_endpoints` FELL BACK to the
     planned contract endpoint (`/v1/tickets`), found the planned producer
     in the registry, and reported a false green — masking the ghost.

After the fix the extractor sees the real call and the audit flags a
`no_registered_producer` ghost for the delivered `/api/settings/
supportteam`, which no producer serves.
"""
from __future__ import annotations

from v2.contracts import typescript as ts
from v2.contracts.contract_registry import audit_consumer_endpoints


# ── Layer 1: the extractor sees base-prefixed / concatenated Angular URLs ──
def test_extractor_reads_concatenated_angular_url():
    diff = {
        "src/app/core/services/settings.service.ts":
            "    return this.http.post(this.apiUrl + "
            "'/api/settings/supportteam', { userIds }, this.jwt());",
    }
    facts = ts.extract_consumer_facts(diff)
    assert len(facts) == 1, "concatenated Angular URL must be extracted"
    assert facts[0].method == "POST"
    assert facts[0].url == "/api/settings/supportteam"


def test_extractor_still_reads_bare_literal_and_ignores_noise():
    diff = {
        "src/app/x.service.ts":
            "    this.http.post('/api/settings/tmessage', m);\n"
            "    const label = this.prefix + 'not a url';",
    }
    facts = ts.extract_consumer_facts(diff)
    urls = {(f.method, f.url) for f in facts}
    assert ("POST", "/api/settings/tmessage") in urls
    # a non-http string concat must NOT be mistaken for a call
    assert all("not a url" not in (f.url or "") for f in facts)


# ── Layer 2: the full audit flags the delivered ghost, no plan fallback ──
def _ticket_contract() -> dict:
    """A planned contract exactly like prod spec_0e908e6f's: producer on
    todo 0, consumer on todo 2, endpoint GET /v1/tickets."""
    return {
        "id": "ticket_list_get",
        "type": "http_api",
        "status": "locked",
        "endpoint": {"path": "/v1/tickets", "method": "GET"},
        "producer": {"todo_idx": 0, "project_id": "proj_backend"},
        "consumers": [{"todo_idx": 2, "project_id": "proj_frontend"}],
    }


def _delivered_reality():
    """The consumer todo (2) actually calls /api/settings/supportteam,
    not the planned /v1/tickets."""
    todo_diffs = {
        2: {
            "src/app/core/services/settings.service.ts":
                "    return this.http.get(this.apiUrl + "
                "'/api/settings/supportteam', this.jwt());",
        }
    }
    todo_projects = {2: {"settings": {"languages": ["typescript"]}}}
    return todo_diffs, todo_projects


def test_audit_flags_delivered_ghost_endpoint():
    todo_diffs, todo_projects = _delivered_reality()

    # Registry knows ONLY the planned /v1/tickets producer — nothing serves
    # the delivered /api/settings/supportteam.
    def _producer_lookup(tenant, method, path):
        if "/v1/tickets" in path:
            return [{"contract_id": "ticket_list_get",
                     "producer_project_id": "proj_backend",
                     "response_fields": []}]
        return []

    res = audit_consumer_endpoints(
        tenant_id="t1",
        contracts=[_ticket_contract()],
        todo_diffs=todo_diffs,
        todo_projects=todo_projects,
        producer_lookup=_producer_lookup,
    )

    ghosts = [c for c in res["catches"]
              if c.get("reason") == "no_registered_producer"]
    assert ghosts, (
        "the delivered /api/settings/supportteam call has no producer and "
        "must be flagged as a ghost — pre-fix the audit fell back to the "
        "planned /v1/tickets and reported a false green."
    )
    assert ghosts[0]["endpoint"] == ("GET", "/api/settings/supportteam")
