"""Residual contract-enforcement holes (2026-09-06, spec_274c27704 /
spec_8d937e67519 / spec_5bc72e4836e) — the three mechanisms PR #458 + #459
did NOT close, plus the single-project registry gap. Each was reproduced
against the merged PR #459 branch before the fix; this file pins the fixes:

  1. csharp — `[HttpGet("{id:int}")]` extracts as `/…/{id}`, never
     `{id{int}}` (the Express `:x`→`{x}` sub mangled the C# constraint), and
     resolve._cmp_key folds legacy `{id{int}}` to `{p}` so the agreement rule
     still holds for facts already persisted.
  2. verifier — a contract whose producer todo is BOUND but delivered NO diff
     is judged against what the producer project already serves; nothing
     served → ok=False (`producer_no_diff`), never `checked=[]` GREEN. The
     legacy all-empty input stays a no-op.
  3. finalize_contracts.dag_mark_todo_failed — a DAG-parallel todo that ends
     not-ok ends `failed` (including a milestone a prior attempt flipped
     `complete`); the pipeline's push block is gated on `ok`.
  4. single-project registry check — route_coherence falls back to the
     tenant's other projects as siblings; the contract-independent
     route_existence check runs for zero-contract specs with the pool widened
     to the tenant and a `route_not_served` catch is a RED status.
"""
from __future__ import annotations

import inspect

import pytest

from v2 import route_coherence as rc
from v2.contracts import csharp
from v2.contracts.contract_registry import route_existence_check
from v2.contracts.contract_status import contracts_ok
from v2.contracts.resolve import _cmp_key, routes_agree
from v2.contracts.verifier import verify_spec_finalize
from v2.orchestration import finalize_contracts as fc

_CANON = ("GET", "/v1/admin/national-day-offers/{id}")

_CS_DIFF = '''+++ b/Controllers/NationalDayOffersAdminController.cs
+[ApiController]
+[Route("admin/national-day-offers")]
+public class NationalDayOffersAdminController : ControllerBase
+{
+    [HttpGet("{id:int}")]
+    public async Task<IActionResult> GetById(int id) => Ok();
+    [HttpPut("{id:int}")]
+    public async Task<IActionResult> Update(int id) => Ok();
+    [HttpGet("{slug?}/history")]
+    public async Task<IActionResult> History(string slug) => Ok();
+    [HttpDelete("{*path}")]
+    public async Task<IActionResult> Purge(string path) => Ok();
+}
'''


# ── 1. C# route-template tokens ───────────────────────────────────────────
def test_csharp_constraint_tokens_extract_as_plain_params():
    facts = {(f.method, f.url) for f in csharp.extract_producer_facts(
        {"Controllers/NationalDayOffersAdminController.cs": _CS_DIFF})}
    assert ("GET", "/admin/national-day-offers/{id}") in facts
    assert ("PUT", "/admin/national-day-offers/{id}") in facts
    assert ("GET", "/admin/national-day-offers/{slug}/history") in facts
    assert ("DELETE", "/admin/national-day-offers/{path}") in facts
    assert not any("{int}" in u or "{id{" in u for _, u in facts), facts


@pytest.mark.parametrize("token,expected", [
    ("{id:int}", "{id}"), ("{id?}", "{id}"), ("{id:int?}", "{id}"),
    ("{*slug}", "{slug}"), ("{**path}", "{path}"),
    ("x/{id:regex(^\\d{3}$)}/y", "x/{id}/y"), ("{id}", "{id}"),
])
def test_dotnet_template_fold(token, expected):
    assert csharp._normalize_dotnet_template(token) == expected


def test_prod_strings_agree_after_fix():
    """The exact prod facts of spec_274c27704: the producer built the contract
    route minus its class-level prefix; both the fresh and the LEGACY
    (already-mangled) extraction must agree with the canonical."""
    assert routes_agree(*_CANON, "GET", "/admin/national-day-offers/{id}")
    assert routes_agree(*_CANON, "GET", "/admin/national-day-offers/{id{int}}")
    assert _cmp_key("/admin/national-day-offers/{id{int}}") == \
        _cmp_key("/admin/national-day-offers/{id}")
    assert not routes_agree(*_CANON, "GET", "/admin/national-day-offers")


