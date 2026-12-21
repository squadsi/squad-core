"""Producer-side contract audit: did the backend BUILD the promised endpoint?
(prod spec_0e908e6f152b4695, 2026-07-13).

The ticket-follow-up spec pinned 5 contracts to `producer=todo0`, but todo0
delivered NO_CHANGES and the real backend landed in todo1 — building
`/api/settings/ticketsupportteam`, never the promised `/v1/tickets…`. Because
`verify_endpoints_against_treaty` locates the producer diff via the contract's
`producer.todo_idx`, it looked at todo0's empty diff, saw nothing, and reported
contracts_checked:0 (green) while NONE of the 5 promised endpoints existed.

`audit_producer_implementation` is todo-binding-independent: it checks the
treaty endpoint against every route the producer's PROJECT actually delivered.
Delivered routes but no match → `no_producer_impl`. Empty index → skip
(positive-evidence only; an unparsed backend never fabricates violations).
"""
from __future__ import annotations

from v2.contracts.contract_registry import audit_producer_implementation


def _ticket_contract(cid: str, method: str, path: str) -> dict:
    return {
        "id": cid,
        "type": "http_api",
        "status": "locked",
        "endpoint": {"path": path, "method": method},
        "producer": {"todo_idx": 0, "project_id": "proj_backend"},
        "consumers": [{"todo_idx": 2, "project_id": "proj_frontend"}],
    }


def test_flags_promised_endpoint_never_built():
    contracts = [
        _ticket_contract("ticket_list_get", "GET", "/v1/tickets"),
        _ticket_contract("ticket_reply_post", "POST", "/v1/tickets/{id}/reply"),
    ]
    # The backend project delivered a DIFFERENT feature entirely — support-team
    # management — not the promised /v1/tickets endpoints.
    delivered = {
        "proj_backend": {
            ("GET", "/ticketsupportteam"),
            ("POST", "/ticketsupportteam"),
            ("DELETE", "/ticketsupportteam/{p}"),
        }
    }
    res = audit_producer_implementation(
        contracts=contracts, producer_routes_by_project=delivered)
    assert res["checked"] == 2
    reasons = [c["reason"] for c in res["catches"]]
    assert reasons == ["no_producer_impl", "no_producer_impl"], (
        "both promised /v1/tickets endpoints were never built in the backend "
        "project and must be flagged — pre-fix the verify was bound to the "
        "empty producer todo and reported a false green."
    )
    ids = {c["contract_id"] for c in res["catches"]}
    assert ids == {"ticket_list_get", "ticket_reply_post"}


def test_no_flag_when_endpoint_is_delivered():
    contracts = [_ticket_contract("ticket_list_get", "GET", "/v1/tickets")]
    delivered = {"proj_backend": {("GET", "/v1/tickets")}}
    res = audit_producer_implementation(
        contracts=contracts, producer_routes_by_project=delivered)
    assert res["checked"] == 1
    assert res["catches"] == []


def test_cmp_key_folds_ids_so_templated_paths_match():
    contracts = [_ticket_contract("ticket_detail_get", "GET", "/v1/tickets/{id}")]
    # Delivered with a different param name — must still be considered built.
    delivered = {"proj_backend": {("GET", "/v1/tickets/{ticketId}")}}
    res = audit_producer_implementation(
        contracts=contracts, producer_routes_by_project=delivered)
    assert res["catches"] == [], "same route, different param name → built"


def test_empty_project_index_is_unverifiable_not_a_violation():
    """Positive-evidence only: a backend project we couldn't parse (empty
    route index) must NOT be flagged — absence of extraction != a ghost."""
    contracts = [_ticket_contract("ticket_list_get", "GET", "/v1/tickets")]
    res = audit_producer_implementation(
        contracts=contracts, producer_routes_by_project={"proj_backend": set()})
    assert res["checked"] == 0
    assert res["catches"] == []


def test_intra_project_contract_is_skipped():
    """Only cross-project HTTP contracts are audited (same as the treaty
    verify's scope)."""
    c = _ticket_contract("same_proj", "GET", "/v1/tickets")
    c["consumers"] = [{"todo_idx": 2, "project_id": "proj_backend"}]  # same proj
    res = audit_producer_implementation(
        contracts=[c],
        producer_routes_by_project={"proj_backend": {("GET", "/other")}})
    assert res["checked"] == 0


# ── wiring: run_finalize_consumer_audit merges producer-impl catches ──
def test_finalize_wiring_flags_never_built_backend(monkeypatch):
    """End-to-end through the finalize entry point: a backend project that
    delivered support-team routes but NOT the promised /v1/tickets must
    surface a no_producer_impl catch alongside the consumer audit."""
    from v2.contracts import contract_registry as cr

    contract = _ticket_contract("ticket_list_get", "GET", "/v1/tickets")
    # producer todo 0 built the WRONG feature; project id must match the
    # contract's producer.project_id ("proj_backend").
    todo_diffs = {
        0: {"MAS.APII/Controllers/SettingsController.cs":
            '        [HttpGet("ticketsupportteam")]\n'
            '        public async Task<IActionResult> getTicketSupportTeam() {}'},
    }
    todo_projects = {
        0: {"id": "proj_backend", "settings": {"languages": ["csharp"]}},
    }
    # Consumer audit needs no producer for /v1/tickets → also a ghost; stub the
    # registry lookup to empty so we don't hit the DB.
    monkeypatch.setattr(cr, "find_producers_for_endpoint",
                        lambda *a, **k: [])

    res = cr.run_finalize_consumer_audit(
        tenant_id="t1", contracts=[contract],
        todo_diffs=todo_diffs, todo_projects=todo_projects, spec_id="spec_x")

    reasons = {c["reason"] for c in res["catches"]}
    assert "no_producer_impl" in reasons, (
        "the promised GET /v1/tickets was never built in the backend project "
        "(it built ticketsupportteam) and must be flagged through the wired "
        "finalize entry point."
    )
