"""Contract enforcement audit (2026-09-06) — the from-scratch review of the
cross-repo API contract system. Four audits (spec-gen, per-todo enforcement,
finalize/registry, language extractors) reproduced ~50 defects; this file pins
the fixes that decide a verdict. Grouped by the layer that lied or went silent.

  A. comparison rule — folds every param shape, never agrees on a param-only
     suffix, treats `v{version}` as a version wildcard, strips collapsed hosts.
  B. C# extractor — one pass over the whole diff: `[controller]`/`[action]`/
     `[area]` expand, attribute shapes, method-level [Route], absolute
     templates, MapGroup prefixes, comments/tests skipped, balanced
     constraint folding, inline declarations, header-less diffs.
  C. TypeScript extractor — first-argument evaluator (multi-line calls,
     concatenation params, base-vs-param heads), non-HTTP receivers dropped,
     collision-safe constants, comments/tests skipped, Nest prefixes.
  D. binding layers — an `invented` contract binds nowhere (planner, LAW,
     route_lock, completeness, feedforward, locks, plan gate, DAG, registry);
     the executor LAW is todo-scoped; the commit gate has inputs again.
  E. per-todo gates — param-only facts never "build" a contract; feedforward
     never re-pins onto a root/token route; the redo directive reaches the
     planner AND the executor; the DAG attempt number reaches the budgets.
  F. finalize — a diverged gate is RED even after a STEP C repair; a crashed
     repair is RED; consumer audits judge the AGREEING call; a spec never
     grounds its own ghost; only VERIFIED contracts are registered; gate
     failures become catches the honest-state gate sees; honest state is
     strict by default; the verdict is re-posted on the PR head.
  G. spec-gen — the hardened todo shape is read by the party-project check,
     the derived floor and the intent classifier; a research-only drop
     rebinds contract parties and dag edges.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace as NS

import pytest

from v2 import dag_builder
from v2.contracts import (
    commit_gate,
    compiler,
    contract_registry,
    csharp,
    derive,
    feedforward,
    finalize_gate,
    intent,
    producer_completeness,
    rebind,
    registry,
    route_lock,
    schema,
    typescript,
    verifier,
)
from v2.contracts.resolve import _cmp_key, is_param_only_path, paths_agree, routes_agree
from v2.orchestration import contract_redo, finalize_contracts


# ── A. comparison rule ────────────────────────────────────────────────────
@pytest.mark.parametrize("a,b,expect", [
    ("/v1/x/{id}", "/v1/x/:id", True),                       # Express / atlas shape
    ("/v1/x/{id}", "/v1/x/3f2504e0-4f89-11d3-9a0c-0305e82c3301", True),  # UUID literal
    ("/v1/x", "/#{base}/v1/x", True),                        # Ruby interpolation
    ("/api/v{version}/offers/current", "/api/v1/offers/current", True),  # version template
    ("/api/v1/offers", "/api/v2/offers", False),             # real version difference
    ("/{id}", "/api/offers/{id}", False),                    # param-only suffix agrees with NOTHING
    ("/current", "/v1/coupons/current", True),               # prefix-lost action still agrees
    ("/https:/host/v1/x", "/v1/x", True),                    # collapsed scheme
])
def test_paths_agree_matrix(a, b, expect):
    assert paths_agree(a, b) is expect, (a, b, _cmp_key(a), _cmp_key(b))


def test_param_only_and_legacy_garbage_fold():
    assert is_param_only_path("/{id}") and is_param_only_path("/") and is_param_only_path("/{p}/{p}")
    assert _cmp_key("/admin/x/{id{int}}") == "/admin/x/{p}"
    assert routes_agree("GET", "/v1/admin/x/{id}", "GET", "/admin/x/{id{int}}")


# ── B. C# extractor ───────────────────────────────────────────────────────
def _cs(files):
    return {(f.method, f.url) for f in csharp.extract_producer_facts(files)}


def test_csharp_tokens_expand_from_class_and_file():
    facts = _cs({"Controllers/AccountController.cs":
                 "+++ b/Controllers/AccountController.cs\n@@ -10,3 +10,6 @@\n"
                 " [ApiController]\n [Route(\"api/[controller]\")]\n"
                 " public class AccountController : ControllerBase\n {\n"
                 "+    [HttpPost(\"requestotplogin\")]\n"
                 "+    public IActionResult RequestOtpLogin() => Ok();\n }"})
    assert facts == {("POST", "/api/Account/requestotplogin")}
    assert routes_agree("POST", "/api/account/requestotplogin", "POST", "/api/Account/requestotplogin")
    facts = _cs({"Controllers/OffersController.cs":
                 "+++ b/Controllers/OffersController.cs\n@@ -1,3 +1,6 @@\n"
                 " [Route(\"api/v{version:apiVersion}/[controller]/[action]\")]\n"
                 " public class OffersController : ControllerBase\n {\n"
                 "+    [HttpGet]\n+    public async Task<IActionResult> Current() => Ok();\n }"})
    assert facts == {("GET", "/api/v{version}/Offers/Current")}
    assert routes_agree("GET", "/api/v1/offers/current", "GET", "/api/v{version}/Offers/Current")


def test_csharp_attribute_shapes_and_method_level_route():
    facts = _cs({"Controllers/SettingsController.cs":
                 "+++ b/Controllers/SettingsController.cs\n@@ -1,4 +1,14 @@\n"
                 " [Route(\"api/settings\")]\n public class SettingsController : ControllerBase\n {\n"
                 "+    [HttpGet(\"{id:int}\", Name = \"GetById\")]\n+    public IActionResult GetById(int id) => Ok();\n"
                 "+    [HttpGet(Name = \"List\")]\n+    public IActionResult List() => Ok();\n"
                 "+    [HttpPost, Route(\"updateticket\")]\n+    public IActionResult Update() => Ok();\n"
                 "+    [HttpPost]\n+    [Route(\"addticket\")]\n+    public IActionResult Add() => Ok();\n"
                 "+    [Route(\"tickets\")]\n+    [HttpGet]\n+    public IActionResult Tickets() => Ok();\n }"})
    assert facts == {("GET", "/api/settings/{id}"), ("GET", "/api/settings"),
                     ("POST", "/api/settings/updateticket"), ("POST", "/api/settings/addticket"),
                     ("GET", "/api/settings/tickets")}


def test_csharp_absolute_templates_comments_constraints_and_multi_controller():
    facts = _cs({"Controllers/OffersController.cs":
                 "+++ b/Controllers/OffersController.cs\n@@ -1,2 +1,9 @@\n"
                 " [Route(\"api/offers\")]\n public class OffersController : ControllerBase {\n"
                 "+    // [HttpGet(\"old\")]\n"
                 "+    [HttpGet(\"/health\")]\n+    public IActionResult H() => Ok();\n"
                 "+    [HttpGet(\"~/legacy/offers\")]\n+    public IActionResult L() => Ok();\n"
                 "+    [HttpGet(\"code/{code:regex(^\\\\d{{3}}$)}\")]\n+    public IActionResult C(string code) => Ok();\n }"})
    assert facts == {("GET", "/health"), ("GET", "/legacy/offers"), ("GET", "/api/offers/code/{code}")}
    facts = _cs({"Controllers/Multi.cs":
                 "+++ b/Controllers/Multi.cs\n@@ -1,8 +1,10 @@\n"
                 " [Route(\"api/admin\")]\n public class AdminController : ControllerBase {\n"
                 "     [HttpGet(\"current\")] public IActionResult A() => Ok();\n }\n"
                 " [Route(\"api/public\")]\n public class PublicController : ControllerBase {\n"
                 "+    [HttpGet(\"current\")]\n+    public IActionResult B() => Ok();\n }"})
    assert facts == {("GET", "/api/public/current")}


def test_csharp_minimal_api_groups_inline_decls_headerless_and_tests():
    facts = _cs({"Program.cs": "+++ b/Program.cs\n@@ -1,1 +1,4 @@\n"
                 "+var g = app.MapGroup(\"/api/offers\");\n+g.MapGet(\"/{id}\", handler);\n"
                 "+app.MapGroup(\"/api/v1\").MapGet(\"/x\", handler);\n+app.MapPost(\"/y\", handler);"})
    assert facts == {("GET", "/api/offers/{id}"), ("GET", "/api/v1/x"), ("POST", "/y")}
    # attribute + declaration on ONE line, header-less `+` diff, raw snippet
    assert _cs({"C.cs": "+[Route(\"v1/users\")]\n+    [HttpGet(\"{userId}\")] public IActionResult Get() => Ok();\n"}) \
        == {("GET", "/v1/users/{userId}")}
    assert _cs({"Controllers/S.cs": "        [HttpGet(\"ticketsupportteam\")]\n"
                                    "        public async Task<IActionResult> Get() {}"}) \
        == {("GET", "/ticketsupportteam")}
    assert _cs({"Tests/OffersControllerTests.cs": "+    [HttpGet(\"current\")]\n+    public void T() {}"}) == set()


def test_csharp_consumer_literals():
    facts = {(f.method, f.url) for f in csharp.extract_consumer_facts({"Clients/Api.cs":
        "+++ b/Clients/Api.cs\n@@ -1,1 +1,6 @@\n"
        "+    var r = await _http.GetAsync(\"/api/x\");\n"
        "+    var r2 = await _http.GetAsync($\"{_base}/api/x/{id}\");\n"
        "+    var r3 = await _http.SendAsync(new HttpRequestMessage(HttpMethod.Put, \"/api/x\"));\n"
        "+    var r4 = await _cache.GetAsync(\"offers:current\");\n"
        "+    var r5 = await _http.GetAsync(\"https://api.example.com/v1/x\");\n"
        "+    var r6 = await _http.GetFromJsonAsync<UserDto>(\"/v1/users/{id}\");"})}
    assert facts == {("GET", "/api/x"), ("GET", "/api/x/{p}"), ("PUT", "/api/x"),
                     ("GET", "/v1/x"), ("GET", "/v1/users/{id}")}


# ── C. TypeScript extractor ───────────────────────────────────────────────
def _ts(files):
    return [(f.method, f.url) for f in typescript.extract_consumer_facts(files)]


def test_ts_first_argument_evaluator():
    facts = _ts({"src/app/svc.ts": "+++ b/src/app/svc.ts\n@@ -1,1 +1,9 @@\n"
                 "+  a() { return this.http.get<Offer>(`${this.base}/v1/x/${id}`); }\n"
                 "+  b() { return this.http.post(this.apiUrl + '/api/settings/supportteam', body, opts); }\n"
                 "+  c() { return this.http.delete(environment.api + '/v1/offers/' + id + '/items'); }\n"
                 "+  d() { return this.http.get(`${this.base}/v1/x/${encodeURIComponent(slug)}`); }\n"
                 "+  g() { return this.http.post<X>(\n+      `${this.base}/v1/multi`,\n+      body,\n+    ); }\n"
                 "+  h() { return fetch(`${API}/x`, { method: 'POST' }); }"})
    assert facts == [("GET", "/v1/x/{p}"), ("POST", "/api/settings/supportteam"),
                     ("DELETE", "/v1/offers/{p}/items"), ("GET", "/v1/x/{p}"),
                     ("POST", "/v1/multi"), ("POST", "/x")]


def test_ts_non_http_receivers_comments_tests_and_external_hosts():
    facts = _ts({"src/app/svc.ts": "+++ b/src/app/svc.ts\n@@ -1,1 +1,6 @@\n"
                 "+  const v = this.route.snapshot.paramMap.get('id'); const f = this.form.get('email');\n"
                 "+  this.cache.get('offers'); this.cache.delete('offers'); this.translate.get('KEY.SUB');\n"
                 "+  // return this.http.get('/v1/old-offers')\n"
                 "+  this.http.get('https://maps.googleapis.com/maps/api/geocode/json');\n"
                 "+  api.get('/offers');"})
    # Re-pinned 2026-09-06 (PR 461, extractor audit item v): a concrete
    # THIRD-PARTY host (maps.googleapis.com) is not a call to the project's
    # own backend and must not become a route fact the gates judge a todo on;
    # only localhost / an interpolated head keeps its path.
    assert facts == [("GET", "/offers")]
    assert _ts({"src/app/svc.spec.ts": "+++ b/src/app/svc.spec.ts\n@@ -1,1 +1,1 @@\n+ http.get('/v1/test-only');"}) == []


def test_ts_constant_collisions_are_unresolved_not_wrong():
    diff = ("+++ b/src/app/api.ts\n@@ -1,1 +1,4 @@\n"
            "+export const API = { NDO: { CURRENT: '/v1/national-day-offer/current' }, "
            "COURSES: { CURRENT: '/v1/courses/current', LIST: '/v1/courses' } };\n"
            "+  x() { return this.http.get(API.COURSES.CURRENT); }\n"
            "+  y() { return this.http.get(API.COURSES.LIST); }\n"
            "+  z() { return this.http.put(NDO.update.replace('{id}', String(id)), body); }")
    facts = _ts({"src/app/api.ts": diff})
    assert ("GET", "/v1/courses") in facts
    assert not any(u == "/v1/national-day-offer/current" for _, u in facts)   # collision → no guess


def test_ts_base_vs_param_heads_and_nest_prefix():
    assert typescript._is_base_ident("apiUrl") and typescript._is_base_ident("BASE_URL")
    assert typescript._is_base_ident("courseUrl")
    assert not typescript._is_base_ident("originId") and not typescript._is_base_ident("slug")
    facts = {(f.method, f.url) for f in typescript.extract_producer_facts({"src/offers.controller.ts":
        "+++ b/src/offers.controller.ts\n@@ -1,1 +1,4 @@\n @Controller('offers')\n export class C {\n"
        "+  @Get(':id') a() {}\n+  @Get() b() {}\n+  @Post('current') c() {}\n }"})}
    assert facts == {("GET", "/offers/{id}"), ("GET", "/offers"), ("POST", "/offers/current")}
    assert typescript._http_paths_equivalent("/v1/users/{id}", "/api/v1/users/{userId}")


# ── D. an invented contract binds nowhere ─────────────────────────────────
_INV = {"id": "ghost", "type": "http_api", "grounding": "invented",
        "endpoint": {"method": "POST", "path": "/api/ghost"}, "status": "locked",
        "producer": {"project_id": "pb", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
_REAL = {"id": "real", "type": "http_api", "endpoint": {"method": "GET", "path": "/v1/offers/current"},
         "status": "locked", "producer": {"project_id": "pb", "todo_idx": 0},
         "consumers": [{"project_id": "pf", "todo_idx": 1}]}


def test_is_ungrounded_and_binding_filter():
    assert schema.is_ungrounded(_INV) and not schema.is_ungrounded(_REAL)
    assert [c["id"] for c in schema.binding_contracts([_INV, _REAL, "x"])] == ["real"]


def test_registry_rows_and_dag_edges_skip_invented():
    rows = contract_registry._build_registry_rows(spec_id="s", tenant_id="t", workspace_id="w",
                                                  contracts=[_INV, _REAL])
    assert [r[2] for r in rows] == ["real"]
    todos = [{"description": "b", "project_ids": ["pb"], "data": {"title": "backend", "edit_project_ids": ["pb"]}},
             {"description": "f", "project_ids": ["pf"], "data": {"title": "frontend", "edit_project_ids": ["pf"]}}]
    res = dag_builder.compute_layers(todos, contracts=[_INV], parallelize_locked=False, use_file_overlap=False)
    assert all("ghost" not in str(w) for w in (res.warnings or []))
    assert len(res.layers) == 1   # no producer→consumer edge from a ghost


def test_per_todo_layers_skip_invented(monkeypatch):
    for mod in (route_lock, producer_completeness, feedforward):
        src = inspect.getsource(mod)
        assert "is_ungrounded" in src, mod.__name__
    assert "_invented_is_demanded" in inspect.getsource(verifier.verify_spec_finalize)
    assert "binding_contracts" in inspect.getsource(__import__("v2.contracts.plan_gate", fromlist=["x"]))


def test_law_is_todo_scoped_and_planner_filters_invented():
    assert compiler.law_role_for_todo(_REAL, "pb", "todo_x", 0) == "producer"
    assert compiler.law_role_for_todo(_REAL, "pf", "", 1) == "consumer"
    assert compiler.law_role_for_todo(_REAL, "pb", "", 5) == ""
    from v2.orchestration import spec_pipeline
    assert '_c.get("grounding") != "invented"' in inspect.getsource(spec_pipeline)
    import claude_runner
    src = inspect.getsource(claude_runner._contract_law_for_executor)
    assert "law_role_for_todo" in src and "is_ungrounded" in src


def test_commit_gate_inputs_come_from_the_durable_spec(monkeypatch):
    import db
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"contracts": [_INV, _REAL]})
    monkeypatch.setattr(db, "fetch_one", lambda sql, params=None: {"order_idx": 3})
    contracts, idx0, tid = commit_gate.load_gate_inputs({"spec_id": "spec_1", "todo_id": "todo_9"})
    assert [c["id"] for c in contracts] == ["real"] and idx0 == 3 and tid == "todo_9"
    import claude_runner
    assert "load_gate_inputs" in inspect.getsource(claude_runner)


# ── E. per-todo gates ─────────────────────────────────────────────────────
def test_param_only_facts_never_build_a_contract():
    facts = [NS(method="GET", url="/{id}"), NS(method="GET", url="/")]
    assert producer_completeness._built(("GET", "/api/coupons/current"), facts) is False
    assert producer_completeness._built(("GET", "/api/coupons/current"), [NS(method="GET", url="/current")]) is True


def test_feedforward_never_repins_onto_garbage():
    assert feedforward.reconcile_endpoint(("GET", "/api/offers/current"),
                                          {("GET", "/"), ("GET", "/{id}"), ("GET", "/api/[controller]/x")}) is None
    assert feedforward.reconcile_endpoint(("GET", "/api/offers/current"), {("POST", "/api/offers/current")}) \
        == ("POST", "/api/offers/current")


def test_redo_directive_reaches_planner_and_executor():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._run_one_todo_one_project_v2)
    assert "feedback=feedback" in src and "Corrective directive from the previous attempt" in src
    assert 'feedback=""' not in src.split("_run_one_serial_todo(")[1].split(")")[0]
    call = inspect.getsource(sp._run_one_todo_full_pipeline_v2)
    assert "feedback=feedback," in call
    fb = sp._retry_feedback(2, "CONTRACT_ROUTE_LOCK_VIOLATION — " + "x" * 900)
    assert fb.startswith("CONTRACT REDO") and "x" * 900 in fb
    assert "prev_error" in inspect.signature(sp._parallel_prepare_retry).parameters
    assert "mark_contract_redo_replan" in inspect.getsource(sp._parallel_prepare_retry)


def test_enforcement_attempt_uses_the_dag_stamped_attempt():
    att = contract_redo.enforcement_attempt_no({"data": {}}, {"attempt_no": 3}, 0,
                                               lambda s: {"auto_retry_count": {"0": 1}})
    assert att == 3
    att = contract_redo.enforcement_attempt_no({"data": {}}, {}, 0, lambda s: {"auto_retry_count": {"0": 2}})
    assert att == 2
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._enforce_contracts_after_todo)
    assert "_cr.enforcement_attempt_no(" in src and "_sc_att = _att" in src and "_rc_att = _att" in src


@pytest.mark.asyncio
async def test_enforce_repair_crash_fails_closed():
    def _boom(**kw):
        raise RuntimeError("treaty verify exploded")

    async def _re(**kw):
        return None
    res = await contract_registry.run_finalize_enforce_repair(
        tenant_id="t", contracts=[_REAL], todo_diffs={}, todo_projects={},
        re_execute=_re, re_verify=_boom, spec_id="s")
    assert res["resolved"] is False and res["residual"][0]["reason"] == "enforce_crashed"


def test_consumer_audit_judges_the_agreeing_call(monkeypatch):
    cons = {"src/a.ts": "+this.http.get('/api/account/me');\n+this.http.post('/v1/offers/current', body);"}
    fe = {"id": "pf", "settings": {"languages": ["typescript"]}}
    contract = {"id": "c", "type": "http_api", "endpoint": {"method": "POST", "path": "/v1/offers/current"},
                "producer": {"project_id": "pb", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
    seen = []
    res = contract_registry.audit_consumer_endpoints(
        tenant_id="t", contracts=[contract], todo_diffs={1: cons}, todo_projects={1: fe},
        producer_lookup=lambda t, m, p: seen.append((m, p)) or [{"contract_id": "c", "producer_project_id": "pb"}])
    assert seen and seen[0] == ("POST", "/v1/offers/current")   # not GET /api/account/me
    assert not [c for c in res["catches"] if c.get("reason") == "no_registered_producer"]
    src = inspect.getsource(contract_registry.find_producers_for_endpoint)
    assert "spec_id <> %s" in src   # a spec never grounds its own ghost


def test_only_verified_contracts_are_registered_and_failures_become_catches():
    r = NS(contract_ids_checked=["real", "ghost"], unresolved_producers=["ghost"], ok=False,
           error_message="nobody built it",
           verdicts=[{"contract_id": "ghost", "check": "producer_no_diff", "passed": False},
                     {"contract_id": "real", "check": "endpoint_url_consistent", "passed": False},
                     {"contract_id": "real", "check": "producer_unverifiable", "passed": False, "advisory": True}])
    # Re-pinned 2026-09-06 (audit/refutations): a contract with a non-advisory
    # FAILING verdict (`real` diverged) is not registered either — the verifier
    # marks a contract `checked` before comparing, so `checked - unresolved`
    # still registered a promise nobody kept.
    assert finalize_contracts.registerable_contracts(r, [_INV, _REAL]) == []
    r_ok = NS(contract_ids_checked=["real"], unresolved_producers=[], verdicts=[])
    assert [c["id"] for c in finalize_contracts.registerable_contracts(r_ok, [_INV, _REAL])] == ["real"]
    assert finalize_contracts.registerable_contracts(
        r_ok, [_REAL], catches=[{"reason": "no_producer_impl", "contract_id": "real"}]) == []
    catches = finalize_contracts.verifier_failures_as_catches(r, [_INV, _REAL])
    assert {(c["reason"], c["contract_id"]) for c in catches} == {("no_producer_impl", "ghost"),
                                                                   ("finalize_divergence", "real")}
    box: dict = {}
    merged = finalize_contracts.capture_verdict(box, r, [_INV, _REAL], {"attempted": 0}, [{"reason": "x"}])
    assert len(merged) == 3 and box["finalize_diverged"] is True and box["finalize_reason"] == "nobody built it"
    # the honest-state gate sees them (unbuilt reasons) and is STRICT by default
    v = finalize_gate.contract_downgrade_verdict(enforce_result=None, audit_catches=catches,
                                                 current_spec_state="completed", tenant_id="")
    assert v["downgrade"] is True and v["new_state"] == "partial_success" and "ghost" in v["unbuilt"]


def test_verifier_self_heal_guard_and_invented_demand(monkeypatch):
    be = {"id": "pb", "settings": {}}
    fe = {"id": "pf", "settings": {}}
    # producer built only an unrelated route → NOT healed onto it, divergence stands
    prod = {"Controllers/H.cs": "+++ b/Controllers/H.cs\n@@ -1,1 +1,3 @@\n+[Route(\"api/health\")]\n"
                                "+public class HealthController : ControllerBase {\n"
                                "+  [HttpGet] public IActionResult G() => Ok(); }"}
    cons = {"src/a.ts": "+this.http.post('/api/orders', body);"}
    c = {"id": "c_heal", "type": "http_api", "endpoint": {"method": "POST", "path": "/api/orders"},
         "producer": {"project_id": "pb", "todo_idx": 0}, "consumers": [{"project_id": "pf", "todo_idx": 1}]}
    r = verifier.verify_spec_finalize(contracts=[c], todo_diffs={0: prod, 1: cons},
                                      todo_projects={0: be, 1: fe})
    assert c["endpoint"]["path"] == "/api/orders" and not r.reconciled
    # an invented contract is skipped unless a consumer actually calls it
    inv = dict(_INV, endpoint={"method": "POST", "path": "/api/ghost"})
    r = verifier.verify_spec_finalize(contracts=[inv], todo_diffs={0: {}, 1: {"src/b.ts": "+this.http.get('/x');"}},
                                      todo_projects={0: be, 1: fe})
    assert r.contract_ids_checked == [] and r.ok is True
    r = verifier.verify_spec_finalize(contracts=[inv], todo_diffs={0: {}, 1: {"src/b.ts": "+this.http.post('/api/ghost', b);"}},
                                      todo_projects={0: be, 1: fe}, producer_routes_lookup=lambda p: [])
    assert r.ok is False and "ghost" in r.unresolved_producers


def test_files_first_adapter_selection():
    diff = {"Controllers/A.cs": "+[Route(\"api/a\")]\n+public class AController : ControllerBase {\n"
                                "+  [HttpGet(\"x\")] public IActionResult X() => Ok(); }",
            "src/a.ts": "+this.http.get('/api/a/x');", "src/b.ts": "+// noop"}
    tagged_wrong = {"id": "p", "settings": {"languages": ["javascript"]}}
    prod = {(f.method, f.url) for f in registry.producer_facts_for_diff(diff, tagged_wrong)}
    cons = {(f.method, f.url) for f in registry.consumer_facts_for_diff(diff, tagged_wrong)}
    assert ("GET", "/api/a/x") in prod and ("GET", "/api/a/x") in cons


def test_status_is_reposted_on_the_pr_head_and_pending_is_first():
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "publish_pending_early(" in body
    assert body.index("publish_pending_early(") < body.index("_verify_finalize(")
    # 2026-11-02: the re-post moved into finalize_contracts.after_pr_open (PR-ready
    # notice first, then the one route check on the PR head).
    assert "after_pr_open(" in body
    assert "repost_contract_status_on_head(" in inspect.getsource(finalize_contracts.after_pr_open)
    # Re-pinned 2026-09-06 (audit/refutations): the registry write runs AFTER
    # the consumer/producer audits + STEP C (`register_verified_contracts`),
    # filtered by the verdicts + unbuilt catches — never before them.
    assert "register_verified_contracts(" in body
    assert body.index("run_finalize_consumer_audit(") < body.index("register_verified_contracts(")
    assert body.index("reverify_after_repair(") < body.index("register_verified_contracts(")
    assert 'exec_result.get("ok") is False' in inspect.getsource(sp._xspec_reexecute_todo)


def test_stale_atlas_rows_still_prove_presence(monkeypatch):
    import atlas.db as adb
    monkeypatch.setattr(adb, "producer_routes_for",
                        lambda *a, **k: [{"method": "GET", "path": "/v1/x", "indexed_at": "2000-01-01T00:00:00Z"}])
    rows = finalize_contracts.atlas_producer_routes_lookup("t")({"id": "p", "workspace_id": "w"})
    assert rows and rows[0]["path"] == "/v1/x" and rows[0]["stale"] is True


# ── G. spec-gen ───────────────────────────────────────────────────────────
def test_hardened_todo_shape_is_read_everywhere():
    hardened = {"description": "Add National Day offer admin endpoints", "project_ids": ["pb"],
                "data": {"title": "Add National Day offer admin endpoints", "edit_project_ids": ["pb"],
                         "depends_on_todos": []}}
    assert rebind.todo_edit_ids(hardened) == ["pb"]
    assert rebind.todo_edit_ids({"edit_project_ids": ["pf"]}) == ["pf"]
    assert intent.todo_creates_resource(hardened, "/v1/national-day-offer")
    assert intent.coverage_names_todo([{"status": "missing", "addressed_by_todo_id": "t1"}], "", "t1")
    todos = [{"description": "be", "project_ids": ["pb"], "data": {"title": "Backend API", "depends_on_todos": []}},
             {"description": "fe", "project_ids": ["pf"], "data": {"title": "Frontend", "depends_on_todos": ["Backend API"]}}]
    assert derive.derive_contracts(todos), "the derived floor must see hardened titles/deps"


def test_research_only_drop_rebinds_parties_and_dag():
    d = {"contracts": [{"id": "c", "producer": {"project_id": "pb", "todo_idx": 1},
                        "consumers": [{"project_id": "pf", "todo_idx": 2}]}],
         "dag": [{"prerequisite": 1, "dependent": 2}, {"prerequisite": 0, "dependent": 1}]}
    rebind.rebind_after_compaction(d, [1, 2], 3)   # todo 0 (research) dropped
    assert d["contracts"][0]["producer"]["todo_idx"] == 0
    assert d["contracts"][0]["consumers"][0]["todo_idx"] == 1
    assert d["dag"] == [{"prerequisite": 0, "dependent": 1}]
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator._validate_spec_json)
    assert "_kept_old_idxs.append(i)" in src and "rebind_after_compaction" in src
    assert "_todo_edit_ids(_ptodo)" in src and "_todo_edit_ids(_ctodo)" in src


def test_repost_signature_matches_the_pipeline_call_and_wrapper_fails_closed():
    """2026-09-06 skeptic finding: the PR-head re-post was called with a
    misspelled keyword (TypeError after every PR open on a contract spec)."""
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "resolve_repo_full_and_token=_resolve_repo_full_and_token" in body
    assert "resolve_repo_token=" not in body
    assert "resolve_repo_full_and_token" in inspect.signature(finalize_contracts.repost_contract_status_on_head).parameters
    wrapper = inspect.getsource(sp._run_xspec_enforce_repair)
    assert "enforce_crashed_result(" in wrapper and "return empty" not in wrapper
    assert contract_redo.enforce_crashed_result({"attempted": 0}, RuntimeError("x"))["residual"][0]["reason"] == "enforce_crashed"


def test_in_spec_producer_is_never_a_registry_ghost():
    """Own-spec exclusion must not turn a correct NEW in-spec endpoint into a
    `no_registered_producer` ghost (skeptic finding, 2026-09-06)."""
    fe = {"id": "pf", "settings": {"languages": ["typescript"]}}
    be = {"id": "pb", "settings": {}}
    cons = {"src/a.ts": "+this.http.get('/v1/offers/current');"}
    prod = {"C.cs": "+[Route(\"v1/offers\")]\n+public class OffersController : ControllerBase {\n+  [HttpGet(\"current\")] public IActionResult C() => Ok(); }"}
    res = contract_registry.audit_consumer_endpoints(
        tenant_id="t", contracts=[_REAL], todo_diffs={0: prod, "todo_be": prod, 1: cons, "todo_fe": cons},
        todo_projects={0: be, "todo_be": be, 1: fe, "todo_fe": fe}, producer_lookup=lambda t, m, p: [])
    assert not [c for c in res["catches"] if c.get("reason") == "no_registered_producer"]
    # a contract whose producer is NOT in this spec still consults the registry
    foreign = dict(_REAL, producer={"project_id": "px", "todo_idx": 7, "todo_id": "todo_zz"})
    res = contract_registry.audit_consumer_endpoints(
        tenant_id="t", contracts=[foreign], todo_diffs={1: cons, "todo_fe": cons},
        todo_projects={1: fe, "todo_fe": fe}, producer_lookup=lambda t, m, p: [])
    assert [c for c in res["catches"] if c.get("reason") == "no_registered_producer"]


# ── merge critic 2026-09-06 (audit branches integration) ─────────────────────

def test_treaty_verify_passes_a_wildcard_producer_fact_declared_first():
    """3(iii): `_endpoint_matches` is (fact, treaty) at every call site but the
    shared rule is (declared, extracted) — fact-first made a Django `path()`
    producer (`ANY` verb) RED at STEP C while the per-todo gates passed it."""
    from v2.contracts import contract_registry as cr
    assert cr._endpoint_matches("ANY", "/api/items/{id}/", "GET", "/api/items/{id}") is True
    assert cr._endpoint_matches("GET", "/api/items/{id}", "ANY", "/api/items/{id}") is False
    assert cr._endpoint_matches("POST", "/api/items", "GET", "/api/items") is False
    import inspect
    assert "_routes_agree(treaty_method, treaty_path, fact_method, fact_path)" in inspect.getsource(cr._endpoint_matches)


def test_feedforward_lone_route_policy_is_about_the_declared_endpoint():
    """3(i): chain both refusals — a prefix-lost candidate (fewer static
    segments) and a route on ANOTHER resource are refused; a same-resource
    sibling action or a near-miss is adopted."""
    from v2.contracts import feedforward as ff
    from v2.contracts.resolve import resources_overlap
    assert resources_overlap("/api/national-day-offer/current", "/api/national-day-offer/live")
    assert not resources_overlap("/api/offers/current", "/api/health")
    assert ff.reconcile_endpoint(("GET", "/api/national-day-offer/current"),
                                 {("GET", "/api/national-day-offer/live")}) == ("GET", "/api/national-day-offer/live")
    assert ff.reconcile_endpoint(("GET", "/api/offers/current"), {("GET", "/api/health")}) is None
    assert ff.reconcile_endpoint(("GET", "/api/NationalDayOffer/current"), {("POST", "/current")}) is None
    assert ff.reconcile_endpoint(("GET", "/api/offer/current"), {("GET", "/api/offers/current")}) == ("GET", "/api/offers/current")


def test_feedforward_refuses_one_route_claimed_by_two_contracts():
    """One built route cannot implement TWO contracts: a producer todo with two
    contracts that built a single (related) route re-pins neither."""
    from v2.contracts import feedforward as ff
    c1 = {"id": "c1", "endpoint": {"method": "GET", "path": "/api/offers/current"}}
    c2 = {"id": "c2", "endpoint": {"method": "GET", "path": "/api/offers/list"}}
    routes = {("GET", "/api/offers/live")}
    assert ff._unambiguous_repins([c1, c2], routes) == []
    assert ff._unambiguous_repins([c1], routes) == [c1]
    # contracts that agree with a built route are not re-pin candidates at all
    c3 = {"id": "c3", "endpoint": {"method": "GET", "path": "/api/offers/live"}}
    assert ff._unambiguous_repins([c3, c1], routes) == [c1]


# ── 2026-09-06 LIVE: the waived-contracts spec (spec_98b4aee9c25, 5 projects) ──

def test_degraded_spec_forces_the_route_existence_pass_but_keeps_the_kill_switch():
    """The spec-gen fast-path degrade WAIVES `multi_project_requires_contracts`
    and promises "enforcement moves to finalize" — but the finalize net was
    gated on `route_existence`, default OFF, so a 5-project spec ran with zero
    contracts, zero per-todo gates (`contract_route_lock_no_contracts` x4) and
    no finalize check at all. `force` flips the DEFAULT only: an explicit
    off still wins."""
    from v2.contracts import contract_registry as cr
    seen = {}

    def _flag(key, tenant_id=None, default=False):
        seen["default"] = default
        return default if seen.get("raw") is None else seen["raw"]

    import flags
    orig = flags.is_on
    flags.is_on = _flag
    try:
        seen["raw"] = None
        r = cr.run_zero_contract_route_check(tenant_id="t", todo_diffs={}, todo_projects={},
                                             spec_id="s", tenant_projects=[], force=False)
        # 2026-11-09 flagship2: default ON for every tenant (force no longer needed)
        assert seen["default"] is True and r.get("skipped") != "flag_off"
        r = cr.run_zero_contract_route_check(tenant_id="t", todo_diffs={}, todo_projects={},
                                             spec_id="s", tenant_projects=[], force=True)
        assert seen["default"] is True and r.get("skipped") != "flag_off"
        seen["raw"] = False          # explicit kill switch beats force
        r = cr.run_zero_contract_route_check(tenant_id="t", todo_diffs={}, todo_projects={},
                                             spec_id="s", tenant_projects=[], force=True)
        assert r.get("skipped") == "flag_off"
    finally:
        flags.is_on = orig


def test_route_existence_with_no_producer_routes_is_skipped_not_green():
    """pooled=0 means the check was BLIND. With consumer calls present that is
    `skipped` (publish nothing), never a GREEN claiming a verification that
    could not run; with no calls at all there is genuinely nothing to check."""
    from v2.contracts import contract_registry as cr
    diff = {"src/a.ts": "+this.http.get('/api/offers/current');\n"}
    blind = cr.route_existence_check(tenant_id="t", todo_diffs={0: diff},
                                     todo_projects={0: {"id": "p", "settings": {"languages": ["typescript"]}}},
                                     producer_pool=[])
    assert blind["pooled"] == 0 and blind["consumer_calls"] == 1
    assert blind["skipped"] == "no_producer_routes" and blind["catches"] == []
    quiet = cr.route_existence_check(tenant_id="t", todo_diffs={0: {"src/a.ts": "+const x = 1;\n"}},
                                     todo_projects={0: {"id": "p", "settings": {"languages": ["typescript"]}}},
                                     producer_pool=[])
    assert quiet["consumer_calls"] == 0 and "skipped" not in quiet
    served = cr.route_existence_check(tenant_id="t", todo_diffs={0: diff},
                                      todo_projects={0: {"id": "p", "settings": {"languages": ["typescript"]}}},
                                      producer_pool=[{"path": "/api/offers/current"}])
    assert served["consumer_calls"] == 1 and served["catches"] == [] and "skipped" not in served


def test_finalize_reads_the_durable_waived_marker(monkeypatch):
    """`contracts_inferred=forced_serial` in specs.analysis (persist_ids) is the
    durable degrade marker; the in-flight session's `contracts_degraded` is the
    fallback. A DB read failure is logged, never raised."""
    import v2.orchestration.finalize_contracts as fc
    import v2.spec as spec_mod
    monkeypatch.setattr(spec_mod, "get_spec",
                        lambda _sid: {"analysis": {"contracts_inferred": "forced_serial"}})
    assert fc.spec_contracts_were_waived("spec_x", {}) is True
    monkeypatch.setattr(spec_mod, "get_spec",
                        lambda _sid: {"analysis": '{"contracts_inferred": "forced_serial"}'})
    assert fc.spec_contracts_were_waived("spec_x", {}) is True
    monkeypatch.setattr(spec_mod, "get_spec", lambda _sid: {"analysis": {}})
    assert fc.spec_contracts_were_waived("spec_x", {}) is False
    assert fc.spec_contracts_were_waived("spec_x", {"data": {"spec": {"contracts_degraded": True}}}) is True

    def _boom(_sid):
        raise RuntimeError("db down")

    monkeypatch.setattr(spec_mod, "get_spec", _boom)
    assert fc.spec_contracts_were_waived("spec_x", {}) is False


def test_pipeline_passes_the_waived_marker_into_the_zero_contract_pass():
    import inspect

    import v2.orchestration.spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "degraded=_fc.spec_contracts_were_waived(_spec_id_for_gate, session)" in body


def test_empty_party_project_is_inferred_or_the_contract_is_dropped():
    """Live 2026-09-06 `contract_route_lock_no_parties`
    (party_keys=[{"prod": "", "cons": [""]}]): a contract whose parties carry
    todo_idx but no project_id passed validation and then bound NOBODY —
    every gate silently no-opped while the spec looked enforced."""
    from v2.contracts.canon import bind_party_projects
    todos = [
        {"edit_project_ids": ["proj_api"]},                    # 0: unambiguous
        {"edit_project_ids": ["proj_web"]},                    # 1: unambiguous
        {"edit_project_ids": ["proj_web", "proj_admin"]},      # 2: ambiguous
    ]
    c = {"id": "get_offers", "type": "http_api",
         "endpoint": {"method": "GET", "path": "/api/offers"},
         "producer": {"todo_idx": 0}, "consumers": [{"todo_idx": 1}]}
    out, rep = bind_party_projects([c], todos)
    assert rep["filled"] == 2 and rep["dropped"] == []
    assert out[0]["producer"]["project_id"] == "proj_api"
    assert out[0]["consumers"][0]["project_id"] == "proj_web"
    assert c["producer"] == {"todo_idx": 0}, "pure: the input is untouched"

    # an ambiguous party cannot be inferred → the http contract is dropped, loudly
    amb = {**c, "consumers": [{"todo_idx": 2}]}
    out2, rep2 = bind_party_projects([amb], todos)
    assert out2 == [] and rep2["dropped"] == ["get_offers"]
    assert "cannot infer" in rep2["reasons"][0]

    # an explicit project_id always wins; a non-http contract is never dropped
    keep = {"id": "dto", "type": "shared_dto", "producer": {"todo_idx": 2}, "consumers": []}
    out3, rep3 = bind_party_projects([keep], todos)
    assert out3 == [keep] and rep3["dropped"] == []
    named = {**c, "producer": {"todo_idx": 2, "project_id": "proj_admin"}}
    out4, rep4 = bind_party_projects([named], todos)
    assert out4[0]["producer"]["project_id"] == "proj_admin" and rep4["dropped"] == []
    # junk survives for the validator to name precisely
    assert bind_party_projects(["nope"], todos)[0] == ["nope"]


def test_validator_binds_party_projects_and_marks_the_spec_degraded():
    import inspect

    from v2.agents import spec_generator as sg
    assert "_bind_parties(_canon_contracts(contracts_raw), d)" in inspect.getsource(sg._validate_spec_json)
    src = inspect.getsource(sg._bind_parties)
    assert "bind_party_projects(contracts_raw, d.get(\"todos\"))" in src
    assert 'd["contracts_degraded"] = True' in src
    d = {"todos": [{"edit_project_ids": ["a", "b"]}],
         "contracts": []}
    kept = sg._bind_parties([{"id": "x", "type": "http_api", "producer": {"todo_idx": 0},
                              "consumers": [{"todo_idx": 0}]}], d)
    assert kept == [] and d["contracts_degraded"] is True


def test_zero_contract_spec_publishes_scope_green_unless_its_contracts_were_waived():
    """A spec with no http contract that publishes NOTHING gets a fail-closed
    `failure` from the 90-minute sweeper (compliance_seed.should_backfill_squad).
    Scope is the honest verdict for genuinely single-project work; a WAIVED-
    contracts spec keeps the fail-closed RED because cross-repo work did happen
    unverified."""
    import asyncio

    import v2.orchestration.finalize_contracts as fc
    from v2.contracts import contract_registry as cr

    published: list = []

    async def _pub(**kw):
        published.append("red" if kw.get("audit_catches") else "green")

    diffs = {0: {"src/a.ts": "+this.http.get('/api/offers/current');\n"}}
    projs = {0: {"id": "p", "settings": {"languages": ["typescript"]}}}
    orig = cr.run_zero_contract_route_check
    orig_collect = fc.collect_finalize_todo_diffs
    fc.collect_finalize_todo_diffs = lambda *a, **k: (diffs, projs)
    try:
        cr.run_zero_contract_route_check = lambda **k: {"skipped": "flag_off", "catches": []}
        out = asyncio.run(fc.zero_contract_route_pass(
            session={"tenant_id": "t"}, milestones_per_project={}, all_projects={},
            spec_id="s", publish=_pub, degraded=False))
        assert out.get("published") == "green" and published == ["green"]

        published.clear()
        out = asyncio.run(fc.zero_contract_route_pass(
            session={"tenant_id": "t"}, milestones_per_project={}, all_projects={},
            spec_id="s", publish=_pub, degraded=True))
        assert "published" not in out and published == [], "waived → fail-closed, no scope GREEN"

        published.clear()
        cr.run_zero_contract_route_check = lambda **k: {
            "catches": [{"reason": "route_not_served", "endpoint": "GET /api/offers/current"}]}
        out = asyncio.run(fc.zero_contract_route_pass(
            session={"tenant_id": "t"}, milestones_per_project={}, all_projects={},
            spec_id="s", publish=_pub, degraded=True))
        assert out.get("published") == "red" and published == ["red"]
    finally:
        cr.run_zero_contract_route_check = orig
        fc.collect_finalize_todo_diffs = orig_collect


# ── 2026-09-06 hunt: the verb-divergence blind spot (guaranteed 405, GREEN) ──

_VD_CS_HEAD = ('@@ -1,5 +1,12 @@\n+[Route("api/offers")]\n'
               '+public class OffersController : ControllerBase\n+{\n')
_VD_GET_ONLY = {"Api/OffersController.cs": _VD_CS_HEAD
                + "+    [HttpGet]\n+    public IActionResult Get() => Ok();\n+}\n"}
_VD_BOTH = {"Api/OffersController.cs": _VD_CS_HEAD
            + "+    [HttpGet]\n+    public IActionResult Get() => Ok();\n"
              "+    [HttpPost]\n+    public IActionResult Create() => Ok();\n+}\n"}


def _vd_run(prod, cons, method="GET", path="/api/offers"):
    from v2.contracts.verifier import verify_spec_finalize
    c = {"id": "x", "type": "http_api", "status": "locked", "grounding": "registry",
         "endpoint": {"method": method, "path": path},
         "producer": {"todo_idx": 0, "project_id": "proj_api"},
         "consumers": [{"todo_idx": 1, "project_id": "proj_web"}]}
    r = verify_spec_finalize(
        contracts=[c], todo_diffs={0: prod, 1: cons},
        todo_projects={0: {"id": "proj_api", "settings": {"languages": ["csharp"]}},
                       1: {"id": "proj_web", "settings": {"languages": ["typescript"]}}},
        tenant_id="t")
    return r.ok, [(v["check"], v["passed"]) for v in r.verdicts]


def _vd_ts(body):
    return {"src/app/o.service.ts": "@@ -1,3 +1,6 @@\n" + body}


def test_finalize_catches_a_same_path_verb_divergence():
    """Producer registers GET /api/offers, consumer calls POST /api/offers — a
    guaranteed 405 on the first click. Both sides used to be method-filtered
    before comparing, so the consumer set came out EMPTY, the loop took the
    'consumer hasn't called it yet' branch and the spec shipped GREEN."""
    ok, verdicts = _vd_run(_VD_GET_ONLY, _vd_ts('+  add() { return this.http.post("/api/offers", {}); }\n'))
    assert ok is False and verdicts == [("endpoint_method_consistent", False)]


