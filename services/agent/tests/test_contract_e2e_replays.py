"""End-to-end replays of REAL production spec shapes through the whole
contract verdict chain (pure functions only, no DB): extractor facts →
per-todo gates → finalize verifier → status verdict → honest state.

Each replay is a spec that produced a WRONG verdict in production before
2026-09-06; the assertions are the verdict the chain must give now.

  R1  spec_274c27704 (2026-09-06): contracts tagged `invented`, backend built
      the route under the controller prefix with `{id:int}`, frontend called
      the full `/v1/...` path → must be GREEN, the producer never redone.
  R2  spec_274c27704 as it actually ended: the backend todo exhausted with no
      diff while the frontend shipped → must be RED + partial_success.
  R3  spec_4b05946d (TICKET-404, 2026-08-04): frontend called /v1/tickets,
      backend NO_CHANGES, v1API serves api/settings/tickets → RED both with a
      contract and with none (zero-contract pass).
  R4  spec_66215abea (2026-09-05): consumer judged on garbage `GET /id` and a
      sibling action → no consumer violation; the real call decides.
  R5  spec_43d3d7d6 / spec_89fc59 (OTP class): backend emitted
      /authenticate-otp (class prefix outside the hunk), consumer called
      /account/authenticatea-otp (typo) → RED divergence, not a false pass.
  R6  hallucinated contract nobody calls → binds nowhere: no LAW, no DAG edge,
      no registry row, no finalize verdict.
  R7  double base prefix (2026-09-06 audit S-1): the Angular consumer glues
      `/api/offers` onto an `apiUrl` that already ends in `/api` → the browser
      requests `/api/api/offers`. Every suffix-tolerant gate called it a match;
      with the base resolved it must be a consumer RE-DO, not a GREEN 404.
"""
from __future__ import annotations

import pytest

from v2 import dag_builder
from v2.contracts import (
    compiler,
    contract_registry,
    contract_status,
    csharp,
    feedforward,
    finalize_gate,
    producer_completeness,
    route_lock,
    schema,
    typescript,
    verifier,
)
from v2.orchestration import finalize_contracts

BE = {"id": "proj_be", "settings": {}}
FE = {"id": "proj_fe", "settings": {}}


def _contract(cid, method, path, grounding=None):
    c = {"id": cid, "type": "http_api", "status": "locked",
         "endpoint": {"method": method, "path": path},
         "producer": {"project_id": "proj_be", "todo_idx": 0, "todo_id": "todo_be"},
         "consumers": [{"project_id": "proj_fe", "todo_idx": 1, "todo_id": "todo_fe"}]}
    if grounding:
        c["grounding"] = grounding
    return c


def _canon(c):
    return (c["endpoint"]["method"], c["endpoint"]["path"])


def _diffs(prod, cons):
    return {"todo_be": prod, 0: prod, "todo_fe": cons, 1: cons}


_PROJS = {"todo_be": BE, 0: BE, "todo_fe": FE, 1: FE}


@pytest.fixture(autouse=True)
def _strict(monkeypatch):
    pass


# ── R1: spec_274c27704, the correct build ─────────────────────────────────
_R1_BACKEND = {"MAS.APII/Controllers/NationalDayOffersAdminController.cs":
               "+++ b/MAS.APII/Controllers/NationalDayOffersAdminController.cs\n@@ -0,0 +1,12 @@\n"
               "+[ApiController]\n+[Route(\"admin/national-day-offers\")]\n"
               "+public class NationalDayOffersAdminController : ControllerBase\n+{\n"
               "+    [HttpGet(\"{id:int}\")]\n+    public async Task<IActionResult> GetById(int id) => Ok();\n"
               "+    [HttpPut(\"{id:int}\")]\n+    public async Task<IActionResult> Update(int id, [FromBody] Dto dto) => Ok();\n+}\n"}