# ── 2. verifier: bound producer with no diff ──────────────────────────────
def _contract():
    return {
        "id": "national_day_offer_get_by_id", "type": "http_api",
        "endpoint": {"method": "GET", "path": "/v1/admin/national-day-offers/{id}"},
        "producer": {"project_id": "proj_be", "todo_idx": 0, "todo_id": "todo_be"},
        "consumers": [{"project_id": "proj_fe", "todo_idx": 1, "todo_id": "todo_fe"}],
    }


_FE_DIFF = {"src/app/offers/national-day-offer.endpoints.ts":
            "+export const GET_BY_ID = (id: number) => `/v1/admin/national-day-offers/${id}`;\n"
            "+  return this.http.get(`/v1/admin/national-day-offers/${id}`);"}


def _run(lookup, prod_diff=None, cons_diff=_FE_DIFF, monkeypatch=None):
    if monkeypatch is not None:
        pass
    be, fe = {"id": "proj_be", "settings": {}}, {"id": "proj_fe", "settings": {}}
    return verify_spec_finalize(
        contracts=[_contract()],
        todo_diffs={"todo_be": prod_diff or {}, 0: prod_diff or {},
                    "todo_fe": cons_diff, 1: cons_diff},
        todo_projects={"todo_be": be, 0: be, "todo_fe": fe, 1: fe},
        producer_routes_lookup=lookup,
    )


def test_bound_producer_without_diff_and_nothing_served_fails(monkeypatch):
    r = _run(lambda p: [{"method": "GET", "path": "/v1/national-day-offer/current"}],
             monkeypatch=monkeypatch)
    assert r.ok is False
    assert "national_day_offer_get_by_id" in r.unresolved_producers
    checks = {v["check"] for v in r.verdicts if not v.get("passed")}
    assert "producer_no_diff" in checks
    assert r.contract_ids_checked == []   # never a phantom "checked"


def test_bound_producer_without_diff_but_route_already_served_passes(monkeypatch):
    # The producer project already serves it (prefix-less C# fact, constraint token).
    r = _run(lambda p: [{"method": "GET", "path": "admin/national-day-offers/{id:int}"}],
             monkeypatch=monkeypatch)
    assert r.ok is True
    assert r.contract_ids_checked == ["national_day_offer_get_by_id"]
    assert any(v["check"] == "producer_preexisting" and v["passed"] for v in r.verdicts)


def test_bound_producer_without_diff_and_no_lookup_is_fail_closed(monkeypatch):
    r = _run(None, monkeypatch=monkeypatch)
    assert r.ok is False
    assert {v["check"] for v in r.verdicts if not v.get("passed")} == \
        {"producer_routes_unavailable"}


def test_lookup_crash_is_logged_not_swallowed_and_fails_closed(monkeypatch):
    def _boom(_p):
        raise RuntimeError("atlas down")
    r = _run(_boom, monkeypatch=monkeypatch)
    assert r.ok is False
    assert any(v["check"] == "producer_routes_unavailable" for v in r.verdicts)


def test_legacy_all_empty_diffs_stay_a_noop(monkeypatch):
    r = _run(None, cons_diff={}, monkeypatch=monkeypatch)
    assert r.ok is True and r.verdicts == []


# ── 3. DAG-parallel: not-ok todo ends failed, never pushed ────────────────
def test_dag_mark_todo_failed_demotes_even_a_complete_milestone(monkeypatch):
    written: list = []
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "list_milestones_for_todo", lambda tid: [
        {"id": "ms_complete", "status": "complete"},
        {"id": "ms_exec", "status": "executing"},
        {"id": "ms_cancelled", "status": "cancelled"},
    ])
    monkeypatch.setattr(vspec, "update_milestone_status",
                        lambda mid, status, **kw: written.append((mid, status, kw.get("error"))))
    fc.dag_mark_todo_failed("todo_be", {"ok": False, "milestones": [{"milestone_id": "ms_complete"}],
                                        "error": "CONTRACT_ROUTE_LOCK_VIOLATION: redo"})
    assert [(m, s) for m, s, _ in written] == [("ms_complete", "failed"), ("ms_exec", "failed")]
    assert all("CONTRACT_ROUTE_LOCK_VIOLATION" in (e or "") for _, _, e in written)