def test_verb_divergence_does_not_fire_on_the_legitimate_shapes():
    """A conforming call, a producer that serves BOTH verbs, a consumer that
    calls both, a call to another route, no consumer diff, and an `ANY`
    producer fact (Django urlpatterns serve every verb) are all clean."""
    assert _vd_run(_VD_GET_ONLY, _vd_ts('+  list() { return this.http.get("/api/offers"); }\n')) == (True, [])
    assert _vd_run(_VD_BOTH, _vd_ts('+  add() { return this.http.post("/api/offers", {}); }\n')) == (True, [])
    assert _vd_run(_VD_BOTH, _vd_ts('+  l() { return this.http.get("/api/offers"); }\n'
                                    '+  a() { return this.http.post("/api/offers", {}); }\n')) == (True, [])
    assert _vd_run(_VD_GET_ONLY, _vd_ts('+  o() { return this.http.post("/api/other", {}); }\n')) == (True, [])
    assert _vd_run(_VD_GET_ONLY, {}) == (True, [])
    assert _vd_run({"app/urls.py": "@@ -1,3 +1,4 @@\n+    path('api/offers/', views.offers),\n"},
                   _vd_ts('+  add() { return this.http.post("/api/offers", {}); }\n')) == (True, [])


def test_verb_divergence_is_a_blocking_catch():
    """The new check name must map to a blocking reason — a failure that maps
    to nothing is a silent GREEN (the 'catches mapping is not total' class)."""
    from types import SimpleNamespace

    from v2.contracts.contract_status import contracts_ok
    from v2.orchestration.finalize_contracts import verifier_failures_as_catches
    res = SimpleNamespace(verdicts=[{"contract_id": "x", "check": "endpoint_method_consistent",
                                     "passed": False, "detail": "VERB DIVERGENCE: …"}])
    catches = verifier_failures_as_catches(res, [{"id": "x", "endpoint": {"method": "GET", "path": "/api/offers"}}])
    assert [c["reason"] for c in catches] == ["finalize_divergence"]
    assert contracts_ok(None, catches) is False