_R1_FRONTEND = {"src/app/views/offers/national-day-offer.endpoints.ts":
                "+++ b/src/app/views/offers/national-day-offer.endpoints.ts\n@@ -0,0 +1,3 @@\n"
                "+export const NDO_GET_BY_ID = (id: number) => `/v1/admin/national-day-offers/${id}`;\n"
                "+export const NDO_UPDATE = (id: number) => `/v1/admin/national-day-offers/${id}`;\n",
                "src/app/views/offers/national-day-offer.service.ts":
                "+++ b/src/app/views/offers/national-day-offer.service.ts\n@@ -0,0 +1,8 @@\n"
                "+  getById(id: number) {\n"
                "+    return this.http.get<NationalDayOffer>(`${this.base}/v1/admin/national-day-offers/${id}`);\n+  }\n"
                "+  update(id: number, body: NationalDayOfferFormValue) {\n"
                "+    return this.http.put<NationalDayOffer>(\n"
                "+      `${this.base}/v1/admin/national-day-offers/${id}`,\n+      body,\n+    );\n+  }\n"}


def test_r1_correct_build_is_green_and_never_redone():
    get_c = _contract("national_day_offer_get_by_id", "GET", "/v1/admin/national-day-offers/{id}", "invented")
    put_c = _contract("national_day_offer_update", "PUT", "/v1/admin/national-day-offers/{id}", "invented")
    # extractor facts are what prod had, minus the {id{int}} mangling
    prod = csharp.extract_producer_facts(_R1_BACKEND)
    assert {(f.method, f.url) for f in prod} == {("GET", "/admin/national-day-offers/{id}"),
                                                ("PUT", "/admin/national-day-offers/{id}")}
    cons = typescript.extract_consumer_facts(_R1_FRONTEND)
    assert {(f.method, f.url) for f in cons} == {("GET", "/v1/admin/national-day-offers/{p}"),
                                                ("PUT", "/v1/admin/national-day-offers/{p}")}
    # per-todo gates: the invented tag means no binding force per-todo …
    assert schema.binding_contracts([get_c, put_c]) == []
    # … and even if they DID bind (a grounded contract), the producer agrees
    for c in (get_c, put_c):
        assert route_lock.check_party("producer", _canon(c), prod) is None
        assert route_lock.check_party("consumer", _canon(c), cons) is None
        assert producer_completeness._built(_canon(c), prod) is True
        assert feedforward.reconcile_endpoint(_canon(c), {(f.method, f.url) for f in prod}) is None
    # finalize: the frontend DEMANDS the invented routes → verified → GREEN
    r = verifier.verify_spec_finalize(contracts=[get_c, put_c], todo_diffs=_diffs(_R1_BACKEND, _R1_FRONTEND),
                                      todo_projects=_PROJS)
    assert r.ok is True and sorted(r.contract_ids_checked) == ["national_day_offer_get_by_id", "national_day_offer_update"]
    assert not r.reconciled   # never re-pinned onto the prefix-lost fact
    catches = finalize_contracts.verifier_failures_as_catches(r, [get_c, put_c])
    assert catches == []
    assert contract_status.contracts_ok({"attempted": 0, "residual": []}, catches, finalize_diverged=not r.ok) is True
    # only VERIFIED contracts reach the registry — and these were verified
    assert {c["id"] for c in finalize_contracts.registerable_contracts(r, [get_c, put_c])} == set(r.contract_ids_checked)


# ── R2: spec_274c27704 as it ended — backend exhausted, no diff ───────────
def test_r2_exhausted_producer_is_red_and_partial():
    get_c = _contract("national_day_offer_get_by_id", "GET", "/v1/admin/national-day-offers/{id}", "invented")
    r = verifier.verify_spec_finalize(contracts=[get_c], todo_diffs=_diffs({}, _R1_FRONTEND), todo_projects=_PROJS,
                                      producer_routes_lookup=lambda p: [{"method": "GET", "path": "/v1/national-day-offer/current"}])
    assert r.ok is False and r.unresolved_producers == ["national_day_offer_get_by_id"]
    assert r.contract_ids_checked == []    # never a phantom "checked"
    catches = finalize_contracts.verifier_failures_as_catches(r, [get_c])
    assert catches and catches[0]["reason"] == "no_producer_impl"
    assert contract_status.contracts_ok({"attempted": 1, "residual": []}, catches, finalize_diverged=True) is False
    assert "no_producer_impl" in contract_status._describe(False, None, catches)
    v = finalize_gate.contract_downgrade_verdict(enforce_result=None, audit_catches=catches,
                                                 current_spec_state="completed", tenant_id="")
    assert v["downgrade"] is True and v["new_state"] == "partial_success"
    assert "national_day_offer_get_by_id" in finalize_gate.honest_customer_message(v["unbuilt"], items=v["items"])


