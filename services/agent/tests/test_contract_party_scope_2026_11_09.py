"""S-AKXQ8J 2026-11-09 (spec_464cbc589aa74331, acmeapp#100) — contract-party-pr-scope.

Steps 7 and 8 of the Main App are BOTH consumer parties of funnel_structure_get in
the SAME project (one PR). Step 7 calls GET /v1/funnels/{funnel_id}/structure
(funnel.service.ts); step 8 makes no call (it renders what step 7 fetched). Judged
per party, step 8 read "unverifiable / no_facts" -> card problem #1 (a false
positive). At PR level the route holds: a consumer party is satisfied when a
same-project sibling party of the same contract calls the route.
"""
import pytest

from v2.contracts import contract_registry as cr
from v2.contracts import drift_explain as dx
from v2.contracts import party_scope as ps
from v2.contracts.schema import Contract
from v2.contracts.verifier import verify_spec_finalize

T_PROD, T_S7, T_S8 = "todo_8b3dfb06", "todo_88a4e183", "todo_fc43df3d"
ROUTE = ("GET", "/v1/funnels/{funnel_id}/structure")
BT = chr(96)


def _nf(path, text):
    lines = text.splitlines()
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + ln + "\n" for ln in lines))


CTL = '''using Microsoft.AspNetCore.Mvc;
namespace ACA.API.Controllers;

[ApiController]
[Route("v1/funnels")]
public class FunnelsController : ControllerBase
{
    [HttpGet("{funnelId}/structure")]
    public async Task<IActionResult> GetStructure(Guid funnelId)
    {
        return Ok(new { funnel_id = funnelId, stages = new List<object>() });
    }
}
'''

SVC_OK = '''import { HttpClient } from '@angular/common/http';
import { environment } from '../../environments/environment';
export class FunnelService {
  constructor(private http: HttpClient) {}
  getStructure(funnelId: string) {
    return this.http.get<FunnelStructure>(''' + BT + '${environment.API}/v1/funnels/${funnelId}/structure' + BT + ''');
  }
}
'''

SVC_WRONG = SVC_OK.replace("/structure", "/layout")

COMP_NO_CALL = '''import { Component, Input } from '@angular/core';
@Component({ selector: 'app-funnel-flow', templateUrl: './funnel-flow.component.html' })
export class FunnelFlowComponent {
  @Input() structure: any;
  get stages() { return this.structure?.stages ?? []; }
}
'''

COMP_OTHER_GET = '''import { HttpClient } from '@angular/common/http';
import { environment } from '../../environments/environment';
export class FunnelStatsService {
  constructor(private http: HttpClient) {}
  stats(funnelId: string) {
    return this.http.get<any>(''' + BT + '${environment.API}/v1/funnels/${funnelId}/stats' + BT + ''');
  }
}
'''


def _contract(app7="app", app8="app"):
    return {"id": "funnel_structure_get", "type": "http_api", "status": "locked", "transport": "http",
            "endpoint": {"method": ROUTE[0], "path": ROUTE[1]},
            "producer": {"project_id": "v1", "todo_idx": 0, "todo_id": T_PROD},
            "consumers": [{"project_id": app7, "todo_idx": 6, "todo_id": T_S7},
                          {"project_id": app8, "todo_idx": 7, "todo_id": T_S8}]}


def _diffs(s7=SVC_OK, s8=COMP_NO_CALL):
    return {T_PROD: {"ACA.API/Controllers/FunnelsController.cs": _nf("ACA.API/Controllers/FunnelsController.cs", CTL)},
            T_S7: {"src/app/services/funnel.service.ts": _nf("src/app/services/funnel.service.ts", s7)},
            T_S8: {"src/app/funnel-flow/funnel-flow.component.ts":
                   _nf("src/app/funnel-flow/funnel-flow.component.ts", s8)}}


def _projects(app8="app"):
    return {T_PROD: {"id": "v1", "name": "Backend V1"}, T_S7: {"id": "app", "name": "Main App"},
            T_S8: {"id": app8, "name": "Main App"}}


def _treaty(contract=None, diffs=None, projects=None):
    return cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[contract or _contract()], todo_diffs=diffs or _diffs(),
        todo_projects=projects or _projects(), producer_lookup=lambda *a, **k: [])


def _rows(res, party):
    return [d for d in res["drift"] if d.get("party_key") == party]


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    pass