def test_producer_completeness_judges_each_project_against_its_own_diff():
    """2026-09-06 hunt (two independent lenses): the gate collected ONE merged
    diff under ONE pid, so on a multi-project todo result a route built in
    project B satisfied project A's contract, and which contracts bound at all
    depended on milestone order."""
    from v2.contracts import producer_completeness as pc
    contracts = [
        {"id": "a_offers", "type": "http_api", "status": "locked", "grounding": "registry",
         "endpoint": {"method": "GET", "path": "/api/offers"},
         "producer": {"todo_idx": 0, "project_id": "proj_a"},
         "consumers": [{"todo_idx": 0, "project_id": "proj_web"}]},
    ]
    # project B builds the route; project A (the producer) builds nothing of it
    todo_result = {"ok": True, "milestones": [
        {"project_id": "proj_a", "todo_id": "t0", "todo_idx": 0,
         "diff_per_file": {"A/Other.cs": '@@ -1,2 +1,4 @@\n+[Route("api/unrelated")]\n'
                                         '+public class O : ControllerBase { [HttpGet] public IActionResult G() => Ok(); }\n'}},
        {"project_id": "proj_b", "todo_id": "t0", "todo_idx": 0,
         "diff_per_file": {"B/OffersController.cs": '@@ -1,2 +1,4 @@\n+[Route("api/offers")]\n'
                                                    '+public class C : ControllerBase { [HttpGet] public IActionResult G() => Ok(); }\n'}},
    ]}
    from v2.contracts import route_lock as rl
    _orig_load = rl.load_contracts_durable
    rl.load_contracts_durable = lambda _s, _sp=None: (contracts, (None, "contracts"))
    try:
        missing = pc.find_missing_producer_endpoints(
            session={"tenant_id": "t"}, todo={"data": {"order_idx": 0}},
            todo_result=todo_result,
            projects={"proj_a": {"id": "proj_a"}, "proj_b": {"id": "proj_b"}},
            spec={"id": "spec_pc_scopes"}, todo_idx=0)
    finally:
        rl.load_contracts_durable = _orig_load
    assert [m["contract_id"] for m in missing] == ["a_offers"], \
        "project B's route must not satisfy project A's contract"
    assert all("/api/unrelated" in b or "GET" in b for m in missing for b in m["built"])