# ── R3: TICKET-404 ────────────────────────────────────────────────────────
_R3_FRONTEND = {"src/app/tickets/tickets.service.ts":
                "+++ b/src/app/tickets/tickets.service.ts\n@@ -0,0 +1,4 @@\n"
                "+  list() { return this.http.get<Ticket[]>(`${environment.apiUrl}/v1/tickets`); }\n"
                "+  message(id: string, body: NewMessage) {\n"
                "+    return this.http.post(`${environment.apiUrl}/v1/tickets/${id}/messages`, body);\n+  }\n"}
_V1API_SERVES = [{"method": "GET", "path": "api/settings/tickets"}, {"method": "POST", "path": "api/settings/updateticket"},
                 {"method": "POST", "path": "api/settings/addticket"}, {"method": "GET", "path": "api/users"}]


def test_r3_ticket_404_is_red_with_and_without_a_contract():
    c = _contract("tickets_list", "GET", "/v1/tickets")
    # with a contract: backend NO_CHANGES (empty diff) → judged against what v1API serves → not served → RED
    r = verifier.verify_spec_finalize(contracts=[c], todo_diffs=_diffs({}, _R3_FRONTEND), todo_projects=_PROJS,
                                      producer_routes_lookup=lambda p: _V1API_SERVES)
    assert r.ok is False and "tickets_list" in r.unresolved_producers
    # without any contract (single-project frontend spec): the zero-contract pass fires route_not_served
    res = contract_registry.route_existence_check(tenant_id="t", todo_diffs={"todo_fe": _R3_FRONTEND},
                                                  todo_projects={"todo_fe": FE}, producer_pool=_V1API_SERVES)
    assert {x["endpoint"] for x in res["catches"]} == {"GET /v1/tickets", "POST /v1/tickets/{p}/messages"}
    assert contract_status.contracts_ok(None, res["catches"]) is False
    assert "route_not_served" in contract_status._describe(False, None, res["catches"])


# ── R4: spec_66215abea — garbage + sibling-action consumer facts ──────────
def test_r4_consumer_judged_on_the_real_call_not_garbage():
    c = _contract("create_national_day_offer", "POST", "/v1/national-day-offer")
    cons_diff = {"src/app/views/offers/offer-form.component.ts":
                 "+++ b/src/app/views/offers/offer-form.component.ts\n@@ -0,0 +1,5 @@\n"
                 "+    const id = this.route.snapshot.paramMap.get('id');\n"
                 "+    const title = this.form.get('title');\n"
                 "+    this.cache.delete('offers');\n"
                 "+    return this.http.get<Offer[]>(`${this.base}/v1/national-day-offer/list`);\n"
                 "+    return this.http.post<Offer>(`${this.base}/v1/national-day-offer`, payload);\n"}
    cons = typescript.extract_consumer_facts(cons_diff)
    urls = {(f.method, f.url) for f in cons}
    assert ("GET", "/id") not in urls and ("DELETE", "/offers") not in urls and ("GET", "/title") not in urls
    assert ("POST", "/v1/national-day-offer") in urls
    assert route_lock.check_party("consumer", _canon(c), cons) is None
    # the finalize audit judges the agreeing call, not facts[0]
    seen = []
    contract_registry.audit_consumer_endpoints(
        tenant_id="t", contracts=[c], todo_diffs={"todo_fe": cons_diff, 1: cons_diff}, todo_projects={"todo_fe": FE, 1: FE},
        producer_lookup=lambda t, m, p: seen.append((m, p)) or [{"contract_id": "create_national_day_offer",
                                                                "producer_project_id": "proj_be"}])
    assert seen and seen[0] == ("POST", "/v1/national-day-offer")