def test_dag_mark_todo_failed_skips_a_parked_milestone(monkeypatch):
    # 2026-09-28 invariant (only the customer or the zombie sweep ends a task): a
    # milestone parked awaiting the customer's answer (data.awaiting_user_input)
    # must NEVER be auto-failed — that killed the spec + orphaned the answer.
    written: list = []
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "list_milestones_for_todo", lambda tid: [
        {"id": "ms_parked", "status": "planning", "data": {"awaiting_user_input": True}},
        {"id": "ms_stuck", "status": "executing"},
    ])
    monkeypatch.setattr(vspec, "update_milestone_status",
                        lambda mid, status, **kw: written.append((mid, status)))
    fc.dag_mark_todo_failed("todo_x", {"ok": False, "milestones": [{"milestone_id": "ms_parked"}],
                                       "error": "planner_needs_clarification: give me the price ids"})
    assert written == [("ms_stuck", "failed")]   # parked survives; a real stuck sibling still fails


def test_dag_mark_todo_failed_skips_parked_when_data_is_json_string(monkeypatch):
    written: list = []
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "list_milestones_for_todo", lambda tid: [
        {"id": "ms_parked", "status": "planning", "data": '{"awaiting_user_input": true}'},
    ])
    monkeypatch.setattr(vspec, "update_milestone_status",
                        lambda mid, status, **kw: written.append((mid, status)))
    fc.dag_mark_todo_failed("todo_x", {"ok": False, "milestones": [{"milestone_id": "ms_parked"}],
                                       "error": "planner_needs_clarification"})
    assert written == []


def test_dag_mark_todo_failed_is_a_noop_for_an_ok_todo(monkeypatch):
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "list_milestones_for_todo",
                        lambda tid: (_ for _ in ()).throw(AssertionError("must not be called")))
    fc.dag_mark_todo_failed("todo_be", {"ok": True, "milestones": [{"milestone_id": "m"}]})


def test_finalize_verifier_receives_the_atlas_lookup():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "producer_routes_lookup=_fc.atlas_producer_routes_lookup(_ct_tenant)" in src
    assert "await _fc.zero_contract_route_pass(" in src
    # Re-pinned 2026-09-06 (audit/refutations): the zero-contract pass runs
    # whenever the spec carries no HTTP-typed contract (a derived shared_dto
    # the verifier skips must not disable it).
    assert "if not _ct_http and last_per_project:" in src


# ── 4. single-project registry check ──────────────────────────────────────
_PROJECTS = {
    "proj_be": {"id": "proj_be", "tenant_id": "tenant_a"},
    "proj_fe": {"id": "proj_fe", "tenant_id": "tenant_a"},
    "proj_other": {"id": "proj_other", "tenant_id": "tenant_a"},
    "proj_foreign": {"id": "proj_foreign", "tenant_id": "tenant_b"},
}


def test_route_coherence_siblings_fall_back_to_same_tenant_projects():
    here = {"milestones": [{"project_id": "proj_be"}]}
    assert rc._sibling_project_ids({"edit_project_ids": ["proj_be"]}, _PROJECTS, here) == \
        ["proj_fe", "proj_other"]                       # never proj_foreign
    assert rc._sibling_project_ids({"edit_project_ids": ["proj_be", "proj_fe"]}, _PROJECTS, here) == \
        ["proj_fe"]                                    # multi-project unchanged
    assert rc._sibling_project_ids({"edit_project_ids": ["zz"]}, _PROJECTS,
                                   {"milestones": [{"project_id": "zz"}]}) == []


def test_tenant_projects_for_route_pool_never_crosses_tenants():
    pool = fc.tenant_projects_for_route_pool(_PROJECTS, "tenant_a")
    assert {p["id"] for p in pool} == {"proj_be", "proj_fe", "proj_other"}
    assert fc.tenant_projects_for_route_pool(_PROJECTS, "") == []


def test_zero_contract_route_check_flags_a_consumer_call_nobody_serves():
    fe = {"id": "proj_fe", "settings": {"languages": ["typescript"]}}
    cons = {"src/app/svc.ts": "+  return this.http.get(`${this.base}/v1/tickets`);\n"
                              "+  return this.http.post(`/v1/tickets/${id}/messages`, body);\n"
                              "+  return this.http.get(`/v1/national-day-offer/current`);"}
    served = [{"path": "api/settings/tickets"}, {"path": "api/settings/updateticket"},
              {"path": "v1/national-day-offer/current"}]
    res = route_existence_check(tenant_id="tenant_a", todo_diffs={"t1": cons},
                                todo_projects={"t1": fe}, producer_pool=served)
    reasons = {c["reason"] for c in res["catches"]}
    assert reasons == {"route_not_served"}
    assert {c["endpoint"] for c in res["catches"]} == {"GET /v1/tickets", "POST /v1/tickets/{p}/messages"}
    assert "GET /v1/national-day-offer/current" not in res["fired"]
    assert contracts_ok(None, res["catches"]) is False       # → RED status
    assert contracts_ok(None, []) is True


