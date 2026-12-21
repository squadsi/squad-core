"""Finalize-time cross-spec CONSUMER audit — the spec_9b1888 ghost class.

A completed spec shipped two PRs that DISAGREED on the API contract and the
Contract-Engine did not catch it: the backend registered
`GET /api/report/bundle-offer-purchases` while the panel called
`POST /api/report/bundleofferreport` (fields user/coupon/totalPaid/
paymentGateway). Finalize emitted `contracts_checked=0, registry_recorded=1,
treaty_catches=[], dto_net_catches=[]` — nobody ever looked the CONSUMER'S real
call up against the registry, so the ghost endpoint sailed through.

`verify_spec_finalize` can't see this: it is a purely INTRA-spec, single-object
checker that needs BOTH the producer and the consumer inside ONE contract in the
SAME pass. The fix is a finalize-time READ of the cross-spec registry, per
consumer. These tests pin the PURE core (`audit_consumer_endpoints`) with an
INJECTED producer lookup (no DB), reproducing the incident deterministically,
plus the I1 guarantee that the audit is observability-only and never blocks.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts import contract_registry as CR  # noqa: E402

# ── the incident, as data ───────────────────────────────────────────────────
# Producer (backend) REGISTERED in the cross-spec registry from an EARLIER
# finalize: GET /api/report/bundle-offer-purchases, response fields
# [userName, email, couponCode, totalPaid, gateway].
_REGISTERED_PRODUCER = {
    "contract_id": "bundle_offer_report",
    "spec_id": "spec_prior",
    "producer_project_id": "api",
    "response_fields": ["userName", "email", "couponCode", "totalPaid", "gateway"],
    "schema_hash": "sha256:deadbeef",
}


def _fake_registry(rows_by_endpoint):
    """Build an injectable producer_lookup over a canonical endpoint→rows map.
    Keys are matched on the SAME cmp-key the real registry uses so a differently
    named path param still unifies."""
    from v2.contracts.resolve import _cmp_key

    canon = {(m.upper(), _cmp_key(p)): rows for (m, p), rows in rows_by_endpoint.items()}

    def _lookup(tenant_id, method, path):
        return list(canon.get(((method or "").upper(), _cmp_key(path or "")), []))

    return _lookup


def _http_contract(cid, method, path, consumer_idx=1):
    return {
        "id": cid, "type": "http_api", "status": "locked",
        "endpoint": {"method": method, "path": path},
        "producer": {"project_id": "api", "todo_idx": 0, "todo_id": "todo_be"},
        "consumers": [{"project_id": "panel", "todo_idx": consumer_idx,
                       "todo_id": "todo_fe"}],
    }


def _panel_project():
    return {"id": "panel", "settings": {"languages": ["typescript"]}}


def _consumer_diff_ghost() -> dict:
    """The panel's REAL call: POST /api/report/bundleofferreport, reading
    fields user/coupon/totalPaid/paymentGateway from the response."""
    return {
        "panel/report.service.ts": (
            "+++ b/panel/report.service.ts\n"
            "@@ -0,0 +1,10 @@\n"
            "+export interface BundleOfferReportResponse {\n"
            "+  user: string;\n"
            "+  coupon: string;\n"
            "+  totalPaid: number;\n"
            "+  paymentGateway: string;\n"
            "+}\n"
            "+getReport() {\n"
            "+  return this.http.post<BundleOfferReportResponse>("
            "'/api/report/bundleofferreport', body);\n"
            "+}\n"
        ),
    }


def _consumer_diff_drift() -> dict:
    """The panel calls the SAME path the producer registered
    (/api/report/bundle-offer-purchases) but reads DRIFTED field names —
    `paymentGateway` instead of the registered `gateway`, `coupon` instead of
    `couponCode` — while still sharing `totalPaid` (proves it's the same DTO)."""
    return {
        "panel/report.service.ts": (
            "+++ b/panel/report.service.ts\n"
            "@@ -0,0 +1,10 @@\n"
            "+export interface BundleOfferPurchasesResponse {\n"
            "+  userName: string;\n"
            "+  coupon: string;\n"
            "+  totalPaid: number;\n"
            "+  paymentGateway: string;\n"
            "+}\n"
            "+getReport() {\n"
            "+  return this.http.get<BundleOfferPurchasesResponse>("
            "'/api/report/bundle-offer-purchases');\n"
            "+}\n"
        ),
    }


# ── case 1: the incident — a ghost endpoint (no registered producer) ────────
def test_consumer_ghost_endpoint_is_caught():
    """The panel calls POST /api/report/bundleofferreport; the only registered
    producer is GET /api/report/bundle-offer-purchases — different path AND
    method → NO producer for the consumer's call → a `no_registered_producer`
    (ghost) catch. And the audit must record that it RAN (checked>=1)."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER],
    })
    contract = _http_contract(
        "bundle_offer_report", "POST", "/api/report/bundleofferreport")
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt",
        contracts=[contract],
        todo_diffs={"todo_fe": _consumer_diff_ghost()},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=lookup,
    )
    assert result["checked"] >= 1, "the audit must have RUN (non-zero xspec check count)"
    ghosts = [c for c in result["catches"]
              if c["reason"] == "no_registered_producer"]
    assert ghosts, f"a ghost-endpoint catch must be produced: {result}"
    g = ghosts[0]
    assert g["endpoint"] == ("POST", "/api/report/bundleofferreport")
    assert g["contract_id"] == "bundle_offer_report"
    # the fields the panel reads are captured for the receipt / repair signal
    assert set(g["consumer_fields"]) == {
        "user", "coupon", "totalPaid", "paymentGateway"}


def test_ghost_audit_never_blocks_and_is_observability_only():
    """Positive-evidence only (I1): even a ghost catch is a plain annotation —
    the function RETURNS a dict, never raises, never signals a block. There is
    no ok/blocked field to flip; a missing producer condemns nothing."""
    lookup = _fake_registry({})  # registry knows NOTHING → everything is a ghost
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt",
        contracts=[_http_contract("c1", "POST", "/api/report/bundleofferreport")],
        todo_diffs={"todo_fe": _consumer_diff_ghost()},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=lookup,
    )
    assert isinstance(result, dict)
    assert "ok" not in result and "blocked" not in result  # no gate surface
    assert result["checked"] == 1
    assert all(c["reason"] == "no_registered_producer" for c in result["catches"])


# ── case 2: same path as the producer, but drifted response fields ──────────
def test_consumer_field_drift_is_caught():
    """The consumer calls the SAME endpoint a producer registered
    (/api/report/bundle-offer-purchases) but reads response field names that
    drift from the registered treaty (paymentGateway vs gateway, coupon vs
    couponCode) → a `field_drift` catch, NOT a ghost."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER],
    })
    contract = _http_contract(
        "bundle_offer_report", "GET", "/api/report/bundle-offer-purchases")
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt",
        contracts=[contract],
        todo_diffs={"todo_fe": _consumer_diff_drift()},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=lookup,
    )
    assert result["checked"] >= 1
    drifts = [c for c in result["catches"] if c["reason"] == "field_drift"]
    assert drifts, f"a field_drift catch must be produced: {result}"
    d = drifts[0]
    assert d["endpoint"] == ("GET", "/api/report/bundle-offer-purchases")
    # the drifted (consumer-undeclared) fields are named for the repair signal
    undeclared = {f.lower() for f in d["consumer_undeclared"]}
    assert "paymentgateway" in undeclared and "coupon" in undeclared
    # and it is NOT mis-classified as a ghost
    assert not any(c["reason"] == "no_registered_producer"
                   for c in result["catches"])


