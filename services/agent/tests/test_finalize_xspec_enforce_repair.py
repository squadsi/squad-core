"""Cross-project contract ENFORCE + REPAIR — the spec_9b1888 guarantee.

The observability audit (test_finalize_xspec_consumer_ghost.py) only ANNOTATES
drift. This suite pins the definitive guarantee: for a CROSS-PROJECT HTTP
endpoint a spec may never SHIP a producer/consumer mismatch — the finalize
enforce loop re-executes the drifted todo (bounded) until both sides conform to
the FROZEN treaty, and when the repair budget is exhausted it records an honest
internal state + a truthful customer note and NEVER hard-blocks (I1).

Two layers are pinned with no DB / no pipeline:
  * STEP A — `cross_project_untyped_http_contracts` selects exactly the
    mandatory-pin set (cross-project, untyped response), and repair_spec gives
    those the firmer pin budget.
  * STEP C — `verify_endpoints_against_treaty` (pure two-sided check) +
    `run_finalize_enforce_repair` (bounded internal repair with INJECTED
    re-executor + re-verifier). The re-executor is a stub returning a corrected
    diff; the guarantee is that when the correction conforms the loop reports
    resolved with no residual, and when it can't the loop stays non-blocking.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts import contract_registry as CR  # noqa: E402
from v2.contracts.resolve import _cmp_key  # noqa: E402
from v2.contracts.richness import (  # noqa: E402
    cross_project_untyped_http_contracts,
    is_cross_project_http,
)

# ── registry / contract fixtures ────────────────────────────────────────────
_TREATY_FIELDS = ["userName", "email", "couponCode", "totalPaid", "gateway"]
_REGISTERED_PRODUCER = {
    "contract_id": "bundle_offer_report",
    "spec_id": "spec_prior",
    "producer_project_id": "api",
    "response_fields": _TREATY_FIELDS,
    "schema_hash": "sha256:deadbeef",
}


def _fake_registry(rows_by_endpoint):
    canon = {(m.upper(), _cmp_key(p)): rows
             for (m, p), rows in rows_by_endpoint.items()}

    def _lookup(tenant_id, method, path):
        return list(canon.get(((method or "").upper(), _cmp_key(path or "")), []))
    return _lookup


def _xproj_contract(cid="bundle_offer_report", method="GET",
                    path="/api/report/bundle-offer-purchases",
                    response_fields=None):
    """A cross-project HTTP contract: producer in `api`, consumer in `panel`."""
    c = {
        "id": cid, "type": "http_api", "status": "locked",
        "endpoint": {"method": method, "path": path},
        "producer": {"project_id": "api", "todo_idx": 0, "todo_id": "todo_be"},
        "consumers": [{"project_id": "panel", "todo_idx": 1, "todo_id": "todo_fe"}],
    }
    if response_fields is not None:
        c["response_body"] = {
            "type": "object",
            "properties": {f: {"type": "string"} for f in response_fields},
        }
    return c


def _api_project():
    return {"id": "api", "settings": {"languages": ["csharp"]}}


def _panel_project():
    return {"id": "panel", "settings": {"languages": ["typescript"]}}


# ── diffs ───────────────────────────────────────────────────────────────────
def _producer_diff_correct(path="/api/report/bundle-offer-purchases"):
    """C# backend that registers GET <path> and returns the treaty fields."""
    return {"api/ReportController.cs": (
        f"+++ b/api/ReportController.cs\n"
        f"@@ -0,0 +1,12 @@\n"
        f"+[HttpGet(\"{path}\")]\n"
        f"+public IActionResult BundleReport() {{\n"
        f"+  return Ok(new {{ userName = u, email = e, couponCode = c, "
        f"totalPaid = t, gateway = g }});\n"
        f"+}}\n"
    )}


def _consumer_diff_correct(path="/api/report/bundle-offer-purchases"):
    """TS panel calling GET <path>, reading a subset of treaty fields."""
    return {"panel/report.service.ts": (
        f"+++ b/panel/report.service.ts\n"
        f"@@ -0,0 +1,8 @@\n"
        f"+export interface BundleResponse {{\n"
        f"+  userName: string;\n"
        f"+  totalPaid: number;\n"
        f"+}}\n"
        f"+getReport() {{\n"
        f"+  return this.http.get<BundleResponse>('{path}');\n"
        f"+}}\n"
    )}


