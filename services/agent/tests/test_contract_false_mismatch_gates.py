"""Contract false-mismatch mechanisms (2026-09-05, National Day Offer specs).

Every contract that day was tagged `invented` at spec-gen, one path was grafted
onto an unrelated route, the TS extractor produced a `GET /id` garbage fact,
route_lock failed the frontend's LAST attempt on it while finalize posted
GREEN, the validator dropped a contract's producer todo and the consumer
shipped calling a route nobody built (customer 405), and the C# prefix loss
re-pinned a contract to a truncated path. This file pins the four fixes:

  1. resolve.is_related_drift / route_lock.check_party — a CONSUMER is judged
     only on calls RELATED to the contract; param-only facts are ignored.
  2. typescript — unresolved template heads fold to `{p}` (never '' / garbage),
     bare param paths are dropped, constant-reference calls resolve.
  3. intent.producer_creates_endpoint — a new action on a known resource, a
     coverage-named todo, or a creating todo is `intended_new`, not `invented`.
  4. rebind — dropping a producer with a surviving consumer is vetoed; every
     other drop re-binds the parties; finalize refuses GREEN for a contract
     whose producer binds to no todo. feedforward/verifier never re-pin onto a
     suffix-agreeing (prefix-lost) route.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace as F

import pytest

from v2.contracts import intent
from v2.contracts import route_lock as rl
from v2.contracts import typescript as ts
from v2.contracts.feedforward import reconcile_endpoint
from v2.contracts.rebind import rebind_after_drop, veto_producer_drops
from v2.contracts.resolve import (
    is_param_only_path,
    is_related_drift,
    paths_agree,
    routes_agree,
)
from v2.contracts.verifier import verify_spec_finalize

_C = ("POST", "/v1/national-day-offer")


# ── 1. shared route-shape rules ───────────────────────────────────────────
def test_param_only_paths_name_no_route():
    for u in ("/{p}", "/${id}", "/", "", "/{id}"):
        assert is_param_only_path(u), u
    for u in ("/id", "/v1/x", "${base}/account/x", "/v1/national-day-offer/"):
        assert not is_param_only_path(u), u


def test_paths_agree_is_suffix_tolerant_and_method_free():
    assert paths_agree("/api/NationalDayOffer/package/{packageId}", "/package/{packageId}")
    assert not paths_agree("/account/requestotplogin", "/verifyotplogin")
    assert routes_agree("PUT", "/v1/national-day-offer/{id}", "put", "/national-day-offer/{x}")
    assert not routes_agree("GET", "/a", "POST", "/a")


def test_unrelated_consumer_call_is_not_drift():
    # the prod garbage fact + a list call on a sibling resource
    assert not is_related_drift(_C, "GET", "/id")
    assert not is_related_drift(_C, "POST", "/api/courses/courses")
    # a different action on the same resource with a different verb
    assert not is_related_drift(_C, "PUT", "/v1/national-day-offer/{id}")


def test_related_consumer_drift_is_still_drift():
    assert is_related_drift(_C, "GET", "/v1/national-day-offer")          # wrong verb
    assert is_related_drift(_C, "POST", "/v1/national-day-offers")        # near-miss
    assert is_related_drift(("POST", "/account/authenticatea-otp"),
                            "POST", "/account/authenticate-otp")           # the OTP typo


def test_check_party_consumer_ignores_unrelated_and_param_only():
    facts = [F(method="GET", url="/id"), F(method="GET", url="/{p}"),
             F(method="GET", url="/api/courses/courses")]
    assert rl.check_party("consumer", _C, facts) is None
    # ... but a related drift is still a violation, listing ONLY the related calls
    v = rl.check_party("consumer", _C, facts + [F(method="GET", url="/v1/national-day-offer")])
    assert v is not None and v["emitted"] == ["GET /v1/national-day-offer"]


def test_check_party_producer_semantics_unchanged():
    v = rl.check_party("producer", ("POST", "/account/requestotplogin"),
                       [F(method="POST", url="/verifyotplogin")])
    assert v is not None  # a producer emitting a different action is still drift
    assert rl.check_party("producer", _C, [F(method="POST", url="/{p}")]) is None


# ── 2. TypeScript consumer extraction ──────────────────────────────────────
def _diff(path, body):
    return (f"+++ b/{path}\n@@ -0,0 +1,{len(body.splitlines())} @@\n"
            + "\n".join("+" + ln for ln in body.splitlines()))


_CONSTS = _diff("src/app/ndo.endpoints.ts",
                "export const NDO = {\n  create: '/v1/national-day-offer',\n"
                "  update: '/v1/national-day-offer/{id}',\n};\n")


def _facts(line, consts=True):
    files = {"src/app/svc.ts": _diff("src/app/svc.ts", line)}
    if consts:
        files["src/app/ndo.endpoints.ts"] = _CONSTS
    return [(f.method, f.url) for f in ts.extract_consumer_facts(files)]


def test_ts_bare_param_template_yields_no_fact():
    assert _facts("this.http.get<O>(`${this.base}/${id}`);") == []
    assert _facts("this.http.get<O>(`${this.base}/` + id);", consts=False) == []


def test_ts_unresolved_param_folds_to_placeholder_not_empty():
    assert _facts("this.http.delete(`${environment.apiUrl}/v1/national-day-offer/${id}`);",
                  consts=False) == [("DELETE", "/v1/national-day-offer/{p}")]


def test_ts_constant_reference_call_resolves_through_the_diff():
    assert _facts("this.http.post<O>(NDO.create, body);") == [("POST", "/v1/national-day-offer")]
    assert _facts("this.http.put<O>(NDO.update.replace('{id}', String(id)), body);") \
        == [("PUT", "/v1/national-day-offer/{id}")]
    # unknown constant (endpoints file NOT in the diff) → no guess, no garbage
    assert _facts("this.http.post<O>(NDO.create, body);", consts=False) == []


# ── 3. creation intent at spec-gen ─────────────────────────────────────────
def test_intent_known_resource_new_action_is_intended_new():
    routes = [{"method": "GET", "path": "/api/NationalDayOffer/bundle-offer"},
              {"method": "GET", "path": "/api/courses/courses"}]
    why = intent.producer_creates_endpoint(
        todos=[{"title": "backend"}], coverage=[], producer={"todo_idx": 0},
        path="/api/national-day-offer/courses", producer_routes=routes)
    assert why.startswith("resource_known:")
    # the resource ROOT itself (POST create) is known when routes hang under it
    assert intent.resource_known_in_routes("/v1/national-day-offer", routes)


def test_existing_exact_route_is_not_intended_new_so_grounding_runs():
    """spec_ab9c3b6c (2026-09-17): the EXACT route already exists on the server
    (GET api/users/activatet/{id}); the model guessed POST. `resource_known` fired
    on the parent resource `users` → sibling_creates=True → grounding SUPPRESSED →
    the POST guess survived → producer_completeness demanded the absent POST →
    redo→0-files→exhaust→spec FAILED. When the exact route EXISTS it is MODIFIED,
    not created — producer_creates_endpoint must return '' so resolve_endpoint can
    adopt the server-sovereign method (GET)."""
    real = [{"method": "GET", "path": "/api/users/activatet/{userId}", "fresh": True}]
    # exact route exists (base/case/param folded) → NOT intended-new → grounding runs
    assert intent.exact_producer_route_exists("/Users/activatet/{userId}", real) is True
    assert intent.producer_creates_endpoint(
        todos=[{"title": "backend"}], coverage=[], producer={"todo_idx": 0},
        path="/Users/activatet/{userId}", producer_routes=real) == ""
    # GUARD: a genuinely NEW action on the SAME known resource (exact route absent)
    # is still intended-new → grounding stays suppressed (unchanged behavior).
    assert intent.exact_producer_route_exists("/api/users/deactivate/{userId}", real) is False
    assert intent.producer_creates_endpoint(
        todos=[{"title": "backend"}], coverage=[], producer={"todo_idx": 0},
        path="/api/users/deactivate/{userId}", producer_routes=real).startswith("resource_known:")
    # GUARD: a stale route is not evidence-of-existence
    stale = [{"method": "GET", "path": "/api/users/activatet/{userId}", "fresh": False}]
    assert intent.exact_producer_route_exists("/Users/activatet/{userId}", stale) is False
    # ADVERSARIAL (attack D): the exact-existence gate covers ALL reasons, not just
    # `resource_known`. A MODIFY-an-existing-route todo whose title NAMES the path
    # (or whose coverage names it) must still NOT suppress grounding — else the same
    # POST-on-existing-GET death-spiral recurs via a different reason.
    tmod = {"title": "Fix the activatet endpoint",
            "description": "update /Users/activatet/{userId} internal values"}
    assert intent.producer_creates_endpoint(
        todos=[tmod], coverage=[], producer={"todo_idx": 0},
        path="/Users/activatet/{userId}", producer_routes=real) == ""
    assert intent.producer_creates_endpoint(
        todos=[{"title": "Add users activatet endpoint"}],
        coverage=[{"status": "missing", "addressed_by_todo": "add users activatet endpoint"}],
        producer={"todo_idx": 0}, path="/Users/activatet/{userId}", producer_routes=real) == ""


def test_intent_action_only_match_is_not_a_known_resource():
    # spec_3eb1b632 shape: `register` exists only as an ACTION → still repairable
    routes = [{"method": "POST", "path": "/account/register"},
              {"method": "POST", "path": "/account/register_via_mobile"}]
    assert intent.resource_known_in_routes("/api/auth/register", routes) is None
    assert intent.producer_creates_endpoint(
        todos=[{"title": "backend"}, {}, {"title": "frontend"}], coverage=[],
        producer={"todo_idx": 0}, path="/v1/tickets",
        producer_routes=[{"method": "GET", "path": "/api/settings/other"}]) == ""


def test_intent_todo_evidence_rules():
    t = {"title": "Add National Day offer admin endpoints",
         "description": "Create and update offers from the panel."}
    assert intent.producer_creates_endpoint(
        todos=[t], coverage=[], producer={"todo_idx": 0},
        path="/v1/national-day-offer") == "producer_todo_creates_resource"
    assert intent.producer_creates_endpoint(
        todos=[{"title": "Course search", "done_when": "GET /api/x/courses/search returns rows"}],
        coverage=[], producer={"todo_idx": 0},
        path="/api/x/courses/search") == "producer_todo_names_path"
    # Re-pinned 2026-09-06 (audit/refutations): a coverage row names a todo by
    # EXACT / token-set title equality only — the old substring credit made
    # 'Offer endpoint' vouch for 'Offer endpoint docs page' and skipped the
    # invented-endpoint repair. The stable `addressed_by_todo_id` path stays fuzzy.
    assert intent.producer_creates_endpoint(
        todos=[{"title": "Add course search endpoint"}],
        coverage=[{"status": "missing",
                   "addressed_by_todo": "Add course search endpoint to NationalDayOffer"}],
        producer={"todo_idx": 0}, path="/api/x/y") == ""
    assert intent.producer_creates_endpoint(
        todos=[{"title": "Add course search endpoint"}],
        coverage=[{"status": "missing", "addressed_by_todo": "add  Course Search endpoint"}],
        producer={"todo_idx": 0}, path="/api/x/y") == "coverage_names_producer_todo"


def test_ground_contracts_keeps_new_action_on_known_resource(monkeypatch):
    """spec_ad54d29ea replay: atlas has NationalDayOffer routes and an unrelated
    /api/courses/courses; the declared /api/national-day-offer/courses must
    stay as declared (no last-segment graft) and must NOT be tagged invented."""
    from v2.agents import spec_generator as sg
    parsed = {
        "contracts": [{
            "id": "ndo_course_search", "type": "http_api",
            "endpoint": {"method": "GET", "path": "/api/national-day-offer/courses"},
            "producer": {"todo_idx": 0, "project_id": "proj_backend"},
            "consumers": [{"todo_idx": 1, "project_id": "proj_frontend"}],
        }],
        "todos": [{"title": "backend"}, {"title": "frontend"}],
        "coverage": [],
    }
    monkeypatch.setattr(
        "atlas.db.producer_routes_for",
        lambda *a, **k: [
            {"method": "GET", "path": "/api/NationalDayOffer/bundle-offer", "indexed_at": None},
            {"method": "GET", "path": "/api/courses/courses", "indexed_at": None}])
    monkeypatch.setattr("atlas.db.http_calls_for", lambda *a, **k: [])
    monkeypatch.setattr(sg, "_route_fresh", lambda *a, **k: True)
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    c = parsed["contracts"][0]
    assert c["endpoint"]["path"] == "/api/national-day-offer/courses"
    assert c.get("grounding") != "invented"


def test_spec_generator_wires_intent_and_rebind():
    from v2.agents import spec_generator as sg
    src = inspect.getsource(sg._ground_contracts)
    assert "_producer_creates(" in src and "contract_intended_new" in src
    # Re-pinned 2026-09-06 (audit/refutations): the scope-lock drop remaps
    # contracts AND dag[] through one old→new table (rebind_after_compaction).
    assert "rebind_after_compaction(" in inspect.getsource(sg._enforce_scope_lock)


# ── 4. dropped todos, unbound parties, prefix-lost re-pins ─────────────────
_CS = [{"id": "c1", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/national-day-offer/current"},
        "producer": {"todo_idx": 0, "project_id": "b"},
        "consumers": [{"todo_idx": 1, "project_id": "f"}]}]


def test_veto_drop_of_a_producer_with_a_surviving_consumer():
    kept, vetoes = veto_producer_drops(_CS, {0})
    assert kept == set() and vetoes[0]["todo_idx"] == 0
    # both parties dropped → nothing to strand → drop stands
    kept, vetoes = veto_producer_drops(_CS, {0, 1})
    assert kept == {0, 1} and vetoes == []


def test_rebind_remaps_indices_and_removes_unbound_contracts():
    cs = [{"id": "c1", "producer": {"todo_idx": 2, "project_id": "b"},
           "consumers": [{"todo_idx": 3, "project_id": "f"}, {"todo_idx": 1, "project_id": "g"}]}]
    out, removed = rebind_after_drop(cs, [0, 2, 3])          # todo 1 dropped
    assert removed == [] and out[0]["producer"]["todo_idx"] == 1
    assert [x["todo_idx"] for x in out[0]["consumers"]] == [2]
    out, removed = rebind_after_drop(_CS, [1])               # producer dropped
    assert out == [] and removed[0]["reason"] == "producer_dropped"


@pytest.mark.asyncio
async def test_repair_spec_never_strands_a_contract_consumer():
    from v2.validators.repair import repair_spec
    spec = {
        "intent": "show the current offer",
        "todos": [
            {"title": "Add current-offer endpoint", "description": "national day offer current endpoint",
             "project_ids": ["proj_a"]},
            {"title": "Load current offer on Offers page", "description": "wire the panel",
             "project_ids": ["proj_a"]},
        ],
        "contracts": [dict(_CS[0], producer={"todo_idx": 0, "project_id": "proj_a"},
                           consumers=[{"todo_idx": 1, "project_id": "proj_a"}])],
    }
    discovery = {
        "discovery_component_inventory": [
            {"component": "national day offer current endpoint", "status": "complete",
             "evidence_files": []}],
        "discovery_affected_project_ids": ["proj_a"],
    }
    out = await repair_spec(spec_parsed=spec, discovery=discovery, llm_repass=None)
    assert out.action == "ship"
    titles = [t["title"] for t in out.spec_parsed["todos"]]
    assert "Add current-offer endpoint" in titles, out.repairs_applied
    assert not any(r.startswith("dropped_todos") for r in out.repairs_applied)


def test_repair_module_wires_veto_and_rebind():
    from v2.validators import repair
    src = inspect.getsource(repair)
    # Re-pinned 2026-09-06 (audit/refutations): dag[] follows the same table.
    assert "veto_producer_drops(" in src and "rebind_after_compaction(" in src


def test_finalize_refuses_green_for_unbound_producer():
    cons_diff = {"src/app/x.ts": _diff("src/app/x.ts",
                                       "this.http.get('/v1/national-day-offer/current');")}
    res = verify_spec_finalize(
        contracts=_CS, todo_diffs={1: cons_diff},
        todo_projects={1: {"id": "f", "settings": {"languages": ["typescript"]}}})
    assert res.ok is False and res.unresolved_producers == ["c1"]
    assert "nobody builds it" in res.error_message


def test_finalize_accepts_prefix_lost_producer_route():
    """C# extractor lost `[Route("api/NationalDayOffer")]` → producer fact is
    `/package/{packageId}`; the consumer calls the full path. Same endpoint."""
    contract = [{"id": "pkg", "type": "http_api",
                 "endpoint": {"method": "GET", "path": "/api/NationalDayOffer/package/{packageId}"},
                 "producer": {"todo_idx": 0, "project_id": "b"},
                 "consumers": [{"todo_idx": 1, "project_id": "f"}]}]
    prod = {"Controllers/N.cs": _diff("Controllers/N.cs",
                                      '    [HttpGet("package/{packageId}")]\n'
                                      "    public IActionResult Pkg(int packageId) => Ok();\n")}
    cons = {"src/app/x.ts": _diff("src/app/x.ts",
                                  "this.http.get(`${this.base}/api/NationalDayOffer/package/${id}`);")}
    res = verify_spec_finalize(
        contracts=contract, todo_diffs={0: prod, 1: cons},
        todo_projects={0: {"id": "b", "settings": {"languages": ["csharp"]}},
                       1: {"id": "f", "settings": {"languages": ["typescript"]}}})
    assert res.ok is True, res.error_message
    assert res.reconciled == []          # the contract was NOT re-pinned to /package/{packageId}
    assert contract[0]["endpoint"]["path"] == "/api/NationalDayOffer/package/{packageId}"


def test_feedforward_does_not_repin_onto_a_suffix_route():
    assert reconcile_endpoint(("GET", "/api/NationalDayOffer/package/{packageId}"),
                              {("GET", "/package/{packageId}")}) is None
    # Re-pinned 2026-09-06 (audit/refutations): a lone UNRELATED route is never
    # adopted (same guard as verifier._self_heal_target, audit D5) — a producer
    # that also registered a health/ping route used to re-pin every contract
    # onto it. A lone RELATED route (same resource, drifted action) still is.
    assert reconcile_endpoint(("POST", "/proposal"), {("POST", "/account/authenticateao")}) is None
    assert reconcile_endpoint(("POST", "/account/authenticate-otp"), {("POST", "/account/authenticateao")}) \
        == ("POST", "/account/authenticateao")


@pytest.mark.asyncio
async def test_status_check_carries_the_finalize_reason(monkeypatch):
    from v2.contracts import contract_status as cs
    posts: list = []

    async def _fake_post(**kw):
        posts.append(kw)
        return True

    monkeypatch.setattr(cs, "post_commit_status", _fake_post)
    res = await cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "x", "sha": "aaa", "repo_full": "org/x", "github_token": "t"}],
        enforce_result={"resolved": True, "residual": [], "attempted": 0},
        audit_catches=[], resolve_repo_token=None, finalize_diverged=True,
        finalize_reason="contract c1: producer party is not a todo of this spec")
    assert res["state"] == "failure"
    assert posts[0]["description"].startswith("Contract drift: contract c1")


def test_pipeline_threads_the_finalize_reason():
    from v2.orchestration import spec_pipeline_v2 as p
    src = inspect.getsource(p)
    assert "finalize_reason=finalize_reason" in src
    assert 'finalize_reason=("" if _ct_result.ok' in src
