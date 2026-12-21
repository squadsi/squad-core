"""2026-09-06 contract-enforcement audit — the REFUTATIONS group (PR #461).

Every test here pins one hole the skeptics reproduced against ae78997 and the
fix that closes it. Each is a FUNCTIONAL probe (the earlier guard tests were
source-string greps that passed over the holes):

  1. executor LAW: todo scope is authoritative for a known todo — a non-party
     todo gets NO law; project scope only for legacy parties w/o todo addressing
     (route_lock / producer_completeness honour the same rule).
  2. grounding_status: `invented` needs PRODUCER evidence; consumer calls alone
     (or an all-stale producer atlas) are `unverifiable`.
  3. finalize verifier + STEP C agree on a DEMANDED invented contract: a
     producer diff with no route while a consumer calls it → producer_no_route
     → no_producer_impl; STEP C verifies/repairs it instead of skipping.
  4. registerable_contracts excludes failing verdicts + unbuilt catches; the
     registry write runs AFTER the audits.
  5. a REPAIRED spec is re-verified on the repaired diffs (run_finalize_enforce_
     repair returns them) — never RED on the stale pre-repair divergence.
  6. zero-contract pass: pending first, GREEN when the check ran clean, verdict
     written into the shared box for the PR-head re-post.
  7. contract_registry fact helpers are files-first (delegate to registry.*).
  8. feedforward.reconcile_endpoint refuses a lone UNRELATED route.
  9. route_existence shares resolve._strip_base; version segments are base tokens.
 10. commit gate + graft guard files-first; realign resolves its adapter files-
     first, refuses a target the file already conforms to, equal last segments.
 11. commit_gate.load_gate_inputs prefers the durable order_idx; the STEP C
     re-execute derives its idx from it.
 12. scope-lock / duplicate-work / repair drops all rebind contracts AND dag.
 13. rebind._idx accepts numeric-string todo_idx.
 14. a dropped PRODUCER whose consumer survives REJECTS the spec loudly.
 15. coverage_names_todo: exact / token-set title equality only.
 16. the two "requires contracts" gates count HTTP-typed contracts; the
     zero-contract pass runs when no HTTP contract exists.
 17. merge_derived_contracts skips a pair whose reverse is a model contract.
 18. re-validating an already-hardened spec dict is idempotent.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
from types import SimpleNamespace as NS

import pytest

from v2.contracts import (
    commit_gate,
    compiler,
    contract_registry,
    derive,
    feedforward,
    intent,
    producer_completeness,
    realign,
    rebind,
    resolve,
    route_existence,
    route_lock,
    schema,
    verifier,
)
from v2.orchestration import finalize_contracts as fc


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


_REAL = {"id": "real_t1", "type": "http_api", "status": "locked",
         "endpoint": {"method": "POST", "path": "/api/offers"},
         "producer": {"project_id": "pb", "todo_idx": 1},
         "consumers": [{"project_id": "pf", "todo_idx": 2}]}
_LEGACY = {"id": "legacy", "type": "http_api", "status": "locked",
           "endpoint": {"method": "GET", "path": "/api/legacy"},
           "producer": {"project_id": "pb"}, "consumers": [{"project_id": "pf"}]}
_BE = {"id": "pb", "settings": {}}
_FE = {"id": "pf", "settings": {}}
_CS_ROUTE = ("+++ b/Api/Controllers/OffersController.cs\n@@ -1,1 +1,4 @@\n"
             "+[Route(\"v1/offers\")]\n+public class OffersController : ControllerBase {\n"
             "+  [HttpGet(\"current\")] public IActionResult C() => Ok(); }")


# ── 1. executor LAW is todo-scoped when the todo is known ────────────────────

def _law_env(monkeypatch, contracts, order_idx):
    import claude_runner as cr
    import v2.spec as vs
    monkeypatch.setattr(vs, "get_spec", lambda sid: {"contracts": contracts})
    monkeypatch.setattr(cr, "_sibling_endpoints_block", lambda *a, **k: "")
    monkeypatch.setattr(commit_gate, "todo_order_idx", lambda tid: order_idx)
    return cr


def test_law_non_party_todo_gets_no_law_and_never_falls_back_to_project_scope(monkeypatch):
    cr = _law_env(monkeypatch, [_REAL], order_idx=0)   # todo 0 of pb is party to nothing
    assert cr._contract_law_for_executor({"spec_id": "s", "todo_id": "todo_x"}, "pb", _BE) == ""
    cr = _law_env(monkeypatch, [_REAL], order_idx=5)
    assert cr._contract_law_for_executor({"spec_id": "s", "todo_id": "todo_x"}, "pb", _BE) == ""
    # a DB miss on order_idx with a known todo_id is NOT a licence for project scope
    cr = _law_env(monkeypatch, [_REAL], order_idx=None)
    assert cr._contract_law_for_executor({"spec_id": "s", "todo_id": "todo_x"}, "pb", _BE) == ""
    # the real party still gets its law
    cr = _law_env(monkeypatch, [_REAL], order_idx=1)
    law = cr._contract_law_for_executor({"spec_id": "s", "todo_id": "todo_x"}, "pb", _BE)
    assert "ROLE (this todo): PRODUCER" in law and "POST /api/offers" in law


def test_law_project_scope_only_for_legacy_parties_or_no_todo_identity(monkeypatch):
    cr = _law_env(monkeypatch, [_LEGACY, _REAL], order_idx=0)
    law = cr._contract_law_for_executor({"spec_id": "s", "todo_id": "todo_x"}, "pb", _BE)
    assert "legacy" in law and "real_t1" not in law     # legacy → project scope; addressed → todo scope
    # no todo identity at all (legacy caller) keeps project scope
    assert "real_t1" in cr._contract_law_for_executor({"spec_id": "s"}, "pb", _BE)
    c = schema.Contract.from_dict(_REAL)
    assert compiler.executor_law_role(_REAL, c, "pb", "", 0) == ""
    assert compiler.executor_law_role(_REAL, c, "pb", "", 1) == "producer"
    assert compiler.executor_law_role(_REAL, c, "pb", "", None) == "producer"
    assert compiler.contract_addresses_todos(_REAL, "pb") and not compiler.contract_addresses_todos(_LEGACY, "pb")
    src = inspect.getsource(cr._contract_law_for_executor)
    assert "executor_law_role" in src and "any(" not in src.split("blocks: list[str]")[0].split("_order_idx = ")[1]


def test_route_lock_and_completeness_never_fall_back_to_project_scope():
    session = {"data": {"contracts": [_REAL]}}
    tr = {"milestones": [{"project_id": "pb", "todo_id": "", "diff_per_file": {
        "Api/C.cs": "+++ b/Api/C.cs\n@@ -1,1 +1,3 @@\n+[Route(\"api/other\")]\n"
                    "+public class OtherController : ControllerBase {\n"
                    "+  [HttpPost] public IActionResult P() => Ok(); }"}}]}
    projects = {"pb": _BE}
    assert route_lock.find_violations(session, {"data": {"order_idx": 0}}, tr, projects, spec={}, todo_idx=0) == []
    assert [v["emitted"] for v in route_lock.find_violations(
        session, {"data": {"order_idx": 1}}, tr, projects, spec={}, todo_idx=1)] == [["POST /api/other"]]
    assert producer_completeness.find_missing_producer_endpoints(
        session=session, todo={"data": {"order_idx": 0}}, todo_result=tr, projects=projects, spec={}, todo_idx=0) == []


# ── 2. grounding_status: producer evidence only ───────────────────────────────

def test_grounding_status_needs_producer_evidence():
    decl = {"method": "GET", "path": "/v1/tickets"}
    calls = [{"method": "GET", "url": "/v1/other", "fresh": True}]
    assert resolve.grounding_status(decl, consumer_calls=calls) == "unverifiable"
    stale = [{"method": "GET", "path": "/v1/tickets", "fresh": False}]
    assert resolve.grounding_status(decl, producer_routes=stale, consumer_calls=calls) == "unverifiable"
    fresh_other = [{"method": "GET", "path": "/v1/other", "fresh": True}]
    assert resolve.grounding_status(decl, producer_routes=fresh_other) == "invented"
    assert resolve.grounding_status(decl, producer_routes=fresh_other, consumer_atlas_ok=False) == "unverifiable"


# ── 3. demanded invented contract: finalize + STEP C agree ───────────────────
_OTP = {"id": "verify_otp", "type": "http_api", "grounding": "invented",
        "endpoint": {"method": "POST", "path": "/account/verify-otp"},
        "producer": {"project_id": "pb", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
_OTP_PROD = {"Services/OtpService.cs": "+++ b/Services/OtpService.cs\n@@ -1,1 +1,2 @@\n"
                                       "+public class OtpService {\n+  public bool Verify(string c) => true; }"}
_OTP_CONS = {"src/otp.ts": "+this.http.post(`${this.base}/account/verify-otp`, body);"}


def test_step_c_treaty_verify_honours_consumer_demand_for_invented():
    res = contract_registry.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_OTP], todo_diffs={0: _OTP_PROD, 1: _OTP_CONS},
        todo_projects={0: _BE, 1: _FE}, producer_lookup=lambda *a: [])
    assert [(d["side"], d["reason"], d.get("no_facts")) for d in res["drift"]] == [("producer", "unverifiable", True)]
    res = contract_registry.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_OTP], todo_diffs={0: _OTP_PROD, 1: {"src/x.ts": "+this.http.get('/other');"}},
        todo_projects={0: _BE, 1: _FE}, producer_lookup=lambda *a: [])
    assert res["drift"] == []          # a hallucination nobody calls still binds nowhere
    # the producer-impl audit judges demand with the same suffix-tolerant rule
    pres = contract_registry.audit_producer_implementation(
        contracts=[_OTP], producer_routes_by_project={"pb": {("GET", "/account/other")}},
        consumer_demand={("POST", "/api/account/verify-otp")})
    assert [c["reason"] for c in pres["catches"]] == ["no_producer_impl"]
    assert contract_registry._endpoint_demanded(_OTP, {("POST", "/account/verify-otp")})
    assert not contract_registry._endpoint_demanded(_OTP, {("GET", "/account/verify-otp")})


# ── 4. registerable contracts + registry write after the audits ──────────────

def test_registerable_excludes_failing_verdicts_and_unbuilt_catches_and_write_is_after_audits(monkeypatch):
    r = NS(contract_ids_checked=["real", "ghost"], unresolved_producers=["ghost"],
           verdicts=[{"contract_id": "real", "check": "endpoint_url_consistent", "passed": False},
                     {"contract_id": "real", "check": "producer_unverifiable", "passed": False, "advisory": True}])
    ok = NS(contract_ids_checked=["real"], unresolved_producers=[], verdicts=[])
    real = dict(_REAL, id="real")
    assert fc.registerable_contracts(r, [real]) == []
    assert [c["id"] for c in fc.registerable_contracts(ok, [real])] == ["real"]
    assert fc.registerable_contracts(ok, [real], catches=[{"reason": "no_registered_producer", "contract_id": "real"}]) == []
    assert fc.registerable_contracts(ok, [real], catches=[{"reason": "field_drift", "contract_id": "real"}]) != []
    written: list = []
    monkeypatch.setattr(contract_registry, "register_spec_contracts",
                        lambda **kw: written.append([c["id"] for c in kw["contracts"]]) or len(kw["contracts"]))
    n = fc.register_verified_contracts(spec_id="s", tenant_id="t", workspace_id="w", ct_result=ok,
                                       contracts=[real], catches=[{"reason": "no_producer_impl", "contract_id": "real"}])
    assert n == 0 and written == [[]]
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "register_spec_contracts" not in body      # the inline pre-audit write is gone
    assert body.index("run_finalize_consumer_audit(") < body.index("_run_xspec_enforce_repair(") \
        < body.index("reverify_after_repair(") < body.index("capture_verdict(") < body.index("register_verified_contracts(")


# ── 5. repaired spec is judged on the repaired diffs ─────────────────────────

class _R:
    def __init__(self, ok):
        self.ok = ok
        self.verdicts, self.contract_ids_checked, self.unresolved_producers = [], ["c"], []
        self.error_message = "" if ok else "DIVERGENCE"


def test_reverify_after_repair_uses_the_repaired_diffs(monkeypatch):
    monkeypatch.setattr(contract_registry, "run_finalize_consumer_audit", lambda **kw: {"checked": 1, "catches": []})

    def _verify(**kw):
        return _R(kw["todo_diffs"].get("repaired") is True)
    stale = [{"reason": "no_registered_producer", "contract_id": "c"}]
    res, catches, diffs = fc.reverify_after_repair(
        _R(False), {"repaired": ["idx:1"], "resolved": True, "diffs": {"repaired": True}}, [_REAL], {"orig": 1}, {},
        tenant_id="t", workspace_id="w", spec_id="s", catches=stale, verify=_verify)
    assert res.ok is True and catches == [] and diffs == {"repaired": True}
    # nothing repaired / not resolved → the original verdict stands (fail closed)
    for er in ({"repaired": [], "resolved": True, "diffs": {"repaired": True}},
               {"repaired": ["idx:1"], "resolved": False, "diffs": {"repaired": True}}, None):
        res, catches, diffs = fc.reverify_after_repair(_R(False), er, [_REAL], {"orig": 1}, {}, tenant_id="t",
                                                       workspace_id="w", spec_id="s", catches=stale, verify=_verify)
        assert res.ok is False and catches is stale and diffs == {"orig": 1}


@pytest.mark.asyncio
async def test_enforce_repair_returns_its_final_diffs():
    c = {"id": "c", "type": "http_api", "endpoint": {"method": "POST", "path": "/api/orders"},
         "producer": {"project_id": "pb", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
    prod = {"C.cs": "+++ b/C.cs\n@@ -1,1 +1,3 @@\n+[Route(\"api/orders\")]\n+public class OrdersController : ControllerBase {\n"
                    "+  [HttpPost] public IActionResult P() => Ok(); }"}
    bad = {"src/a.ts": "+this.http.post('/api/order/create', b);"}
    good = {"src/a.ts": "+this.http.post('/api/orders', b);"}

    async def _re_execute(*, party_key, directive, contracts, todo_diffs, todo_projects):
        return {**todo_diffs, 1: good}
    res = await contract_registry.run_finalize_enforce_repair(
        tenant_id="t", contracts=[c], todo_diffs={0: prod, 1: bad}, todo_projects={0: _BE, 1: _FE},
        re_execute=_re_execute, max_attempts=2, spec_id="s")
    assert res["resolved"] is True and res["repaired"] and res["diffs"][1] == good
    assert verifier.verify_spec_finalize(contracts=[c], todo_diffs=res["diffs"], todo_projects={0: _BE, 1: _FE}).ok


# ── 6. zero-contract pass: pending first, GREEN when clean, verdict box ──────

def test_zero_contract_pass_publishes_green_pending_first_and_fills_the_box(monkeypatch):
    import v2.contracts.contract_status as cs
    calls: list = []

    async def _publish(**kw):
        calls.append(("publish", kw["audit_catches"]))

    async def _pending(**kw):
        calls.append(("pending", [t["sha"] for t in kw["pr_targets"]]))

    async def _rt(project, pid):
        return ("repo", "tok")
    monkeypatch.setattr(cs, "publish_pending_statuses", _pending)
    monkeypatch.setattr(contract_registry, "run_zero_contract_route_check",
                        lambda **kw: {"pooled": 3, "fired": [], "catches": []})
    ms = {"pf": [{"todo_idx": 0, "todo_id": "t0", "project_id": "pf", "commit_sha": "aaa111",
                  "diff_per_file": {"a.ts": "+x"}}]}
    box: dict = {}
    res = _run(fc.zero_contract_route_pass(
        session={"tenant_id": "t"}, milestones_per_project=ms, all_projects={"pf": {"id": "pf", "tenant_id": "t"}},
        spec_id="spec_x", publish=_publish, verdict_box=box, resolve_repo_full_and_token=_rt,
        log=lambda: NS(info=lambda *a, **k: None)))
    assert calls == [("pending", ["aaa111"]), ("publish", [])] and res["published"] == "green"
    assert box == {"enforce_result": None, "audit_catches": [], "finalize_diverged": False, "finalize_reason": ""}
    calls.clear()
    monkeypatch.setattr(contract_registry, "run_zero_contract_route_check",
                        lambda **kw: {"pooled": 0, "fired": [], "catches": [], "skipped": "flag_off"})
    box = {}
    _run(fc.zero_contract_route_pass(session={"tenant_id": "t"}, milestones_per_project=ms,
                                     all_projects={}, spec_id="spec_x", publish=_publish, verdict_box=box,
                                     resolve_repo_full_and_token=_rt, degraded=True,
                                     log=lambda: NS(info=lambda *a, **k: None)))
    # contracts WAIVED + the check skipped → claim nothing, no dangling pending;
    # the 90-minute sweeper's fail-closed RED is the correct verdict there.
    assert calls == [] and box == {}
    calls.clear()
    box = {}
    # A spec that never had contracts publishes SCOPE green instead, else that
    # same sweeper paints correct single-project work RED (2026-09-06 live).
    _run(fc.zero_contract_route_pass(session={"tenant_id": "t"}, milestones_per_project=ms,
                                     all_projects={}, spec_id="spec_x", publish=_publish, verdict_box=box,
                                     resolve_repo_full_and_token=_rt,
                                     log=lambda: NS(info=lambda *a, **k: None)))
    assert calls == [("pending", ["aaa111"]), ("publish", [])] and box["audit_catches"] == []
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "verdict_box=_contract_verdict_box" in body and "if not _ct_http and last_per_project:" in body


# ── 7. registry fact helpers are files-first ─────────────────────────────────

def test_contract_registry_fact_helpers_are_files_first():
    diff = {"Api/Controllers/OffersController.cs": _CS_ROUTE, "web/a.js": "+const a = 1;", "web/b.js": "+const b = 2;",
            "web/c.ts": "+this.http.get('/v1/offers/current');"}
    js_tagged = {"id": "pb", "settings": {"languages": ["javascript"]}}
    assert [(f.method, f.url) for f in contract_registry._producer_facts_from_diff(diff, js_tagged)] == [("GET", "/v1/offers/current")]
    assert ("GET", "/v1/offers/current") in {(f.method, f.url) for f in contract_registry._cons_facts_from_diff(diff, js_tagged)}
    assert contract_registry._producer_routes_by_project({0: diff}, {0: js_tagged}) == {"pb": {("GET", "/v1/offers/current")}}


# ── 8/9. feedforward + route_existence ───────────────────────────────────────

def test_feedforward_refuses_a_lone_unrelated_route():
    assert feedforward.reconcile_endpoint(("GET", "/api/offers/current"), {("GET", "/api/health")}) is None
    assert feedforward.reconcile_endpoint(("GET", "/api/offer/current"), {("GET", "/api/offers/current")}) \
        == ("GET", "/api/offers/current")


def test_route_existence_shares_strip_base_and_folds_versions():
    v = route_existence.route_existence_verdict
    assert v("/api/v1/offers/current", [{"path": "/api/v{version}/offers/current"}]) == "match"
    assert v("/api/v1.0/offers/current", [{"path": "/api/v{version}/offers/current"}]) == "match"
    assert v("/api/v4/offers/current", [{"path": "/api/offers/current"}]) == "match"
    assert v("#{base}/api/offers/current", [{"path": "/api/offers/current"}]) == "match"
    assert v("/https:/host/api/offers/current", [{"path": "/api/offers/current"}]) == "match"
    assert v("/api/v1/offers/${id}", [{"path": "/api/offers/{offerId}"}]) == "match"
    assert v("https://api.stripe.com/v1/charges", [{"path": "api/settings/tickets"}]) == "absent"
    assert v("/v1/tickets", [{"path": "api/settings/tickets"}]) == "mismatch"


# ── 10. commit gate + graft + realign files-first ────────────────────────────

def test_commit_gate_and_graft_guard_are_files_first():
    diff = {"Api/Controllers/OffersController.cs": _CS_ROUTE, "web/a.js": "+const a = 1;", "web/b.js": "+const b = 2;",
            "bff/routes.ts": "+router.get('/v1/offers/current-banner', h);\n+router.get('/health', h);"}
    c = {"id": "real", "type": "http_api", "endpoint": {"method": "GET", "path": "/v1/offers/current"},
         "producer": {"project_id": "p", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
    for langs in ([], ["javascript"], ["csharp"]):
        r = verifier.verify_todo_against_contracts(contracts=[c], todo_idx=0, diff_files=diff,
                                                   project={"id": "p", "settings": {"languages": langs}})
        assert r.ok is True and r.grafts == [], langs
    wrong = {"Api/X.cs": "+++ b/Api/X.cs\n@@ -1,1 +1,3 @@\n+[Route(\"v1/health\")]\n"
                         "+public class HealthController : ControllerBase {\n+  [HttpGet] public IActionResult H() => Ok(); }"}
    r = verifier.verify_todo_against_contracts(contracts=[c], todo_idx=0, diff_files=wrong,
                                               project={"id": "p", "settings": {"languages": ["csharp"]}})
    assert r.ok is False and [v["check"] for v in r.verdicts] == ["endpoint_registered"]
    r = verifier.verify_todo_against_contracts(contracts=[c], todo_idx=0, diff_files={},
                                               project={"id": "p", "settings": {"languages": ["erlang"]}})
    assert r.ok is True and "no contract adapter" in r.error_message


def test_realign_adapter_files_first_already_conforms_and_equal_last_segments():
    assert realign.resolve_adapter({"src/a.ts": "+x"}, {"id": "p", "settings": {}}).__name__.endswith("typescript")
    assert realign.resolve_adapter({}, {"id": "p", "settings": {"languages": ["csharp"]}}).__name__.endswith("csharp")
    assert realign.resolve_adapter({}, {"id": "p", "settings": {}}) is None
    assert realign._paths_related("/api/form", "/api/forms") is False
    assert realign._paths_related("/v1/api/forms", "/api/forms") is True
    assert realign.find_drift("POST", "/v1/courses/filter", [NS(method="GET", url="/v1/courses/filters")]) is None
    text = "api.post('/v1/courses/filter', body);\nreturn api.get('/v1/courses/filters');\n"
    assert realign.file_already_conforms(text, "POST", "/v1/courses/filter")
    assert not realign.file_already_conforms("api.get('/v1/courses/filters');", "POST", "/v1/courses/filter")
    assert realign.file_already_conforms('await _http.PostAsJsonAsync("api/offers/current", dto)', "POST", "/api/offers/current")
    fact = NS(method="GET", url="/v1/courses/filters", file_path="src/x.ts", raw_snippet="api.get(...)")
    recs = realign.run_realign([{"contract_id": "c", "method": "POST", "path": "/v1/courses/filter", "fact": fact}],
                               read_file=lambda rel: text, write_file=lambda *a: (_ for _ in ()).throw(AssertionError("wrote")),
                               git_add=lambda *a: None, llm_call=lambda msgs: {"old": "x", "new": "y"}, apply=True)
    assert recs[0]["status"] == "already-conforms" and recs[0]["applied"] is False
    import claude_runner
    assert "_realign.resolve_adapter(_ct_diffs, project)" in inspect.getsource(claude_runner)


# ── 11. durable order_idx wins ───────────────────────────────────────────────

def test_gate_inputs_and_reexecute_prefer_the_durable_order_idx(monkeypatch):
    import db
    monkeypatch.setattr(db, "fetch_one", lambda q, a=None: {"order_idx": 3})
    assert commit_gate.load_gate_inputs({"todo_index": 1, "todo_id": "todo_9", "spec": {"contracts": [_REAL]}})[1] == 3
    monkeypatch.setattr(db, "fetch_one", lambda q, a=None: None)
    assert commit_gate.load_gate_inputs({"todo_index": 1, "todo_id": "todo_9", "spec": {"contracts": [_REAL]}})[1] == 0
    from v2.orchestration import spec_pipeline_v2 as sp
    seen: dict = {}

    async def _fake_serial(**kw):
        seen["idx"] = kw["idx"]
        return {"diff_per_file": {"f.py": "@@"}}
    monkeypatch.setattr(sp._sp, "_run_one_serial_todo", _fake_serial)
    monkeypatch.setattr(sp._sp, "get_milestone", lambda _mid: None)
    monkeypatch.setattr(sp, "_toi", lambda tid: 4 if tid == "todo_4" else None)
    _run(sp._xspec_reexecute_todo(session={}, wa_send=lambda *a, **k: None, directive="x", total=5, all_projects={},
                                  ms={"milestone_id": "m1", "todo_id": "todo_4", "project_id": "p", "branch": "b"}))
    assert seen["idx"] == 4
    _run(sp._xspec_reexecute_todo(session={}, wa_send=lambda *a, **k: None, directive="x", total=5, all_projects={},
                                  ms={"milestone_id": "m1", "todo_idx": 2, "project_id": "p", "branch": "b"}))
    assert seen["idx"] == 2


# ── 12/13/14. every drop path rebinds contracts AND dag; loud producer drop ──
_CT = {"id": "offer_api", "type": "http_api", "endpoint": {"method": "GET", "path": "/v1/offers/current"},
       "producer": {"project_id": "pb", "todo_idx": 1}, "consumers": [{"project_id": "pc", "todo_idx": 2}]}


def test_rebind_helpers_remap_dag_accept_numeric_strings_and_name_producer_drops():
    assert rebind._idx({"todo_idx": "1"}) == 1 and rebind._idx({"todo_idx": True}) is None and rebind._idx({"todo_idx": "x"}) is None
    d = {"todos": ["a", "b", "c"], "contracts": [{**copy.deepcopy(_CT), "producer": {"project_id": "pb", "todo_idx": "1"}}],
         "dag": [{"prerequisite": 1, "dependent": 2}, {"prerequisite": 0, "dependent": 1}]}
    rebind.compact_todos(d, {0})
    assert d["todos"] == ["b", "c"] and d["dag"] == [{"prerequisite": 0, "dependent": 1}]
    assert (d["contracts"][0]["producer"]["todo_idx"], d["contracts"][0]["consumers"][0]["todo_idx"]) == (0, 1)
    assert rebind.vetoed_drop_idxs([_CT], {0, 1}) == {0}
    d = {"todos": ["a", "b", "c"], "contracts": [copy.deepcopy(_CT)], "dag": []}
    rebind.rebind_after_compaction(d, [0, 2], 3)      # the PRODUCER (1) dropped, consumer survives
    assert "offer_api" in d[rebind.REJECTION_KEY] and "GET /v1/offers/current" in d[rebind.REJECTION_KEY] and "'pb'" in d[rebind.REJECTION_KEY]
    d = {"todos": ["a", "b"], "contracts": None}
    rebind.rebind_after_compaction(d, [1], 2)
    assert d["contracts"] is None and rebind.REJECTION_KEY not in d
    from v2.validators import repair
    out = repair._drop_todos_and_rebind({"todos": ["a", "b", "c"], "contracts": [copy.deepcopy(_CT)],
                                         "dag": [{"prerequisite": 1, "dependent": 2}]}, ["a", "b", "c"], {0})
    assert out["dag"] == [{"prerequisite": 0, "dependent": 1}] and out["contracts"][0]["producer"]["todo_idx"] == 0
    assert rebind.REJECTION_KEY not in out
    from v2.orchestration import spec_orchestrator
    src = inspect.getsource(spec_orchestrator)
    assert "compact_todos(parsed, _drop_idx)" in src and "vetoed_drop_idxs(parsed.get(\"contracts\")" in src


_PA, _PB, _PC = "pa", "pb", "pc"


def _spec(todos, contracts, dag, roles=None):
    roles = roles or {_PA: "edit", _PB: "edit", _PC: "edit"}
    return {"intent": "x", "scope_hint": "feature",
            "projects": {p: {"role": r, "why": "w", "expected_change": "e", "reference_value": ""} for p, r in roles.items()},
            "todos": copy.deepcopy(todos), "contracts": copy.deepcopy(contracts), "dag": copy.deepcopy(dag), "coverage": []}


_T0 = {"id": "t_out", "title": "Out of scope", "description": "Change `Foo.cs` handler in pa", "edit_project_ids": [_PA]}
_T1 = {"id": "t_api", "title": "Add endpoint", "description": "Add `OffersController.cs` GET /v1/offers/current",
       "edit_project_ids": [_PB]}
_T2 = {"id": "t_ui", "title": "Wire UI", "description": "Wire `offers.service.ts` to GET /v1/offers/current",
       "edit_project_ids": [_PC], "depends_on_todos": ["Add endpoint"]}
_CT01 = {**_CT, "producer": {"project_id": _PB, "todo_idx": 0}, "consumers": [{"project_id": _PC, "todo_idx": 1}]}


def test_scope_lock_drop_remaps_dag_with_the_contracts():
    from v2.agents.spec_generator import _enforce_scope_lock, _validate_spec_json
    d = _spec([_T0, _T1, _T2], [_CT], [{"prerequisite": 1, "dependent": 2}])
    ok, why = _validate_spec_json(d, {_PA, _PB, _PC}, scope_lock={_PB, _PC})
    assert ok, why
    assert d["dag"] == [{"prerequisite": 0, "dependent": 1}]
    assert (d["contracts"][0]["producer"]["todo_idx"], d["contracts"][0]["consumers"][0]["todo_idx"]) == (0, 1)
    d = _spec([_T0, _T1, _T2], [_CT], [{"prerequisite": 0, "dependent": 1}])   # OutOfScope→AddEndpoint: removed, not retargeted
    ok, _why = _validate_spec_json(d, {_PA, _PB, _PC}, scope_lock={_PB, _PC})
    assert ok and d["dag"] == []
    assert "rebind_after_compaction(d, kept_old, len(todos))" in inspect.getsource(_enforce_scope_lock)


def test_research_only_producer_drop_rejects_the_spec_loudly():
    from v2.agents.spec_generator import _validate_spec_json
    tr = {"id": "t_inv", "title": "Investigate the offer schema in backend",
          "description": "Investigate the offer schema in `Offer.cs`", "edit_project_ids": [], "reference_project_ids": [_PB]}
    d = _spec([tr, _T2], [_CT01], [], roles={_PB: "reference", _PC: "edit"})
    ok, why = _validate_spec_json(d, {_PB, _PC})
    assert ok is False and "offer_api" in why and "GET /v1/offers/current" in why and "producer todo" in why
    assert rebind.REJECTION_KEY not in d


# ── 15. coverage_names_todo ──────────────────────────────────────────────────

def test_coverage_names_todo_exact_or_token_set_only():
    cov = [{"status": "missing", "addressed_by_todo": "Offer endpoint"}]
    assert intent.coverage_names_todo(cov, "Offer endpoint docs page") is False
    assert intent.coverage_names_todo(cov, "offer  ENDPOINT") is True
    assert intent.coverage_names_todo([{"status": "missing", "addressed_by_todo_id": "t1"}], "anything", "t1") is True
    assert intent.producer_creates_endpoint(todos=[{"title": "Offer endpoint"}, {"title": "Offer endpoint docs page"}],
                                            coverage=cov, producer={"todo_idx": 1}, path="/v1/whatever/thing") == ""


# ── 16/17/18. HTTP-typed gates, reverse derived pair, idempotent re-validate ─

def test_requires_contracts_gates_count_only_http_contracts():
    from v2.agents import spec_generator as sg
    from v2.agents.spec_generator import _validate_spec_json
    assert len(schema.http_contracts([{"type": "shared_dto"}, {"type": "http_api"}, {}])) == 2   # untyped = http_api
    assert fc.has_http_contracts([{"type": "shared_dto"}]) is False and fc.has_http_contracts([{"type": "http_api"}])
    d = _spec([_T1, _T2], [], [], roles={_PB: "edit", _PC: "edit"})
    ok, why = _validate_spec_json(d, {_PB, _PC})
    assert ok is False and "multi_project_requires_contracts" in why
    assert [c["type"] for c in d["contracts"]] == ["shared_dto"]     # the derived floor alone is not a contract
    src = inspect.getsource(sg.generate_spec)
    assert "if not _http_contracts(_spec_contracts):" in src


def test_merge_derived_skips_a_pair_whose_reverse_is_a_model_contract():
    from v2.agents.spec_generator import _validate_spec_json
    model = [{"id": "m", "producer": {"todo_idx": 0}, "consumers": [{"todo_idx": 1}]}]
    derived = [{"id": "derived_link_1_0", "producer": {"todo_idx": 1}, "consumers": [{"todo_idx": 0}]},
               {"id": "derived_link_0_2", "producer": {"todo_idx": 0}, "consumers": [{"todo_idx": 2}]}]
    assert [c["id"] for c in derive.merge_derived_contracts(model, derived)] == ["m", "derived_link_0_2"]
    t1 = {**_T1, "depends_on_todos": ["Wire UI"]}     # a loose reverse dependency note on the producer
    d = _spec([t1, _T2], [_CT01], [], roles={_PB: "edit", _PC: "edit"})
    ok, why = _validate_spec_json(d, {_PB, _PC})
    assert ok, why
    assert [c["id"] for c in d["contracts"]] == ["offer_api"]


def test_revalidating_a_hardened_spec_is_idempotent():
    from v2.agents.spec_generator import _validate_spec_json
    d = _spec([_T1, _T2], [_CT01], [], roles={_PB: "edit", _PC: "edit"})
    ok1, why1 = _validate_spec_json(d, {_PB, _PC})
    assert ok1, why1
    snap = copy.deepcopy(d)
    ok2, why2 = _validate_spec_json(d, {_PB, _PC})
    assert ok2, why2
    assert d["todos"] == snap["todos"] and d["contracts"] == snap["contracts"]
    assert [t["data"]["title"] for t in d["todos"]] == ["Add endpoint", "Wire UI"]
    assert d["todos"][1]["data"]["depends_on_todos"] == ["Add endpoint"]