def _consumer_diff_wrong_endpoint():
    """The incident: panel POSTs a DIFFERENT path than the treaty GET route."""
    return {"panel/report.service.ts": (
        "+++ b/panel/report.service.ts\n"
        "@@ -0,0 +1,8 @@\n"
        "+export interface BundleResponse {\n"
        "+  userName: string;\n"
        "+}\n"
        "+getReport() {\n"
        "+  return this.http.post<BundleResponse>("
        "'/api/report/bundleofferreport', body);\n"
        "+}\n"
    )}


def _consumer_diff_field_drift(path="/api/report/bundle-offer-purchases"):
    """Panel calls the RIGHT endpoint but reads drifted field names
    (paymentGateway vs gateway) while sharing totalPaid (same DTO)."""
    return {"panel/report.service.ts": (
        f"+++ b/panel/report.service.ts\n"
        f"@@ -0,0 +1,9 @@\n"
        f"+export interface BundleResponse {{\n"
        f"+  userName: string;\n"
        f"+  totalPaid: number;\n"
        f"+  paymentGateway: string;\n"
        f"+}}\n"
        f"+getReport() {{\n"
        f"+  return this.http.get<BundleResponse>('{path}');\n"
        f"+}}\n"
    )}


# ═══════════════════════════════════════════════════════════════════════════
# STEP A — mandatory pin for cross-project endpoints
# ═══════════════════════════════════════════════════════════════════════════
def test_is_cross_project_http_true_across_projects():
    assert is_cross_project_http(_xproj_contract()) is True


def test_is_cross_project_http_false_same_project():
    c = _xproj_contract()
    c["consumers"][0]["project_id"] = "api"  # same repo as producer
    assert is_cross_project_http(c) is False


def test_cross_project_endpoint_forces_a_pinned_treaty_selection():
    """STEP A: an UNTYPED cross-project HTTP contract is in the mandatory-pin
    set; the SAME contract with a pinned response body is NOT (nothing to
    freeze)."""
    untyped = _xproj_contract()  # no response_body
    assert cross_project_untyped_http_contracts([untyped]) == ["bundle_offer_report"]
    typed = _xproj_contract(response_fields=_TREATY_FIELDS)
    assert cross_project_untyped_http_contracts([typed]) == []