# ── R5: the OTP class — real divergence must stay RED ─────────────────────
def test_r5_real_typo_divergence_is_red():
    c = _contract("authenticate_otp", "POST", "/account/authenticate-otp")
    prod_diff = {"Controllers/AccountController.cs":
                 "+++ b/Controllers/AccountController.cs\n@@ -40,2 +40,4 @@\n"
                 "+    [HttpPost(\"authenticate-otp\")]\n+    public async Task<IActionResult> AuthenticateOtp([FromBody] OtpDto d) => Ok();\n"}
    cons_diff = {"src/app/auth/auth.service.ts":
                 "+++ b/src/app/auth/auth.service.ts\n@@ -0,0 +1,1 @@\n"
                 "+  verify(d: OtpDto) { return this.http.post(`${this.base}/account/authenticatea-otp`, d); }\n"}
    prod = csharp.extract_producer_facts(prod_diff)        # prefix-lost: /authenticate-otp
    cons = typescript.extract_consumer_facts(cons_diff)    # typo: /account/authenticatea-otp
    assert route_lock.check_party("producer", _canon(c), prod) is None          # prefix-lost fact agrees
    v = route_lock.check_party("consumer", _canon(c), cons)
    assert v and v["emitted"] == ["POST /account/authenticatea-otp"]             # near-miss = real drift
    r = verifier.verify_spec_finalize(contracts=[c], todo_diffs=_diffs(prod_diff, cons_diff), todo_projects=_PROJS)
    assert r.ok is False and any(x["check"] == "endpoint_url_consistent" for x in r.verdicts if not x["passed"])
    catches = finalize_contracts.verifier_failures_as_catches(r, [c])
    assert contract_status.contracts_ok({"attempted": 1, "residual": []}, catches, finalize_diverged=True) is False


# ── R6: a hallucinated contract nobody calls binds nowhere ────────────────
def test_r6_undemanded_invented_contract_binds_nowhere():
    ghost = _contract("ghost", "POST", "/api/ghost", "invented")
    assert compiler.law_role_for_todo(ghost, "proj_be", "todo_be", 0) == "producer"   # role resolves …
    assert schema.binding_contracts([ghost]) == []                                     # … but it never binds
    todos = [{"description": "b", "project_ids": ["proj_be"], "data": {"title": "be", "edit_project_ids": ["proj_be"]}},
             {"description": "f", "project_ids": ["proj_fe"], "data": {"title": "fe", "edit_project_ids": ["proj_fe"]}}]
    res = dag_builder.compute_layers(todos, contracts=[ghost], parallelize_locked=False, use_file_overlap=False)
    assert len(res.layers) == 1
    assert contract_registry._build_registry_rows(spec_id="s", tenant_id="t", workspace_id="w", contracts=[ghost]) == []
    r = verifier.verify_spec_finalize(contracts=[ghost], todo_diffs=_diffs({}, {"src/x.ts": "+this.http.get('/v1/other');"}),
                                      todo_projects=_PROJS, producer_routes_lookup=lambda p: [])
    assert r.contract_ids_checked == [] and r.ok is True and r.unresolved_producers == []


# ── R8: the merge critic's S-2 — a Django producer's VERB ─────────────────
# Contract `DELETE /v1/items/{id}`. The producer commits a urlconf row, which
# names no HTTP method, so the extracted fact carried `ANY` — a wildcard on the
# extracted side of `routes_agree`. Every per-todo gate (route_lock,
# verify_producer, producer_completeness) passed it WHATEVER the view served,
# and the view file was never read. Now the view is resolved from the SAME diff
# and the verb narrowed; a view that serves the wrong verb is drift.
_R8_URLS = ("+++ b/api/urls.py\n@@ -1,3 +1,6 @@\n"
            " from django.urls import path\n"
            " from . import views\n"
            " urlpatterns = [\n"
            "+    path('v1/items/<int:id>/', views.item_detail, name='item-detail'),\n"
            " ]\n")