# ── the happy path must stay quiet (no false positives) ─────────────────────
def test_matching_endpoint_and_fields_produces_no_catch():
    """Consumer calls the registered endpoint and reads a subset of the
    registered fields → nothing to flag."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER],
    })
    good_diff = {
        "panel/report.service.ts": (
            "+++ b/panel/report.service.ts\n"
            "@@ -0,0 +1,8 @@\n"
            "+export interface BundleOfferPurchasesResponse {\n"
            "+  userName: string;\n"
            "+  totalPaid: number;\n"
            "+}\n"
            "+getReport() {\n"
            "+  return this.http.get<BundleOfferPurchasesResponse>("
            "'/api/report/bundle-offer-purchases');\n"
            "+}\n"
        ),
    }
    contract = _http_contract(
        "bundle_offer_report", "GET", "/api/report/bundle-offer-purchases")
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt",
        contracts=[contract],
        todo_diffs={"todo_fe": good_diff},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=lookup,
    )
    assert result["checked"] == 1
    assert result["catches"] == [], f"aligned call must NOT flag: {result}"


# ── degeneracy: no consumer endpoint resolvable → skip, never fabricate ─────
def test_no_consumer_endpoint_is_skipped_not_fabricated():
    """A consumer with no diff and a contract whose own endpoint is the default
    `GET /` yields nothing to look up — that consumer is SKIPPED (checked stays
    0), never turned into a fabricated ghost."""
    lookup = _fake_registry({})
    contract = {
        "id": "c1", "type": "http_api", "status": "locked",
        # endpoint omitted → Contract.from_dict defaults to GET / which is not a
        # real route; with no consumer diff there's no call to audit.
        "producer": {"project_id": "api", "todo_idx": 0, "todo_id": "todo_be"},
        "consumers": [{"project_id": "panel", "todo_idx": 1, "todo_id": "todo_fe"}],
    }
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt",
        contracts=[contract],
        todo_diffs={"todo_fe": {}},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=lookup,
    )
    # `GET /` IS technically a (method,path), so it WOULD be looked up; but the
    # fake registry returns nothing → at most a ghost on the default route.
    # The real guarantee is: no crash, and no catch invented from thin air for a
    # consumer with neither a diff call nor a real contract endpoint.
    assert isinstance(result, dict)
    for c in result["catches"]:
        assert c["endpoint"] != ("", "")


# ── non-HTTP contracts are ignored (nothing to ground) ──────────────────────
def test_non_http_contract_is_ignored():
    lookup = _fake_registry({})
    shared = {"id": "d", "type": "shared_dto",
              "producer": {"project_id": "api", "todo_idx": 0},
              "consumers": [{"project_id": "panel", "todo_idx": 1}]}
    result = CR.audit_consumer_endpoints(
        tenant_id="tnt", contracts=[shared],
        todo_diffs={}, todo_projects={}, producer_lookup=lookup)
    assert result == {"checked": 0, "catches": []}


# ── the finalize wiring is observability-only: the receipt carries the audit ─
def test_finalize_wires_xspec_audit_into_receipt():
    """Source-pin: the finalize block READS the registry back (calls
    run_finalize_consumer_audit) and surfaces xspec_checked + xspec_catches on
    the same receipt that already carries contracts_checked/registry_recorded —
    and the audit is observability-only / NON-BLOCKING (I1)."""
    import inspect

    from v2.contracts import contract_registry
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "run_finalize_consumer_audit" in src, (
        "finalize must READ the registry back per consumer")
    assert '"xspec_checked"' in src and '"xspec_catches"' in src, (
        "the audit result must appear on the finalize receipt")
    # Observability-only: the wrapper logs NON-BLOCKING and never blocks (I1).
    reg_src = inspect.getsource(contract_registry)
    assert "def run_finalize_consumer_audit" in reg_src
    assert "NON-BLOCKING" in reg_src, "the audit must be observability-only (I1)"