@pytest.mark.asyncio
async def test_repair_spec_gives_cross_project_endpoints_firmer_pin_budget():
    """STEP A wiring: repair_spec keeps re-pinning an untyped cross-project
    contract past the same-repo cap of 2 (3 attempts) and, once the model
    types it, ships with a typed response — never rejecting the customer."""
    from v2.validators.repair import repair_spec

    calls = {"n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        calls["n"] += 1
        # The model only manages to type the response on the 3rd pass —
        # proving the cross-project firmer budget (3) was used.
        if calls["n"] >= 3:
            fixed = dict(spec_parsed)
            fixed["contracts"] = [_xproj_contract(response_fields=_TREATY_FIELDS)]
            return fixed
        return dict(spec_parsed)  # still untyped

    spec = {"todos": [{"title": "be", "edit_project_ids": ["api"]},
                      {"title": "fe", "edit_project_ids": ["panel"]}],
            "coverage": [],
            "contracts": [_xproj_contract()]}  # untyped cross-project endpoint
    out = await repair_spec(
        spec_parsed=spec,
        discovery={"discovery_affected_project_ids": ["api", "panel"],
                   "discovery_component_inventory": []},
        llm_repass=_repass, max_attempts=5)
    assert out.action == "ship"                       # never rejected (I1)
    assert calls["n"] >= 3, "cross-project pin budget must allow a 3rd attempt"
    # and the treaty is now frozen
    assert cross_project_untyped_http_contracts(
        out.spec_parsed.get("contracts")) == []


# ═══════════════════════════════════════════════════════════════════════════
# STEP C — pure two-sided treaty verifier
# ═══════════════════════════════════════════════════════════════════════════
def test_two_sided_verify_flags_consumer_wrong_endpoint():
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    res = CR.verify_endpoints_against_treaty(
        tenant_id="t",
        contracts=[_xproj_contract(response_fields=_TREATY_FIELDS)],
        todo_diffs={"todo_be": _producer_diff_correct(),
                    "todo_fe": _consumer_diff_wrong_endpoint()},
        todo_projects={"todo_be": _api_project(), "todo_fe": _panel_project()},
        producer_lookup=lookup)
    wrong = [d for d in res["drift"]
             if d["side"] == "consumer" and d["reason"] == "wrong_endpoint"]
    assert wrong, f"consumer endpoint drift must be caught: {res}"
    assert wrong[0]["party_key"] == "todo_fe"
    assert "CRITICAL" in wrong[0]["directive"]      # a repair directive is attached


def test_two_sided_verify_flags_consumer_field_drift():
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    res = CR.verify_endpoints_against_treaty(
        tenant_id="t",
        contracts=[_xproj_contract(response_fields=_TREATY_FIELDS)],
        todo_diffs={"todo_be": _producer_diff_correct(),
                    "todo_fe": _consumer_diff_field_drift()},
        todo_projects={"todo_be": _api_project(), "todo_fe": _panel_project()},
        producer_lookup=lookup)
    drift = [d for d in res["drift"]
             if d["side"] == "consumer" and d["reason"] == "field_drift"]
    assert drift, f"consumer field drift must be caught: {res}"
    undeclared = {f.lower() for f in drift[0]["consumer_undeclared"]}
    assert "paymentgateway" in undeclared


def test_two_sided_verify_quiet_on_happy_path():
    """Case 4: matching endpoint + treaty-subset fields on both sides → nothing
    flagged."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    res = CR.verify_endpoints_against_treaty(
        tenant_id="t",
        contracts=[_xproj_contract(response_fields=_TREATY_FIELDS)],
        todo_diffs={"todo_be": _producer_diff_correct(),
                    "todo_fe": _consumer_diff_correct()},
        todo_projects={"todo_be": _api_project(), "todo_fe": _panel_project()},
        producer_lookup=lookup)
    assert res["drift"] == [], f"aligned both sides must not flag: {res}"
    assert res["checked"] >= 2                       # both sides were checked


def test_two_sided_verify_ignores_same_project_contracts():
    """Scoped to cross-project: a same-repo contract is skipped entirely even
    if it drifts."""
    c = _xproj_contract(response_fields=_TREATY_FIELDS)
    c["consumers"][0]["project_id"] = "api"          # now same repo
    res = CR.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[c],
        todo_diffs={"todo_fe": _consumer_diff_wrong_endpoint()},
        todo_projects={"todo_fe": _panel_project()},
        producer_lookup=_fake_registry({}))
    assert res == {"checked": 0, "drift": []}


# ═══════════════════════════════════════════════════════════════════════════
# STEP C — bounded internal REPAIR (the guarantee)
# ═══════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_drifted_consumer_is_repaired_then_spec_conforms():
    """The definitive path: a drifted consumer (wrong endpoint) triggers ONE
    internal re-execution; the re-run returns a corrected diff; re-verify is
    clean → resolved with NO residual and the party recorded as repaired."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    contracts = [_xproj_contract(response_fields=_TREATY_FIELDS)]
    diffs = {"todo_be": _producer_diff_correct(),
             "todo_fe": _consumer_diff_wrong_endpoint()}
    projects = {"todo_be": _api_project(), "todo_fe": _panel_project()}

    reruns = {"n": 0}

    async def _re_execute(*, party_key, directive, contracts,
                          todo_diffs, todo_projects):
        # The repair fixed the drift: return the corrected consumer diff.
        reruns["n"] += 1
        assert party_key == "todo_fe"
        assert "CRITICAL" in directive
        fixed = dict(todo_diffs)
        fixed["todo_fe"] = _consumer_diff_correct()
        return fixed

    def _verify(**kw):
        return CR.verify_endpoints_against_treaty(producer_lookup=lookup, **kw)

    res = await CR.run_finalize_enforce_repair(
        tenant_id="t", contracts=contracts, todo_diffs=diffs,
        todo_projects=projects, re_execute=_re_execute, re_verify=_verify,
        max_attempts=2, spec_id="spec_9b1888")
    assert reruns["n"] == 1, "exactly one repair pass was needed"
    assert res["resolved"] is True
    assert res["residual"] == []
    assert "todo_fe" in res["repaired"]
    assert res["honest_note"] == ""                  # no note when it healed


@pytest.mark.asyncio
async def test_repair_exhausted_is_honest_and_never_blocks_I1():
    """When the re-execution can NOT fix the drift (budget exhausted), the loop
    must NOT silently ship a lie and must NOT hard-block the customer: it
    records residual drift, resolved=False, and an honest, non-alarming note —
    never a raw contract rejection (I1)."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    contracts = [_xproj_contract(response_fields=_TREATY_FIELDS)]
    diffs = {"todo_be": _producer_diff_correct(),
             "todo_fe": _consumer_diff_wrong_endpoint()}
    projects = {"todo_be": _api_project(), "todo_fe": _panel_project()}

    reruns = {"n": 0}

    async def _re_execute_useless(*, party_key, directive, contracts,
                                  todo_diffs, todo_projects):
        # The model keeps emitting the SAME wrong endpoint — never conforms.
        reruns["n"] += 1
        return dict(todo_diffs)

    def _verify(**kw):
        return CR.verify_endpoints_against_treaty(producer_lookup=lookup, **kw)

    res = await CR.run_finalize_enforce_repair(
        tenant_id="t", contracts=contracts, todo_diffs=diffs,
        todo_projects=projects, re_execute=_re_execute_useless,
        re_verify=_verify, max_attempts=2, spec_id="spec_9b1888")
    assert reruns["n"] == 2, "the repair budget (2) must be fully spent"
    assert res["resolved"] is False
    assert res["residual"], "residual drift must be recorded (no silent ship)"
    # I1: an honest, non-alarming customer note — NOT a raw contract rejection.
    note = res["honest_note"]
    assert note and "couldn't fully verify" in note.lower()
    for banned in ("reject", "blocked", "contract violation", "error"):
        assert banned not in note.lower(), f"honest note must not read as a block: {note!r}"
    # There is no gate surface to flip — the function returns a dict, never raises.
    assert "ok" not in res and "blocked" not in res


@pytest.mark.asyncio
async def test_enforce_noop_when_no_drift():
    """Case 4: a clean cross-project spec triggers zero re-executions and
    reports resolved with nothing repaired."""
    lookup = _fake_registry({
        ("GET", "/api/report/bundle-offer-purchases"): [_REGISTERED_PRODUCER]})
    contracts = [_xproj_contract(response_fields=_TREATY_FIELDS)]
    diffs = {"todo_be": _producer_diff_correct(),
             "todo_fe": _consumer_diff_correct()}
    projects = {"todo_be": _api_project(), "todo_fe": _panel_project()}

    async def _re_execute(**kw):
        raise AssertionError("re-execute must NOT be called when nothing drifts")

    def _verify(**kw):
        return CR.verify_endpoints_against_treaty(producer_lookup=lookup, **kw)

    res = await CR.run_finalize_enforce_repair(
        tenant_id="t", contracts=contracts, todo_diffs=diffs,
        todo_projects=projects, re_execute=_re_execute, re_verify=_verify,
        max_attempts=2, spec_id="spec_clean")
    assert res["resolved"] is True
    assert res["attempted"] == 0
    assert res["repaired"] == []
    assert res["honest_note"] == ""


# ── finalize wiring source-pin: the guarantee is wired + delegated ──────────
def test_finalize_wires_enforce_repair_and_stays_I1():
    """The finalize body calls the enforce-repair guarantee and the I1 marker is
    intact (no customer-facing contract rejection)."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "_run_xspec_enforce_repair" in src
    assert "run_finalize_enforce_repair" in inspect.getsource(CR)
    # I1 markers preserved (same strings test_contract_gates_never_block_I1 pins)
    assert "the contract gate NEVER" in src
    # the receipt now carries the enforce outcome
    assert "xspec_enforce_resolved" in src