_R8_VIEW_DELETE = ("+++ b/api/views.py\n@@ -10,2 +10,8 @@\n"
                   " @login_required\n"
                   "+@require_http_methods([\"DELETE\"])\n"
                   "+def item_detail(request, id):\n"
                   "+    Item.objects.filter(pk=id).delete()\n"
                   "+    return HttpResponse(status=204)\n")
_R8_VIEW_GET = ("+++ b/api/views.py\n@@ -10,2 +10,8 @@\n"
                " @login_required\n"
                "+def item_detail(request, id):\n"
                "+    if request.method == 'GET':\n"
                "+        return JsonResponse(serialize(id))\n"
                "+    return HttpResponseNotAllowed(['GET'])\n")
_R8_FRONTEND = {"src/app/items/items.service.ts":
                "+++ b/src/app/items/items.service.ts\n@@ -0,0 +1,3 @@\n"
                "+  remove(id: number) {\n"
                "+    return this.http.delete<void>(`${this.base}/v1/items/${id}`);\n+  }\n"}


def test_r8_django_producer_verb_is_narrowed_from_the_view_in_the_same_diff():
    from v2.contracts import python as py_adapter
    c = _contract("items_delete", "DELETE", "/v1/items/{id}")
    prod_diff = {"api/urls.py": _R8_URLS, "api/views.py": _R8_VIEW_DELETE}
    prod = py_adapter.extract_producer_facts(prod_diff)
    # the urlconf's ANY is replaced by the verb the view actually serves
    assert {(f.method, f.url) for f in prod} == {("DELETE", "/v1/items/{id}/")}
    assert [f.verb_unverified for f in prod] == [False]
    cons = typescript.extract_consumer_facts(_R8_FRONTEND)
    assert {(f.method, f.url) for f in cons} == {("DELETE", "/v1/items/{p}")}
    # per-todo gates: the trailing-slash urlconf path IS the contract path
    assert route_lock.check_party("producer", _canon(c), prod) is None
    assert route_lock.check_party("consumer", _canon(c), cons) is None
    assert producer_completeness._built(_canon(c), prod) is True
    assert producer_completeness.verb_unverified_matches(_canon(c), prod) == []
    assert feedforward.reconcile_endpoint(_canon(c), {(f.method, f.url) for f in prod}) is None
    # finalize: producer and consumer agree → GREEN, never re-pinned
    r = verifier.verify_spec_finalize(contracts=[c], todo_diffs=_diffs(prod_diff, _R8_FRONTEND),
                                      todo_projects=_PROJS)
    assert r.ok is True and r.contract_ids_checked == ["items_delete"] and not r.reconciled
    catches = finalize_contracts.verifier_failures_as_catches(r, [c])
    assert catches == []
    assert contract_status.contracts_ok({"attempted": 0, "residual": []}, catches,
                                        finalize_diverged=not r.ok) is True


def test_r8_negative_django_producer_serving_the_wrong_verb_is_a_violation():
    from v2.contracts import python as py_adapter
    c = _contract("items_delete", "DELETE", "/v1/items/{id}")
    prod_diff = {"api/urls.py": _R8_URLS, "api/views.py": _R8_VIEW_GET}
    prod = py_adapter.extract_producer_facts(prod_diff)
    assert {(f.method, f.url) for f in prod} == {("GET", "/v1/items/{id}/")}
    v = route_lock.check_party("producer", _canon(c), prod)
    assert v and v["emitted"] == ["GET /v1/items/{id}/"]
    assert "DELETE /v1/items/{id}" in route_lock.corrective_directive(
        [dict(v, contract_id="items_delete")])
    assert producer_completeness._built(_canon(c), prod) is False
    assert py_adapter.verify_producer(schema.Contract.from_dict(c), prod_diff)[0].passed is False