# ── 2026-09-06 round-2 skeptics: narrowing must never rest on PARTIAL evidence ──

def test_django_narrowing_needs_complete_evidence():
    """A class-based view being EDITED (its class line only in the hunk header)
    may keep `def delete` outside every hunk. Narrowing to the handlers that
    happen to be in the diff turned a CORRECT delete producer into a route_lock
    violation plus a CONTRACT_PRODUCER_MISSING redo."""
    from v2.contracts import producer_completeness as pc
    from v2.contracts import python as py
    from v2.contracts import route_lock
    edited_cbv = {
        "shop/urls.py": ("--- a/shop/urls.py\n+++ b/shop/urls.py\n@@ -3,6 +3,7 @@ from . import views\n"
                         " urlpatterns = [\n"
                         "+    path('api/items/<int:id>/', views.ItemDetailView.as_view()),\n ]\n"),
        "shop/views.py": ("--- a/shop/views.py\n+++ b/shop/views.py\n"
                          "@@ -12,7 +12,8 @@ class ItemDetailView(APIView):\n"
                          "     def get(self, request, id):\n+        log.info('get')\n"
                          "         return Response(x)\n"),
    }
    facts = py.extract_producer_facts(edited_cbv)
    assert [(f.method, f.url, f.verb_unverified) for f in facts] == [("ANY", "/api/items/{id}/", True)]
    assert route_lock.check_party("producer", ("DELETE", "/api/items/{id}"), facts) is None
    assert pc._built(("DELETE", "/api/items/{id}"), facts) is True