# ── STEP C treaty verify ─────────────────────────────────────────────────────

def test_case_step8_no_call_is_satisfied_by_step7_same_pr():
    res = _treaty()
    assert _rows(res, T_S8) == []          # was: unverifiable / no_facts (card problem #1)
    assert _rows(res, T_S7) == []          # step 7 conforms
    rec = res["party_scoped"][0]
    assert rec["party_key"] == T_S8 and rec["sibling"] == T_S7 and rec["project_id"] == "app"
    assert "funnel.service.ts:6" in rec["evidence"]


def test_sibling_in_another_project_does_not_cover():
    res = _treaty(contract=_contract(app8="admin"), projects=_projects(app8="admin"))
    rows = _rows(res, T_S8)
    assert rows and rows[0]["reason"] == "unverifiable" and rows[0].get("no_facts")


def test_sibling_divergence_is_not_copied_and_does_not_cover():
    res = _treaty(diffs=_diffs(s7=SVC_WRONG))
    s7 = _rows(res, T_S7)
    assert s7 and not s7[0].get("no_facts")              # step 7 keeps its own (wrong-route) row
    s8 = _rows(res, T_S8)
    assert s8 and s8[0].get("no_facts")                  # nobody in the PR calls the route → still UNKNOWN
    assert not res.get("party_scoped")


def test_party_with_unrelated_call_is_satisfied_by_conforming_sibling():
    res = _treaty(diffs=_diffs(s8=COMP_OTHER_GET))
    assert _rows(res, T_S8) == [] and _rows(res, T_S7) == []


# ── finalize verifier (verify_spec_finalize) ─────────────────────────────────

def _finalize(diffs):
    return verify_spec_finalize(contracts=[_contract()], todo_diffs=diffs, todo_projects=_projects())


def test_finalize_unrelated_get_in_step8_is_not_a_divergence():
    res = _finalize(_diffs(s8=COMP_OTHER_GET))
    bad = [v for v in res.verdicts if v.get("check") == "endpoint_url_consistent" and not v.get("passed")]
    assert bad == [], bad


# ── card residual (drift_explain.build) ──────────────────────────────────────

def _no_facts_row():
    return {"contract_id": "funnel_structure_get", "side": "consumer", "party_key": T_S8,
            "reason": "unverifiable", "unverifiable": True, "no_facts": True,
            "treaty_endpoint": ROUTE, "emitted_endpoint": ("", "")}


def test_card_drops_no_facts_residual_covered_by_sibling():
    items = dx.build(residual=[_no_facts_row()], catches=[], contracts=[_contract()],
                     project_names={"app": "Main App", "v1": "Backend V1"},
                     todo_ids=[T_PROD, "a", "b", "c", "d", "e", T_S7, T_S8], todo_diffs=_diffs())
    assert items == []


# ── pure replay helpers ──────────────────────────────────────────────────────

def test_merged_consumer_facts_unions_same_project_parties():
    c = Contract.from_dict(_contract())
    step8 = c.consumers[1]
    facts = ps.merged_consumer_facts(c, step8, todo_diffs=_diffs(), todo_projects=_projects())
    assert [(f.method, f.file_path) for f in facts] == [("GET", "src/app/services/funnel.service.ts")]
    assert ps.agreeing(facts, *ROUTE) is not None
    assert ps.siblings(c, step8) == [c.consumers[0]]


def test_full_file_fallback_for_sibling():
    c = Contract.from_dict(_contract())
    diffs = _diffs()
    diffs[T_S7] = {"src/app/services/funnel.service.ts": "@@ -1 +1 @@\n-x\n+y\n"}
    full = {T_S7: {"src/app/services/funnel.service.ts": SVC_OK}}
    assert ps.sibling_cover(c, c.consumers[1], [], *ROUTE, todo_diffs=diffs, todo_projects=_projects()) is None
    rec = ps.sibling_cover(c, c.consumers[1], [], *ROUTE, todo_diffs=diffs, todo_projects=_projects(),
                           full_files=full)
    assert rec and rec["sibling"] == T_S7


def test_never_raises_on_garbage():
    assert ps.drop_covered_rows([{"side": "consumer", "unverifiable": True}], [{"id": "x"}], None) ==         [{"side": "consumer", "unverifiable": True}]
    assert ps.sibling_cover(None, None, None, "GET", "/x", todo_diffs=None, todo_projects=None) is None