def test_r8_view_outside_the_diff_still_passes_but_says_the_verb_was_not_checked():
    """No workspace ⇒ the view cannot be read, so this must NOT become a new
    RED class — it becomes a visible, advisory blind spot instead."""
    from v2.contracts import python as py_adapter
    c = _contract("items_delete", "DELETE", "/v1/items/{id}")
    prod_diff = {"api/urls.py": _R8_URLS}
    prod = py_adapter.extract_producer_facts(prod_diff)
    assert {(f.method, f.url, f.verb_unverified) for f in prod} == {
        ("ANY", "/v1/items/{id}/", True)}
    assert route_lock.check_party("producer", _canon(c), prod) is None
    assert producer_completeness._built(_canon(c), prod) is True
    verdict = py_adapter.verify_producer(schema.Contract.from_dict(c), prod_diff)[0]
    assert verdict.passed is True and "VERB NOT CHECKED" in verdict.detail
    assert producer_completeness.verb_unverified_matches(_canon(c), prod) == [
        "ANY /v1/items/{id}/"]
    r = verifier.verify_spec_finalize(contracts=[c], todo_diffs=_diffs(prod_diff, _R8_FRONTEND),
                                      todo_projects=_PROJS)
    assert r.ok is True and r.contract_ids_checked == ["items_delete"]
# ── R7: the double-prefix consumer — a GREEN 404 (2026-09-06 audit S-1) ───
_R7_ENV = {"src/environments/environment.ts":
           "+++ b/src/environments/environment.ts\n@@ -0,0 +1,4 @@\n"
           "+export const environment = {\n+  production: false,\n"
           "+  apiUrl: 'https://api.example.com/api',\n+};\n"}
_R7_SERVICE = {"src/app/offers/offers.service.ts":
               "+++ b/src/app/offers/offers.service.ts\n@@ -0,0 +1,3 @@\n"
               "+  getOffers(): Observable<Offer[]> {\n"
               "+    return this.http.get<Offer[]>(`${environment.apiUrl}/api/offers`);\n+  }\n"}


def test_r7_double_base_prefix_is_a_consumer_redo_not_a_green_404():
    c = _contract("offers_list", "GET", "/api/offers")
    cons_diff = {**_R7_ENV, **_R7_SERVICE}
    cons = typescript.extract_consumer_facts(cons_diff)
    # The fact is now the URL the BROWSER sends, not the sanitized one.
    assert [(f.method, f.url) for f in cons] == [("GET", "/api/api/offers")]
    assert cons[0].base_url == "/api" and cons[0].double_prefix_suspect is False
    # The generic agreement rule still says "match" — that is exactly the trap
    # (a doubled base is a trailing-segment suffix, like a dropped controller
    # prefix), so the double-prefix verdict is what catches it.
    assert route_lock.check_party("consumer", _canon(c), cons) is None
    v = route_lock.double_prefix_violation(_canon(c), cons)
    assert v and v["double_prefix"] == "/api" and v["emitted"] == ["GET /api/api/offers"]
    d = route_lock.corrective_directive([dict(v, contract_id="offers_list")])
    assert "DOUBLE BASE PREFIX" in d and "/api/api/offers" in d
    # the per-todo consumer verdict fails and says why
    verdict = [x for x in typescript.verify_consumer(schema.Contract.from_dict(c), cons_diff)
               if x.check == "endpoint_called"][0]
    assert verdict.passed is False and "base URL is ALREADY /api" in verdict.detail
    # and the SAME consumer without the repeated prefix is clean
    fixed = {**_R7_ENV, "src/app/offers/offers.service.ts":
             _R7_SERVICE["src/app/offers/offers.service.ts"].replace("/api/offers`", "/offers`")}
    ok = typescript.extract_consumer_facts(fixed)
    assert [(f.method, f.url) for f in ok] == [("GET", "/api/offers")]
    assert route_lock.double_prefix_violation(_canon(c), ok) is None
    assert [x for x in typescript.verify_consumer(schema.Contract.from_dict(c), fixed)
            if x.check == "endpoint_called"][0].passed is True


# ── R9: the round-2 critic's E-shapes, judged through the whole per-todo +
# finalize chain in ONE test, so a regression in any layer shows up here ─────