def test_django_view_name_collision_never_narrows():
    """Two apps both defining `views.detail` used to merge their verb sets into
    one verb-VERIFIED fact — a false GREEN built from an unrelated view."""
    from v2.contracts import python as py
    d = {"polls/urls.py": "@@ -1,2 +1,3 @@\n+    path('api/polls/<int:id>/', views.detail),\n",
         "polls/views.py": "@@ -1,2 +1,4 @@\n+@require_GET\n+def detail(request, id):\n+    return x\n",
         "orders/urls.py": "@@ -1,2 +1,3 @@\n+    path('api/orders/<int:id>/', views.detail),\n",
         "orders/views.py": "@@ -1,2 +1,4 @@\n+@require_POST\n+def detail(request, id):\n+    return x\n"}
    assert sorted((f.method, f.url, f.verb_unverified) for f in py.extract_producer_facts(d)) == [
        ("ANY", "/api/orders/{id}/", True), ("ANY", "/api/polls/{id}/", True)]


def test_drf_router_routes_are_never_a_checked_verb():
    """Router rows are an inference from the base class, not an observation. A
    ModelViewSet restricted by `http_method_names` produced a verb-VERIFIED
    DELETE it never serves."""
    from v2.contracts import python as py
    d = {"app/urls.py": "@@ -1,3 +1,5 @@\n+router = DefaultRouter()\n"
                        "+router.register(r'items', ItemViewSet)\n"
                        "+    path('api/', include(router.urls)),\n",
         "app/views.py": "@@ -1,2 +1,4 @@\n+class ItemViewSet(viewsets.ModelViewSet):\n"
                         "+    http_method_names = ['get', 'head', 'options']\n"}
    facts = py.extract_producer_facts(d)
    assert facts and all(f.verb_unverified for f in facts)


def test_go_handler_verbs_never_leak_across_hunks():
    """A method guard in hunk 2 was credited to hunk 1's function — inventing a
    verb on one handler (false GREEN) and losing the real one (false RED)."""
    from v2.contracts import go, route_lock
    d = {"main.go": "@@ -10,6 +10,7 @@ func main() {\n+\tmux.HandleFunc(\"/api/items/\", handleItem)\n",
         "handlers.go": ("@@ -3,6 +3,7 @@ func handleItem(w http.ResponseWriter, r *http.Request) {\n"
                         "+\tlog.Printf(\"x\")\n \tctx := r.Context()\n"
                         "@@ -30,4 +31,7 @@ func handleAudit(w http.ResponseWriter, r *http.Request) {\n"
                         "+\tif r.Method == http.MethodGet {\n+\t\twriteAudit(w)\n+\t}\n")}
    idx = go._go_handler_verbs(d)
    assert idx.get("handleItem") == set() and idx.get("handleAudit") == {"GET"}
    facts = go.extract_producer_facts(d)
    assert all(f.verb_unverified for f in facts)
    assert route_lock.check_party("producer", ("DELETE", "/api/items/{id}"), facts) is None


def test_subtree_root_and_its_param_child_are_one_registration():
    """A Go subtree registration emits the root AND a synthetic `/{p}` child;
    counting them as two routes made the lone-route re-pin refuse a producer
    that registered exactly one thing."""
    from v2.contracts import feedforward as ff
    from v2.contracts import go
    from v2.contracts.resolve import collapse_param_children
    assert collapse_param_children({("ANY", "/x"), ("ANY", "/x/{p}")}) == {("ANY", "/x")}
    assert collapse_param_children({("GET", "/x"), ("POST", "/x/{p}")}) == {("GET", "/x"), ("POST", "/x/{p}")}
    routes = {(f.method, f.url) for f in go.extract_producer_facts(
        {"main.go": "@@ -10,6 +10,7 @@ func main() {\n"
                    "+\tmux.HandleFunc(\"/api/national-day-offer/live/\", handleLive)\n"})}
    assert ff.reconcile_endpoint(("GET", "/api/national-day-offer/current"), routes) == (
        "ANY", "/api/national-day-offer/live")


def test_a_wildcard_is_never_written_into_a_contract_endpoint():
    """`ANY` is a wildcard fact, not a verb a contract may declare: the re-pin
    adopts the built PATH and keeps the declared method."""
    from v2.contracts import feedforward as ff
    c = {"id": "c", "endpoint": {"method": "GET", "path": "/api/ndo/current"}}
    out = ff._repin_one(c, {("ANY", "/api/ndo/live")}, "t")
    assert out["to"] == {"method": "GET", "path": "/api/ndo/live", "version": 2}
    assert c["endpoint"] == {"method": "GET", "path": "/api/ndo/live"}
    # a wildcard on the SAME path changes nothing → no re-pin at all
    c2 = {"id": "c2", "endpoint": {"method": "GET", "path": "/api/ndo/live"}}
    assert ff._repin_one(c2, {("ANY", "/api/ndo/live")}, "t") is None


def test_dag_redo_counter_never_touches_the_spec_retry_budget():
    """2026-09-06 round-2 skeptic: the DAG driver wrote `auto_retry_count` — the
    per-spec retry BUDGET, the plan-reuse lever and the model-rung ladder — and
    never cleared it on success. Six successful DAG redos exhausted the budget,
    stamped a resumed todo attempt 3, and that silenced BOTH per-todo contract
    gates past _MAX_REDOS: a producer that built nothing shipped GREEN."""
    from v2.orchestration import contract_redo as cr
    session = {"id": "", "data": {"todo_pipeline_v2": {"auto_retry_count": {}}}}
    assert cr.record_retry_attempt(session, 2, 2) == 3
    v2 = session["data"]["todo_pipeline_v2"]
    assert v2[cr.DAG_ATTEMPT_KEY] == {"2": 3}
    assert v2["auto_retry_count"] == {}, "the retry budget is untouched"
    read = (lambda s: s["data"]["todo_pipeline_v2"])
    assert cr.enforcement_attempt_no(session, {}, 2, read) == 3
    assert cr.enforcement_attempt_no(session, {}, 5, read) == 1, "other todos unaffected"


def test_only_a_real_gate_directive_gets_the_your_change_was_right_header():
    """The predicate scanned for the SUBSTRING `CONTRACT_`, so a build failure
    naming a CONTRACT_* symbol — and contract_invalid's own relock — told the
    planner "your change was correct, keep the same files", the opposite of
    what those failures need."""
    from v2.orchestration import contract_redo as cr
    assert cr.is_gate_redo_directive("CONTRACT_PRODUCER_MISSING — BUILD GET /x") is True
    assert cr.is_gate_redo_directive("contract redo: CONTRACT_ROUTE_LOCK_VIOLATION — use GET /y") is True
    assert cr.is_gate_redo_directive("NameError: CONTRACT_STATUS_ENUM is not defined") is False
    assert cr.is_gate_redo_directive("contract relock: CONTRACT_INVALID cleared") is False
    assert cr.planner_redo_section("NameError: CONTRACT_STATUS_ENUM is not defined") == ""
    assert "CONTRACT REDO" in cr.planner_redo_section("CONTRACT_PRODUCER_MISSING — BUILD GET /x")


def test_pipeline_authored_feedback_is_never_shown_as_revising():
    """Only feedback the CUSTOMER wrote is "Revising"; an internal auto-retry or
    contract redo is ordinary "Running"."""
    from v2.orchestration import contract_redo as cr
    assert cr.execution_action_label("please also add a spinner") == "🔄 Revising"
    assert cr.execution_action_label("") == "🔧 Running"
    for internal in ("AUTO-RETRY 2/3: the previous attempt failed",
                     "CONTRACT REDO — the previous attempt implemented …",
                     "## Corrective directive from the previous attempt (binding)"):
        assert cr.execution_action_label(internal) == "🔧 Running", internal


def test_the_redo_directive_survives_the_planner_context_cap():
    """2026-09-06 round-2 skeptic: the planner context is clipped to
    SQ_PLAN_CONTEXT_CHARS (16k) in unified.py, and on an ordinary project the
    assembled context is already 40k+ — an APPENDED redo block was cut in full,
    so the planner never saw the route it had to build."""
    from v2.orchestration import contract_redo as cr
    big = "X" * 40000
    directive = "CONTRACT_PRODUCER_MISSING — BUILD GET /api/national-day-offer/current"
    out = cr.planner_prior_failure_context(big, directive)
    assert out.startswith("## ⚠️ CONTRACT REDO"), "the directive leads the context"
    assert "/api/national-day-offer/current" in out[:16000], "…and survives the 16k clip"
    assert out.endswith(big)
    # every other failure keeps the generic corrective block, appended
    generic = cr.planner_prior_failure_context("ctx", "TypeError: boom")
    assert generic.startswith("ctx")
    assert "YOUR PREVIOUS PLAN ATTEMPT ON THIS MILESTONE FAILED" in generic
    assert "TypeError: boom" in generic


# ── 2026-09-06 round-2 skeptics: no FACTS from untouched code ────────────────

def _cs_facts(d):
    from v2.contracts import csharp as cs
    return sorted((x.method, x.url) for x in cs.extract_producer_facts(d))


def test_csharp_prefix_licence_arms_only_on_a_route_attribute():
    """Adding `[Authorize]`/`[Produces]` to a controller changes no path. Arming
    the changed-prefix licence on ANY added class attribute turned every
    untouched action into a producer fact — false facts that re-pin contracts
    and raise route_lock violations."""
    head = '@@ -5,6 +5,7 @@\n'
    body = (' public class OffersController : ControllerBase\n {\n'
            '     [HttpGet("current")]\n     public IActionResult C() => Ok();\n')
    assert _cs_facts({"Api/OffersController.cs":
                      head + ' [Route("api/offers")]\n+[Authorize]\n' + body}) == []
    assert _cs_facts({"Api/OffersController.cs":
                      head + '-[Route("api/offers")]\n+[Route("api/v2/offers")]\n' + body}) == [
        ("GET", "/api/v2/offers/current")]


def test_csharp_chain_emits_only_the_registrations_that_were_added():
    """Adding one fluent modifier (`.RequireAuthorization()`) to an existing
    chain marked the WHOLE statement added, so every untouched `.MapX` in it
    became a fact and a route_lock violation."""
    assert _cs_facts({"Program.cs":
        '@@ -10,5 +10,6 @@\n var offers = app.MapGroup("/api/offers");\n offers\n'
        '     .MapGet("/current", GetCurrent)\n+    .RequireAuthorization();\n'}) == []
    assert _cs_facts({"Program.cs":
        '@@ -10,5 +10,7 @@\n var offers = app.MapGroup("/api/offers");\n offers\n'
        '+    .MapGet("/current", GetCurrent);\n'}) == [("GET", "/api/offers/current")]