def test_zero_contract_route_check_is_silent_without_a_pool():
    fe = {"id": "proj_fe", "settings": {"languages": ["typescript"]}}
    res = route_existence_check(tenant_id="tenant_a", todo_diffs={"t1": {"a.ts": "+http.get('/v1/x')"}},
                                todo_projects={"t1": fe}, producer_pool=[])
    assert res["catches"] == [] and res["pooled"] == 0


@pytest.mark.asyncio
async def test_zero_contract_route_pass_publishes_red_only_on_catches(monkeypatch):
    from v2.contracts import contract_registry as reg
    published: list = []

    async def _publish(**kw):
        published.append(kw)

    monkeypatch.setattr(reg, "run_zero_contract_route_check",
                        lambda **kw: {"pooled": 3, "fired": ["GET /v1/tickets"],
                                      "catches": [{"reason": "route_not_served", "endpoint": "GET /v1/tickets"}]})
    ms = {"proj_fe": [{"todo_idx": 0, "todo_id": "t0", "project_id": "proj_fe",
                       "diff_per_file": {"a.ts": "+x"}}]}
    res = await fc.zero_contract_route_pass(
        session={"tenant_id": "tenant_a"}, milestones_per_project=ms,
        all_projects=_PROJECTS, spec_id="spec_x", publish=_publish)
    assert res["catches"] and len(published) == 1
    assert published[0]["audit_catches"][0]["reason"] == "route_not_served"
    assert published[0]["enforce_result"] is None and published[0]["finalize_diverged"] is False

    published.clear()
    monkeypatch.setattr(reg, "run_zero_contract_route_check",
                        lambda **kw: {"pooled": 3, "fired": [], "catches": []})
    await fc.zero_contract_route_pass(
        session={"tenant_id": "tenant_a"}, milestones_per_project=ms,
        all_projects=_PROJECTS, spec_id="spec_x", publish=_publish)
    # Re-pinned 2026-09-06 (audit/refutations): a check that RAN clean publishes
    # GREEN (a status-less PR was painted `failure` by the 90-min backfill).
    assert len(published) == 1 and published[0]["audit_catches"] == []
    published.clear()
    monkeypatch.setattr(reg, "run_zero_contract_route_check",
                        lambda **kw: {"pooled": 0, "fired": [], "catches": [], "skipped": "flag_off"})
    await fc.zero_contract_route_pass(
        session={"tenant_id": "tenant_a"}, milestones_per_project=ms,
        all_projects=_PROJECTS, spec_id="spec_x", publish=_publish, degraded=True)
    assert published == []   # contracts WAIVED + check skipped → fail-closed, no GREEN
    published.clear()
    # …but a spec that never had contracts publishes SCOPE green, else the
    # 90-minute fail-closed sweeper paints the correct PR RED (2026-09-06 live:
    # 7 statuses across ~20 specs in 14 days).
    await fc.zero_contract_route_pass(
        session={"tenant_id": "tenant_a"}, milestones_per_project=ms,
        all_projects=_PROJECTS, spec_id="spec_x", publish=_publish)
    assert len(published) == 1 and published[0]["audit_catches"] == []
    published.clear()

    # no diffs at all → skipped before any lookup
    res = await fc.zero_contract_route_pass(
        session={"tenant_id": "tenant_a"},
        milestones_per_project={"proj_fe": [{"todo_idx": 0, "todo_id": "t0", "project_id": "proj_fe",
                                             "diff_per_file": {}}]},
        all_projects=_PROJECTS, spec_id="spec_x", publish=_publish)
    assert res.get("skipped") == "no_diffs" and published == []


def test_route_existence_shadow_still_logs_only(monkeypatch):
    """The contract-bearing path keeps its non-blocking shadow wrapper."""
    from v2.contracts import contract_registry as reg
    src = inspect.getsource(reg._route_existence_shadow)
    assert "route_existence_check(" in src and "SHADOW" in src