def _r9_chain(contract, prod_diff, cons_diff, prod_proj, cons_proj):
    from v2.contracts import producer_completeness as pc
    from v2.contracts import registry, route_lock
    from v2.contracts.verifier import verify_spec_finalize
    c = {"id": "c", "type": "http_api", "status": "locked", "grounding": "registry",
         "endpoint": {"method": contract[0], "path": contract[1]},
         "producer": {"todo_idx": 0, "project_id": "p_prod"},
         "consumers": [{"todo_idx": 1, "project_id": "p_cons"}]}
    pf = registry.producer_facts_for_diff(prod_diff, prod_proj)
    cf = registry.consumer_facts_for_diff(cons_diff, cons_proj)
    fin = verify_spec_finalize(contracts=[c], todo_diffs={0: prod_diff, 1: cons_diff},
                               todo_projects={0: prod_proj, 1: cons_proj}, tenant_id="t")
    return {"rl_prod": route_lock.check_party("producer", contract, pf) is not None,
            "rl_cons": route_lock.check_party("consumer", contract, cf) is not None,
            "dpv": route_lock.double_prefix_violation(contract, cf) is not None,
            "built": pc._built(contract, pf),
            "fin_ok": fin.ok, "verdicts": [v["check"] for v in fin.verdicts]}


_R9_TS = {"id": "p", "settings": {"languages": ["typescript"]}}
_R9_CS = {"id": "p", "settings": {"languages": ["csharp"]}}
_R9_PY = {"id": "p", "settings": {"languages": ["python"]}}
_R9_ENV = "+export const environment = { apiUrl: 'https://api.example.com/api' };\n"
_R9_CS_PROD = ('@@ -1,3 +1,7 @@\n+[Route("api/offers")]\n+public class C : ControllerBase\n'
               '+{\n+    [HttpGet]\n+    public IActionResult G() => Ok();\n+}\n')


def test_r9_double_prefix_is_red_at_both_layers_in_every_spelling():
    """E-5 / E-6: the incident this whole line of work exists to close. Both the
    direct `${environment.apiUrl}/api/offers` and the `private baseUrl =
    environment.apiUrl` indirection must be RED at the per-todo gate AND at
    finalize — a split verdict burns two paid re-dos and ships the 404."""
    for consumer in ("+  list() { return this.http.get(`${environment.apiUrl}/api/offers`); }\n",
                     "+  private baseUrl = environment.apiUrl;\n"
                     "+  list() { return this.http.get(`${this.baseUrl}/api/offers`); }\n"):
        r = _r9_chain(("GET", "/api/offers"), {"Api/O.cs": _R9_CS_PROD},
                      {"src/environments/environment.ts": _R9_ENV,
                       "src/app/o.service.ts": consumer}, _R9_CS, _R9_TS)
        assert r["dpv"] is True and r["fin_ok"] is False
        assert r["verdicts"] == ["consumer_double_prefix"], consumer