def test_ts_doc_continuations_are_dropped_but_block_delimiters_are_not():
    """A JSDoc `*` prose line became live code once the pre-filter was removed:
    a documented route turned into a consumer fact, and an apostrophe in that
    prose desynced the quote scanner so a genuinely commented-out call below it
    went live too."""
    from v2.contracts import typescript as ts

    def urls(d):
        return sorted((f.method, f.url) for f in ts.extract_consumer_facts(d))
    assert urls({"src/a.ts": "+ * see this.http.get('/api/ghost');\n+ */\n"
                             "+  list() { return this.http.get('/api/real'); }\n"}) == [
        ("GET", "/api/real")]
    assert urls({"src/b.ts": "+ * It's the offers endpoint\n+ */\n"
                             "+  // this.http.get('/api/commented');\n"
                             "+  list() { return this.http.get('/api/real'); }\n"}) == [
        ("GET", "/api/real")]
    assert urls({"src/c.ts": "+/*\n+  this.http.get('/api/inblock');\n+*/\n"
                             "+this.http.post('/api/live', x);\n"}) == [("POST", "/api/live")]
    assert urls({"src/d.ts": "+ /* dead */ this.http.get('/api/live2');\n"}) == [("GET", "/api/live2")]


def test_a_test_fixture_base_never_resolves_a_production_call():
    """`bases_from_diff` read every file of the diff, so a `.spec.ts` mock
    apiUrl resolved a PRODUCTION call and route_lock raised a false violation."""
    from v2.contracts import base_url
    assert base_url._is_test_file("src/app/x.spec.ts") is True
    assert base_url._is_test_file("cypress/e2e/offers.cy.ts") is True
    assert base_url._is_test_file("src/__mocks__/env.ts") is True
    assert base_url._is_test_file("src/environments/environment.ts") is False
    assert base_url.bases_from_diff(
        {"src/app/x.spec.ts": "+export const environment = { apiUrl: 'https://mock/api' };\n"}) == {}
    assert base_url.bases_from_diff(
        {"src/environments/environment.ts": "+export const environment = { apiUrl: 'https://host/api' };\n"})


def test_csharp_leading_slash_class_route_is_still_the_class_prefix():
    """`[Route("/api/[controller]")]` is the idiomatic ASP.NET Core spelling —
    one character from the same route without the slash. Treating any leading
    `/` as "never a class prefix" dropped it, so `[HttpGet("{id}")]` under it
    emitted `/api/Users` and the `{id}` vanished into a false violation."""
    seed = ('@@ -10,4 +10,6 @@ public class UsersController : ControllerBase\n'
            ' [Route("{R}")]\n [HttpGet("{id}")]\n'
            '+    public IActionResult GetById(int id) => Ok();\n')
    for route in ("api/[controller]", "/api/[controller]"):
        assert _cs_facts({"Controllers/UsersController.cs": seed.replace("{R}", route)}) == [
            ("GET", "/api/Users/{id}")], route
    # …while a `~/` template, and a `[Route]` under a KNOWN class prefix, are
    # the action's own absolute route
    assert _cs_facts({"Controllers/UsersController.cs": seed.replace("{R}", "~/legacy/users/{id}")}) == [
        ("GET", "/legacy/users/{id}")]
    assert _cs_facts({"Controllers/OffersController.cs":
        '@@ -1,4 +1,7 @@\n [Route("api/offers")]\n public class OffersController : ControllerBase {\n'
        '+    [Route("/health/offers")]\n+    [HttpGet("{id}")]\n'
        '+    public IActionResult H(int id) => Ok();\n }\n'}) == [("GET", "/health/offers")]


def test_map_methods_reads_every_idiomatic_verb_spelling():
    """Reading only `new[] { "GET" }` made three real, idiomatic registrations
    read as "never registered" — a non-advisory endpoint_registered failure."""
    for verbs in ('["GET", "POST"]', 'new[] { "GET", "POST" }',
                  'new[] { HttpMethods.Get, HttpMethods.Post }',
                  'new List<string> { "GET", "POST" }'):
        assert _cs_facts({"Program.cs": '@@ -1,2 +1,3 @@\n+app.MapMethods("/api/offers", '
                                        + verbs + ', H);\n'}) == [
            ("GET", "/api/offers"), ("POST", "/api/offers")], verbs
    # a verb list that comes from a variable is unknowable → no guessed fact
    assert _cs_facts({"Program.cs": '@@ -1,2 +1,3 @@\n+app.MapMethods("/api/offers", _verbs, H);\n'}) == []


def test_an_unreadable_request_verb_is_no_fact_never_a_get():
    """`new HttpMethod("PATCH")` (the pre-.NET-5 idiom) became a positively
    WRONG `GET` fact and a false consumer violation; `HttpMethod.Parse("PATCH")`
    became the verb `PARSE`."""
    from v2.contracts import csharp as cs
    base = ('@@ -10,1 +10,6 @@ x\n+var req = new HttpRequestMessage\n+{\n+    Method = {M},\n'
            '+    RequestUri = new Uri("/api/offers", UriKind.Relative)\n+};\n')

    def facts(method_expr):
        d = {"Svc.cs": base.replace("{M}", method_expr)}
        return sorted((f.method, f.url) for f in cs.extract_consumer_facts(d))
    assert facts("HttpMethod.Post") == [("POST", "/api/offers")]
    assert facts('new HttpMethod("PATCH")') == [("PATCH", "/api/offers")]
    assert facts('HttpMethod.Parse("PATCH")') == [("PATCH", "/api/offers")]
    assert facts("_verb") == [], "a verb we cannot read is no fact, never a GET"
    # HttpRequestMessage's own default still applies when Method is absent
    d = {"Svc.cs": '@@ -10,1 +10,5 @@ x\n+var req = new HttpRequestMessage\n+{\n'
                   '+    RequestUri = new Uri("/api/offers", UriKind.Relative)\n+};\n'}
    assert [(f.method, f.url) for f in cs.extract_consumer_facts(d)] == [("GET", "/api/offers")]


# ── 2026-09-06 round-2 critic: C1 / T3 / T5 / V4 ────────────────────────────

def test_csharp_chain_survives_a_comment_or_blank_line():
    """A comment-only, blank or `#region` line inside a fluent chain terminated
    the join, so the MapGroup prefix was lost on the registration below it."""
    assert _cs_facts({"Program.cs":
        '@@ -1,3 +1,7 @@\n+var offers = app.MapGroup("/api/offers");\n+offers\n'
        '+    // read one offer\n+\n+    .MapGet("/{id}", GetById);\n'}) == [
        ("GET", "/api/offers/{id}")]


def test_ts_producer_block_comment_interiors_are_blanked_too():
    """The PRODUCER twin of the consumer comment hole: a route inside `/* … */`
    passed endpoint_registered and finalized GREEN on a route nothing serves."""
    from v2.contracts import typescript as ts

    def p(d):
        return sorted((f.method, f.url) for f in ts.extract_producer_facts(d))
    assert p({"src/routes/o.ts": "+/*\n+router.get('/api/v1/ghost', list);\n+*/\n"
                                 "+router.post('/api/v1/live', create);\n"}) == [
        ("POST", "/api/v1/live")]
    assert p({"src/routes/o.ts": "+router.get('/api/v1/offers', list); // was /api/old\n"}) == [
        ("GET", "/api/v1/offers")]
    assert p({"src/o.controller.ts": "+@Controller('offers')\n+export class C {\n"
                                     "+  @Get(':id')\n+  find() {}\n+}\n"}) == [("GET", "/offers/{id}")]


def test_base_url_resolves_one_hop_of_indirection():
    """`private baseUrl = environment.apiUrl` and `axios.create({ baseURL:
    environment.apiUrl })` are the dominant Angular/React shapes; without them
    the doubled `${this.baseUrl}/api/offers` shipped a GREEN 404."""
    from v2.contracts import base_url
    from v2.contracts import typescript as ts
    env = "+export const environment = { apiUrl: 'https://api.example.com/api' };\n"
    assert base_url.bases_from_diff({"src/environments/environment.ts": env,
                                     "src/app/o.service.ts": "+  private baseUrl = environment.apiUrl;\n"}) == {
        "apiurl": "/api", "baseurl": "/api"}
    assert base_url.bases_from_diff({"src/environments/environment.ts": env,
                                     "src/api.ts": "+const c = axios.create({ baseURL: environment.apiUrl });\n"}) == {
        "apiurl": "/api", "baseurl": "/api"}
    # an unknown source stays unknown — never a guessed base
    assert base_url.bases_from_diff({"src/a.ts": "+  private baseUrl = someUnknown.thing;\n"}) == {}
    assert base_url.bases_from_diff({"src/a.ts": "+  private baseUrl = '/api/v2';\n"}) == {"baseurl": "/api/v2"}
    # …and the doubled call is now the URL the BROWSER sends
    facts = ts.extract_consumer_facts(
        {"src/environments/environment.ts": env,
         "src/app/o.service.ts": "+  private baseUrl = environment.apiUrl;\n"
                                 "+  list() { return this.http.get(`${this.baseUrl}/api/offers`); }\n"})
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/api/offers")]


def test_go_verbs_never_leak_from_a_later_non_method_switch():
    """A second `switch r.URL.Query().Get("op")` kept feeding its `case
    "DELETE":` labels into the handler's verb set — fabricating a verb AND
    marking it CHECKED, the worst class: the system asserts it verified."""
    from v2.contracts import go
    d = {"main.go": '@@ -1,2 +1,3 @@\n+\tmux.HandleFunc("/api/items", handleItems)\n',
         "h.go": '@@ -1,2 +1,12 @@\n+func handleItems(w http.ResponseWriter, r *http.Request) {\n'
                 '+\tswitch r.Method {\n+\tcase http.MethodGet:\n+\t\tlist(w)\n'
                 '+\tdefault:\n+\t\thttp.Error(w, "", 405)\n+\t}\n'
                 '+\tswitch r.URL.Query().Get("op") {\n+\tcase "DELETE":\n+\t\tx()\n+\t}\n+}\n'}
    assert [(f.method, f.url, f.verb_unverified) for f in go.extract_producer_facts(d)] == [
        ("GET", "/api/items", False)]


def test_finalize_agrees_with_route_lock_on_a_double_prefix():
    """The layers SPLIT on the S-1 shape: route_lock said RED and burned two
    paid re-dos while finalize, STEP C and the status all said GREEN, so the
    404 shipped anyway. `paths_agree` absorbs the doubled head, so finalize
    needs the same evidence rule the per-todo gate uses."""
    from v2.contracts import route_lock
    from v2.contracts import typescript as ts
    from v2.contracts.contract_status import contracts_ok
    from v2.contracts.verifier import verify_spec_finalize
    from v2.orchestration.finalize_contracts import verifier_failures_as_catches
    env = "+export const environment = { apiUrl: 'https://api.example.com/api' };\n"
    cons = {"src/environments/environment.ts": env,
            "src/app/o.service.ts": "+  list() { return this.http.get(`${environment.apiUrl}/api/offers`); }\n"}
    prod = {"Api/OffersController.cs": '@@ -1,3 +1,7 @@\n+[Route("api/offers")]\n'
                                       '+public class C : ControllerBase\n+{\n+    [HttpGet]\n'
                                       '+    public IActionResult G() => Ok();\n+}\n'}
    facts = ts.extract_consumer_facts(cons)
    assert [(f.method, f.url, f.base_url) for f in facts] == [("GET", "/api/api/offers", "/api")]
    assert route_lock.double_prefix_violation(("GET", "/api/offers"), facts) is not None
    c = {"id": "c", "type": "http_api", "status": "locked", "grounding": "registry",
         "endpoint": {"method": "GET", "path": "/api/offers"},
         "producer": {"todo_idx": 0, "project_id": "p_api"},
         "consumers": [{"todo_idx": 1, "project_id": "p_web"}]}
    r = verify_spec_finalize(
        contracts=[c], todo_diffs={0: prod, 1: cons},
        todo_projects={0: {"id": "p_api", "settings": {"languages": ["csharp"]}},
                       1: {"id": "p_web", "settings": {"languages": ["typescript"]}}}, tenant_id="t")
    assert r.ok is False and [(v["check"], v["passed"]) for v in r.verdicts] == [
        ("consumer_double_prefix", False)]
    # …and it is a BLOCKING catch, never a verdict that maps to nothing
    catches = verifier_failures_as_catches(r, [c])
    assert [x["reason"] for x in catches] == ["finalize_divergence"]
    assert contracts_ok(None, catches) is False


def test_double_prefix_gate_defers_to_a_conforming_sibling_call():
    """A conforming sibling settles it: the consumer does reach the contract's
    route, and ordering a rewrite of a call that already exists left the model
    no edit but an unrelated one."""
    from v2.contracts import route_lock
    from v2.contracts import typescript as ts
    env = "+export const environment = { apiUrl: 'https://api.example.com/api' };\n"
    d = {"src/environments/environment.ts": env,
         "src/app/o.service.ts": "+  bad() { return this.http.get(`${environment.apiUrl}/api/offers`); }\n"
                                 "+  ok() { return this.http.get(`${environment.apiUrl}/offers`); }\n"}
    facts = ts.extract_consumer_facts(d)
    assert route_lock.double_prefix_violation(("GET", "/api/offers"), facts) is None


def _py_facts(d):
    from v2.contracts import python as py
    return sorted((x.method, x.url, x.verb_unverified) for x in py.extract_producer_facts(d))


_DRF_URLS = ("@@ -1,3 +1,5 @@\n+router = DefaultRouter()\n"
             "+router.register(r'items', ItemViewSet)\n"
             "+    path('api/', include(router.urls)),\n")


def test_drf_mixin_viewset_keeps_every_inherited_route():
    """Overriding one action deleted every mixin route, so a correct producer
    got a route_lock violation and a CONTRACT_PRODUCER_MISSING redo."""
    d = {"app/urls.py": _DRF_URLS,
         "app/views.py": "@@ -1,2 +1,5 @@\n+class ItemViewSet(mixins.ListModelMixin, "
                         "mixins.CreateModelMixin, viewsets.GenericViewSet):\n"
                         "+    def create(self, request):\n+        return Response()\n"}
    assert _py_facts(d) == [("GET", "/api/items/", True), ("POST", "/api/items/", True)]


def test_drf_http_method_names_and_action_sub_routes():
    """`http_method_names` really does 405 the rest, and an `@action` serves its
    OWN sub-route: emitting only the six standard routes made a contract on
    `/items/{id}/activate` read as never registered."""
    d = {"app/urls.py": _DRF_URLS,
         "app/views.py": "@@ -1,2 +1,7 @@\n+class ItemViewSet(viewsets.ModelViewSet):\n"
                         "+    http_method_names = ['get', 'head', 'options']\n"
                         "+    @action(detail=True, methods=['post'])\n"
                         "+    def activate(self, request, pk=None):\n+        return Response()\n"}
    assert _py_facts(d) == [("GET", "/api/items/", True),
                            ("GET", "/api/items/{id}/", True),
                            ("POST", "/api/items/{id}/activate/", True)]


def test_drf_each_router_keeps_its_own_mount_prefix():
    """Every route was emitted under the FIRST include's prefix — a false RED on
    the v2 contract and a false GREEN on a v1 route that does not exist."""
    d = {"app/urls.py": "@@ -1,3 +1,8 @@\n+v1_router = DefaultRouter()\n"
                        "+v1_router.register(r'items', ItemReadViewSet)\n"
                        "+v2_router = DefaultRouter()\n"
                        "+v2_router.register(r'items', ItemViewSet)\n"
                        "+    path('api/v1/', include(v1_router.urls)),\n"
                        "+    path('api/v2/', include(v2_router.urls)),\n",
         "app/views.py": "@@ -1,2 +1,4 @@\n+class ItemReadViewSet(viewsets.ReadOnlyModelViewSet):\n"
                         "+    pass\n+class ItemViewSet(viewsets.ModelViewSet):\n+    pass\n"}
    urls = {u for _m, u, _v in _py_facts(d)}
    assert urls == {"/api/v1/items/", "/api/v1/items/{id}/", "/api/v2/items/", "/api/v2/items/{id}/"}
    v2_verbs = {m for m, u, _v in _py_facts(d) if u.startswith("/api/v2/")}
    v1_verbs = {m for m, u, _v in _py_facts(d) if u.startswith("/api/v1/")}
    assert "DELETE" in v2_verbs and "DELETE" not in v1_verbs


def test_a_rejected_milestones_diff_is_not_proof_the_endpoint_was_built():
    """2026-09-06 hunt: a FAILED producer todo's rejected diff was collected at
    finalize and read as evidence — the whole chain went GREEN and the registry
    was poisoned with a route nothing serves. The PROJECT binding still stands
    (so the party resolves and the atlas judges it); only the diff is withheld."""
    from v2.orchestration.finalize_contracts import collect_finalize_todo_diffs
    row = {"todo_idx": 0, "todo_id": "t0", "project_id": "p_api",
           "diff_per_file": {"A.cs": '+[Route("api/offers")] [HttpGet] public IActionResult G() => Ok();'}}
    for status in ("failed", "cancelled"):
        diffs, projs = collect_finalize_todo_diffs(
            {"p_api": [dict(row, status=status)]}, {"p_api": {"id": "p_api"}}, None)
        assert diffs == {"t0": {}, 0: {}}, status
        assert projs["t0"]["id"] == "p_api" and projs[0]["id"] == "p_api", status
    diffs, _ = collect_finalize_todo_diffs(
        {"p_api": [dict(row, status="complete")]}, {"p_api": {"id": "p_api"}}, None)
    assert list(diffs["t0"]) == ["A.cs"]


def test_the_api_base_is_read_from_the_checkout_when_the_diff_lacks_it(tmp_path, monkeypatch):
    """`bases_from_workspace` had NO caller, so a consumer whose environment.ts
    is not in THIS todo's diff had an unknown API base and the doubled
    `${apiUrl}/api/x` shipped a GREEN 404 (round-2 critic, S-1 case h)."""
    import os

    from v2.contracts import base_url as bu
    from v2.contracts import registry, route_lock
    os.makedirs(tmp_path / "src" / "environments", exist_ok=True)
    (tmp_path / "src" / "environments" / "environment.ts").write_text(
        "export const environment = { production: false, apiUrl: 'https://api.example.com/api' };\n")
    assert bu.bases_from_workspace([str(tmp_path)]) == {"apiurl": "/api"}
    d = {"src/app/o.service.ts": "+  list() { return this.http.get(`${environment.apiUrl}/api/offers`); }\n"}
    proj = {"id": "p_web", "settings": {"languages": ["typescript"]}}
    # without a reachable checkout the base stays unknown (never a guess)
    assert [(f.method, f.url, f.base_url) for f in
            registry.consumer_facts_for_diff(d, proj, spec_id="spec_x")] == [("GET", "/api/offers", "")]
    monkeypatch.setattr(bu, "roots_for", lambda _s, _p: [str(tmp_path)])
    facts = registry.consumer_facts_for_diff(d, proj, spec_id="spec_x")
    assert [(f.method, f.url, f.base_url) for f in facts] == [("GET", "/api/api/offers", "/api")]
    assert route_lock.double_prefix_violation(("GET", "/api/offers"), facts) is not None
    # …and the per-todo gate is the caller that passes it
    import inspect
    assert "spec_id=str((spec or {}).get(\"id\") or \"\")" in inspect.getsource(route_lock.find_violations)


def test_a_verifiably_built_endpoint_is_registered_even_if_spec_gen_called_it_invented():
    """`grounding: invented` means "no existing route matched at spec-gen" —
    exactly what a NEW endpoint looks like. Skipping it unconditionally meant a
    route this spec actually shipped was never registered, so the next spec's
    consumer of it was condemned as a ghost."""
    from v2.contracts.contract_registry import _build_registry_rows
    base = {"id": "c", "type": "http_api", "status": "locked", "grounding": "invented",
            "endpoint": {"method": "POST", "path": "/api/offers"},
            "producer": {"todo_idx": 0, "project_id": "p_api"},
            "consumers": [{"todo_idx": 1, "project_id": "p_web"}]}
    assert _build_registry_rows(spec_id="s", tenant_id="t", workspace_id="w",
                                contracts=[base]) == []
    built = {**base, "built_verified": True}
    rows = _build_registry_rows(spec_id="s", tenant_id="t", workspace_id="w", contracts=[built])
    assert len(rows) == 1 and "/api/offers" in rows[0]


def test_step_c_never_points_a_correct_consumer_at_a_diverged_producer():
    """The diff-vs-diff net reported the producer's route as the treaty for the
    consumer even when the producer had ALREADY been flagged as diverging —
    two contradictory directives in one result."""
    from v2.contracts import contract_registry as cr

    def run(prod, cons):
        c = {"id": "c", "type": "http_api", "status": "locked", "grounding": "registry",
             "endpoint": {"method": "DELETE", "path": "/api/items/{id}"},
             "producer": {"todo_idx": 0, "project_id": "p_prod"},
             "consumers": [{"todo_idx": 1, "project_id": "p_cons"}]}
        r = cr.verify_endpoints_against_treaty(
            contracts=[c], todo_diffs={0: prod, 1: cons},
            todo_projects={0: {"id": "p_prod", "settings": {"languages": ["python"]}},
                           1: {"id": "p_cons", "settings": {"languages": ["typescript"]}}},
            tenant_id="t")
        return [(d["side"], d["treaty_endpoint"]) for d in r["drift"]]
    wrong_prod = {"app/urls.py": "@@ -1,3 +1,5 @@\n+router = DefaultRouter()\n"
                                 "+router.register(r'items', ItemViewSet)\n"
                                 "+    path('api/', include(router.urls)),\n",
                  "app/views.py": "@@ -1,2 +1,4 @@\n+class ItemViewSet(viewsets.ModelViewSet):\n"
                                  "+    http_method_names = ['get', 'head', 'options']\n"}
    right_prod = {"app/urls.py": "@@ -1,3 +1,4 @@\n+    path('api/items/<int:id>/', views.item_detail),\n",
                  "app/views.py": "@@ -1,2 +1,6 @@\n+@require_http_methods(['DELETE'])\n"
                                  "+def item_detail(request, id):\n+    return HttpResponse(status=204)\n"}
    right_cons = {"src/app/o.service.ts": "+  d(id) { return this.http.delete(`/api/items/${id}`); }\n"}
    wrong_cons = {"src/app/o.service.ts": "+  d(id) { return this.http.delete(`/api/thing/${id}`); }\n"}
    # the producer diverged → only IT is told to conform
    assert run(wrong_prod, right_cons) == [("producer", ("DELETE", "/api/items/{id}"))]
    assert run(right_prod, right_cons) == []
    # a genuinely drifted consumer is still caught, against the CONTRACT
    assert run(right_prod, wrong_cons) == [("consumer", ("DELETE", "/api/items/{id}"))]


def test_a_numeric_string_todo_idx_still_binds_its_party():
    """The model may emit `"todo_idx": "0"`, and a JSON round-trip keeps it a
    string, so the raw-dict comparison was False for every todo: the party bound
    NOBODY and every todo-scoped layer silently no-opped on a spec that looked
    enforced."""
    from v2.contracts import feedforward as ff
    from v2.contracts.scopes import role_in_scope
    for raw in (0, "0", " 0 "):
        assert ff.party_todo_idx({"todo_idx": raw}) == 0, raw
        assert ff._party_matches({"todo_idx": raw, "project_id": "p"}, "p", 0, "") is True, raw
    for raw in ("abc", None, True, [], {}):
        assert ff.party_todo_idx({"todo_idx": raw}) is None, raw
        assert ff._party_matches({"todo_idx": raw, "project_id": "p"}, "p", 0, "") is False, raw
    assert role_in_scope({"producer": {"todo_idx": "0", "project_id": "p"}, "consumers": []},
                         "p", 0, "", False) == "producer"