def test_r9_correct_work_is_green_through_every_layer():
    """E-7 / E-8 / E-9 / E-10: four shapes that were FALSE REDs — a C# chain with
    a comment in it, a documentation-only consumer edit, a DRF mixin viewset with
    one overridden action, and a correct v2 producer under a multi-router
    urls.py. Every layer must agree that nothing is wrong."""
    cases = [
        (("GET", "/api/offers/{id}"),
         {"Program.cs": '@@ -1,3 +1,7 @@\n+var offers = app.MapGroup("/api/offers");\n+offers\n'
                        '+    // read one offer\n+    .MapGet("/{id}", GetById);\n'},
         {"src/app/o.service.ts": "+  one(id) { return this.http.get(`/api/offers/${id}`); }\n"},
         _R9_CS, _R9_TS),
        (("GET", "/api/v1/offers"),
         {"src/routes/o.ts": "+router.get('/api/v1/offers', list);\n"},
         {"src/app/o.service.ts": "@@ -1,4 +1,5 @@\n /**\n"
                                  "+  * @deprecated the old route was this.http.get('/api/v1/legacy-offers')\n"
                                  "  */\n   list() { return this.http.get('/api/v1/offers'); }\n"},
         _R9_TS, _R9_TS),
        (("GET", "/api/items"),
         {"app/urls.py": "@@ -1,3 +1,5 @@\n+router = DefaultRouter()\n"
                         "+router.register(r'items', ItemViewSet)\n"
                         "+    path('api/', include(router.urls)),\n",
          "app/views.py": "@@ -1,2 +1,5 @@\n+class ItemViewSet(mixins.ListModelMixin, "
                          "mixins.CreateModelMixin, viewsets.GenericViewSet):\n"
                          "+    def create(self, request):\n+        return Response()\n"},
         {"src/app/o.service.ts": "+  list() { return this.http.get('/api/items'); }\n"},
         _R9_PY, _R9_TS),
        (("POST", "/api/v2/items"),
         {"app/urls.py": "@@ -1,3 +1,8 @@\n+v1_router = DefaultRouter()\n"
                         "+v1_router.register(r'items', ItemReadViewSet)\n"
                         "+v2_router = DefaultRouter()\n"
                         "+v2_router.register(r'items', ItemViewSet)\n"
                         "+    path('api/v1/', include(v1_router.urls)),\n"
                         "+    path('api/v2/', include(v2_router.urls)),\n",
          "app/views.py": "@@ -1,2 +1,4 @@\n+class ItemReadViewSet(viewsets.ReadOnlyModelViewSet):\n"
                          "+    pass\n+class ItemViewSet(viewsets.ModelViewSet):\n+    pass\n"},
         {"src/app/o.service.ts": "+  add(x) { return this.http.post('/api/v2/items', x); }\n"},
         _R9_PY, _R9_TS),
    ]
    for contract, pd, cd, pp, cp in cases:
        r = _r9_chain(contract, pd, cd, pp, cp)
        assert not r["rl_prod"] and not r["rl_cons"] and not r["dpv"], contract
        assert r["built"] is True and r["fin_ok"] is True, (contract, r)


def test_r9_a_route_that_does_not_run_is_never_built():
    """E-1 / E-2 / E-3: a TypeScript route that exists only inside a block
    comment, a Go handler whose DELETE comes from a second non-method switch,
    and a DRF viewset that 405s DELETE via http_method_names. None of the three
    may satisfy the contract."""
    from v2.contracts import producer_completeness as pc
    from v2.contracts import registry
    cases = [
        (("GET", "/api/v1/offers"), {"src/routes/o.ts": "+/*\n+router.get('/api/v1/offers', list);\n+*/\n"}, _R9_TS),
        (("DELETE", "/api/items/{id}"),
         {"main.go": '@@ -1,2 +1,3 @@\n+\tmux.HandleFunc("/api/items", handleItems)\n',
          "h.go": '@@ -1,2 +1,12 @@\n+func handleItems(w http.ResponseWriter, r *http.Request) {\n'
                  '+\tswitch r.Method {\n+\tcase http.MethodGet:\n+\t\tlist(w)\n'
                  '+\tdefault:\n+\t\thttp.Error(w, "", 405)\n+\t}\n'
                  '+\tswitch r.URL.Query().Get("op") {\n+\tcase "DELETE":\n+\t\tx()\n+\t}\n+}\n'},
         {"id": "p", "settings": {"languages": ["go"]}}),
        (("DELETE", "/api/items/{id}"),
         {"app/urls.py": "@@ -1,3 +1,5 @@\n+router = DefaultRouter()\n"
                         "+router.register(r'items', ItemViewSet)\n"
                         "+    path('api/', include(router.urls)),\n",
          "app/views.py": "@@ -1,2 +1,4 @@\n+class ItemViewSet(viewsets.ModelViewSet):\n"
                          "+    http_method_names = ['get', 'head', 'options']\n"},
         _R9_PY),
    ]
    for contract, diff, proj in cases:
        facts = registry.producer_facts_for_diff(diff, proj)
        assert pc._built(contract, facts) is False, (contract, [(f.method, f.url) for f in facts])