def test_stripping_a_test_todo_rebinds_the_contracts_and_the_dag():
    """The unsolicited-test strip re-indexes the todo list AFTER validation.
    Without the remap every contract party, dag edge and coverage addressee kept
    its OLD position and bound the WRONG todo."""
    from v2.agents.spec_generator import _strip_unsolicited_test_todos
    parsed = {
        "todos": [{"description": "backend", "todo_type": "code_change"},
                  {"description": "tests", "todo_type": "verification"},
                  {"description": "frontend", "todo_type": "code_change"}],
        "contracts": [{"id": "c", "type": "http_api",
                       "endpoint": {"method": "GET", "path": "/x"},
                       "producer": {"todo_idx": 0, "project_id": "p_api"},
                       "consumers": [{"todo_idx": 2, "project_id": "p_web"}]}],
        "dag": [{"prerequisite": 0, "dependent": 2}]}
    assert _strip_unsolicited_test_todos(parsed, "add an offers endpoint") == 1
    assert [t["description"] for t in parsed["todos"]] == ["backend", "frontend"]
    assert parsed["contracts"][0]["producer"]["todo_idx"] == 0
    assert parsed["contracts"][0]["consumers"][0]["todo_idx"] == 1
    assert parsed["dag"] == [{"prerequisite": 0, "dependent": 1}]
    # nothing stripped → nothing moves
    same = {"todos": [{"description": "a", "todo_type": "code_change"}],
            "contracts": [{"id": "c", "type": "http_api",
                           "endpoint": {"method": "GET", "path": "/x"},
                           "producer": {"todo_idx": 0, "project_id": "p"}, "consumers": []}],
            "dag": []}
    assert _strip_unsolicited_test_todos(same, "add an endpoint") == 0
    assert same["contracts"][0]["producer"]["todo_idx"] == 0


def test_invented_repair_picks_the_same_variant_every_run():
    """The method variants came out of the DB in row order and `variants[0]`
    took whichever landed first, so the SAME spec could ground to a different
    verb run to run (2026-09-07 hunt). Sorted → deterministic.

    The two neighbouring claims from the same hunt are REFUTED and pinned here
    so they are not "fixed" later by mistake: the shared last segment IS the
    intended resource evidence (prod spec_3eb1b632, `/api/auth/register` →
    `account/register`), and a method correction on a path-EQUIVALENT match is
    deliberate — both are covered by tests/test_contract_audit_specgen_grounding.py.
    """
    from v2.contracts.resolve import repair_invented_endpoint as rep

    def ground(order):
        r = rep({"method": "", "path": "/api/items/{id}"},
                producer_routes=[{"method": m, "path": "/api/items/{id}", "fresh": True}
                                 for m in order])
        return (r.method, r.path) if r else None
    assert ground(["PUT", "GET"]) == ground(["GET", "PUT"])
    # the deliberate behaviours stay
    assert rep({"method": "POST", "path": "/api/auth/register"},
               producer_routes=[{"method": "POST", "path": "account/register", "fresh": True}]) is not None
    assert rep({"method": "GET", "path": "/billing/v1"},
               producer_routes=[{"method": "GET", "path": "/scorm/v1", "fresh": True}]) is None


def test_a_repin_never_lands_on_another_contracts_endpoint():
    """Re-pinning contract A onto the route contract B already declares makes
    two contracts share an endpoint — a shape `schema.validate_contracts`
    rejects outright — and the pair then fight over the same route forever."""
    from v2.contracts import feedforward as ff
    a = {"id": "A", "endpoint": {"method": "GET", "path": "/api/offers/current"}}
    b = {"id": "B", "endpoint": {"method": "GET", "path": "/api/offers/live"}}
    routes = {("GET", "/api/offers/live")}
    taken = ff._taken_endpoints([a, b], [a])
    assert taken == {("GET", "/api/offers/live")}
    assert ff._repin_one(a, routes, "t", taken) is None
    assert a["endpoint"] == {"method": "GET", "path": "/api/offers/current"}, "untouched"
    # with no sibling holding that route the re-pin still happens
    assert ff._repin_one(dict(a), routes, "t", set())["to"]["path"] == "/api/offers/live"


def test_the_contract_invalid_escape_hatch_is_bounded():
    """It relocks a contract and re-plans everyone who already committed against
    it. That is expensive and destructive, and it was the ONE enforcement path
    with no attempt budget at all."""
    from v2.contracts import contract_invalid as ci
    assert ci._MAX_REDOS == 2
    past = ci.handle(session={}, spec=None, invalids=[{"contract_id": "c"}], attempt_no=3)
    assert past == {"relocked": [], "affected": [], "skipped": "budget"}
    within = ci.handle(session={}, spec=None, invalids=[{"contract_id": "c"}], attempt_no=1)
    assert "skipped" not in within
    import inspect

    from v2.orchestration import spec_pipeline_v2 as sp
    assert "attempt_no=_att" in inspect.getsource(sp._enforce_contracts_after_todo)


def test_an_unserved_route_downgrades_the_spec_it_tells_the_customer_about():
    """The zero-contract route pass already TELLS the customer "Marked partial",
    but three things stopped the state from moving: the catches never reached
    the honest-state gate, `route_not_served` was not an unbuilt reason, and a
    catch with no contract id (there are no contracts) was dropped."""
    import inspect

    from v2.contracts.finalize_gate import (
        contract_downgrade_verdict,
        unbuilt_items,
    )
    from v2.orchestration import spec_pipeline_v2 as sp
    catches = [{"reason": "route_not_served", "endpoint": "GET /api/x"}]
    assert unbuilt_items(catches, None) == [{"contract_id": "", "endpoint": "GET /api/x"}]
    v = contract_downgrade_verdict(enforce_result=None, audit_catches=catches,
                                   current_spec_state="completed", tenant_id="t")
    assert v["downgrade"] is True and v["new_state"] == "partial_success"
    # a drift/unverifiable row is still NOT "not built"
    assert contract_downgrade_verdict(
        enforce_result=None, audit_catches=[{"reason": "producer_unverifiable", "endpoint": "GET /y"}],
        current_spec_state="completed", tenant_id="t")["downgrade"] is False
    # junk never becomes an endpoint
    assert unbuilt_items([{"reason": "route_not_served", "endpoint": "nonsense"}], None) == []
    # …and the pipeline hands those catches to the gate
    assert '_xspec_catches = list((_zc or {}).get("catches") or [])' in inspect.getsource(
        sp._finalize_per_todo_pipeline_v2_body)


def test_the_atlas_routing_coercion_works_on_a_hardened_todo():
    """After validation a todo carries `project_ids` + `data.edit_project_ids`,
    not the raw key, so this gate read None and coerced NOTHING — the
    atlas-grounded project correction was dead at both post-validation call
    sites."""
    from v2.contracts.rebind import set_todo_edit_ids, todo_edit_ids
    from v2.orchestration.spec_orchestrator import _coerce_todos_to_discovery_projects as coerce
    projects = {"right": {"name": "Right"}, "wrong": {"name": "Wrong"}}
    raw = {"description": "d", "edit_project_ids": ["wrong"]}
    assert coerce({"todos": [raw]}, ["right"], sid="s", projects=projects) == 1
    assert todo_edit_ids(raw) == ["right"]
    hardened = {"description": "d", "project_ids": ["wrong"],
                "data": {"edit_project_ids": ["wrong"]}}
    assert coerce({"todos": [hardened]}, ["right"], sid="s", projects=projects) == 1
    assert todo_edit_ids(hardened) == ["right"]
    assert hardened["project_ids"] == ["right"], "both halves of the hardened shape move"
    assert hardened["data"]["edit_project_ids"] == ["right"]
    # a todo already in the affected set is untouched
    ok = {"description": "d", "project_ids": ["right"], "data": {"edit_project_ids": ["right"]}}
    assert coerce({"todos": [ok]}, ["right"], sid="s", projects=projects) == 0
    # the writer keeps whichever shape it was given
    plain = {"edit_project_ids": ["a"]}
    set_todo_edit_ids(plain, ["b"])
    assert plain == {"edit_project_ids": ["b"]}


def test_route_lock_tells_a_producer_to_ADD_not_to_rename_a_sibling_route():
    """A producer todo legitimately registers several routes. When what it wrote
    is not a RENAME of the contract's route but a different endpoint, "change
    the route string to the required value verbatim" deletes a route the
    customer asked for. A typo still gets the rename directive."""
    from v2.contracts import csharp as cs
    from v2.contracts import route_lock as rl

    def facts(body):
        return cs.extract_producer_facts({"C.cs": '@@ -1,3 +1,8 @@\n+[Route("api/offers")]\n'
                                                  '+public class C : ControllerBase\n+{\n' + body + '+}\n'})
    canonical = ("GET", "/api/offers/current")
    sibling = rl.check_party("producer", canonical,
                             facts('+    [HttpGet("list")]\n+    public IActionResult L() => Ok();\n'))
    assert sibling and sibling["unrelated"] is True
    text = rl.corrective_directive([sibling])
    assert "ADD the missing route" in text and "change the route string" not in text
    assert "Do NOT rename or remove any route you already registered" in text
    typo = rl.check_party("producer", canonical,
                          facts('+    [HttpGet("currnt")]\n+    public IActionResult C() => Ok();\n'))
    assert typo and typo["unrelated"] is False
    assert "change the route string to the required value verbatim" in rl.corrective_directive([typo])


def test_a_fresh_sibling_route_never_hides_stale_presence_evidence():
    """`fresh or rows` looked equivalent to `rows` but was not: as soon as ONE
    sibling route happened to be re-indexed, every 72h-old row was dropped —
    including the row proving THIS contract's route is served — and a correct
    no-diff producer flipped to "promised but never built". Partial staleness is
    the normal state of an atlas."""
    import time

    import atlas.db as adb
    from v2.orchestration import finalize_contracts as fc
    now = time.time()
    rows = [{"method": "GET", "path": "/api/offers/current", "indexed_at": now - 80 * 3600},
            {"method": "GET", "path": "/api/offers/list", "indexed_at": now}]
    orig = adb.producer_routes_for
    try:
        adb.producer_routes_for = lambda t, workspace_id="", project_id="": rows
        out = fc.atlas_producer_routes_lookup("t")({"id": "p", "workspace_id": "w"})
        assert {r["path"] for r in out} == {"/api/offers/current", "/api/offers/list"}
        assert [r["stale"] for r in out] == [True, False]
        # an EMPTY atlas is still evidence of absence
        adb.producer_routes_for = lambda t, workspace_id="", project_id="": []
        assert fc.atlas_producer_routes_lookup("t")({"id": "p"}) == []
        # …and a FAILED read is still distinct from "nothing served"

        def _boom(*_a, **_k):
            raise RuntimeError("atlas down")
        adb.producer_routes_for = _boom
        assert fc.atlas_producer_routes_lookup("t")({"id": "p"}) is None
    finally:
        adb.producer_routes_for = orig


def test_a_grounding_rewrite_is_reported_at_finalize():
    """Spec-gen stamps `declared_endpoint` + `grounding: repaired` when it moves
    a contract onto a real route, and NOTHING read either field — the promised
    audit of every rewrite did not exist."""
    from v2.contracts.verifier import verify_spec_finalize
    c = {"id": "reg", "type": "http_api", "status": "locked", "grounding": "repaired",
         "declared_endpoint": {"method": "POST", "path": "/api/auth/register"},
         "endpoint": {"method": "POST", "path": "/account/register"},
         "producer": {"todo_idx": 0, "project_id": "p_api"},
         "consumers": [{"todo_idx": 1, "project_id": "p_web"}]}
    prod = {"Api/A.cs": '@@ -1,3 +1,7 @@\n+[Route("account")]\n+public class A : ControllerBase\n'
                        '+{\n+    [HttpPost("register")]\n+    public IActionResult R() => Ok();\n+}\n'}
    cons = {"src/a.service.ts": "+  reg(x) { return this.http.post('/account/register', x); }\n"}
    r = verify_spec_finalize(
        contracts=[c], todo_diffs={0: prod, 1: cons},
        todo_projects={0: {"id": "p_api", "settings": {"languages": ["csharp"]}},
                       1: {"id": "p_web", "settings": {"languages": ["typescript"]}}}, tenant_id="t")
    assert r.ok is True, "reporting a rewrite is advisory, never a verdict"
    rewrites = [x for x in r.reconciled if x.get("source", "").startswith("spec_gen_")]
    assert len(rewrites) == 1
    assert rewrites[0]["from"] == {"method": "POST", "path": "/api/auth/register"}
    assert rewrites[0]["to"] == {"method": "POST", "path": "/account/register"}
    # an unrewritten contract reports nothing
    plain = {**c, "grounding": "registry"}
    plain.pop("declared_endpoint")
    r2 = verify_spec_finalize(
        contracts=[plain], todo_diffs={0: prod, 1: cons},
        todo_projects={0: {"id": "p_api", "settings": {"languages": ["csharp"]}},
                       1: {"id": "p_web", "settings": {"languages": ["typescript"]}}}, tenant_id="t")
    assert [x for x in r2.reconciled if x.get("source", "").startswith("spec_gen_")] == []
