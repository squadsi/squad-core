"""ctxcontract 2026-11-09 (S-AKXQ8J): protected planner context (A/F1), target service + plan gate (F2),
P2 repair (F4) and PR-head re-check (F5)."""
from __future__ import annotations

import asyncio
import json
import pathlib
from types import SimpleNamespace

import pytest

from v2.contracts import p2_repair as p2r
from v2.contracts import plan_scope_gate as psg
from v2.contracts import target_service as ts
from v2.orchestration import planner_clip_telemetry as pct
from v2.orchestration import planner_protected as ppc

AGENT = pathlib.Path(__file__).resolve().parents[1]
CAT = [{"id": "p_v1", "name": "acmev1"}, {"id": "p_ai", "name": "acmeAI"},
       {"id": "p_app", "name": "acmeapp"}]
APP = {"id": "p_app", "name": "acmeapp", "tenant_id": "t1"}
NL = chr(10)
ENV = {"src/environments/environment.ts": NL.join([
    "export const environment = {", "  production: false,", "  API: 'https://v1.acme.test',",
    "  AI_URL: 'https://ai.acme.test',", "};", ""])}
GUIDE = {"id": "funnel_ai_guide_step", "endpoint": {"method": "POST", "path": "/v1/funnel-ai/guide-step"},
         "producer": {"project_id": "p_ai", "todo_idx": 1}, "consumers": [{"project_id": "p_app", "todo_idx": 8}]}
STRUCT = {"id": "funnel_structure_get", "endpoint": {"method": "GET", "path": "/v1/funnels/{funnel_id}/structure"},
          "producer": {"project_id": "p_v1", "todo_idx": 0},
          "consumers": [{"project_id": "p_app", "todo_idx": 6}, {"project_id": "p_app", "todo_idx": 7}]}
FENCE = "```"


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(ppc, "_on", lambda flag, tenant_id="": ppc.os.getenv(flag, "on") != "off")


def _ct_block(contracts):
    return NL.join(["## CONTRACTS YOU MUST SATISFY", "", "bla", "", FENCE + "json", json.dumps(contracts), FENCE,
                    "", "Rules: ..."])


# -- A / F1 ----------------------------------------------------------------------------

def test_take_contract_parts_moves_the_three_blocks():
    parts = ["## Prior attempts" + NL + "x", _ct_block([GUIDE]), "## COMPILED CONTRACT - ROUTE" + NL + "y",
             "## CONTRACT BINDINGS - REQUIRED IN submit_plan" + NL + "z", "## Atlas" + NL + "w"]
    taken = ppc.take_contract_parts(parts)
    assert len(taken) == 3 and parts == ["## Prior attempts" + NL + "x", "## Atlas" + NL + "w"]
    assert ppc.contracts_of(taken)[0]["id"] == "funnel_ai_guide_step"


REQ = "build the funnel guide"


def _composed(prior=None):
    ctx = ("# DOCS" + NL + "d" * 20000 + NL + NL + "## Original user request" + NL + REQ + NL + NL
           + "## Prior attempts" + NL + "m" * 3000)
    return ppc.compose(ctx, user_message=REQ, contract_parts=[_ct_block([GUIDE])], prior_fail=prior,
                       project=APP, session={"tenant_id": "t1", "data": {"spec_id": "s1"}}, catalog=CAT, texts=ENV)


def test_compose_and_render_keep_request_contracts_and_redo_outside_the_clip():
    ctx = _composed(prior="contract redo: CONTRACT_PATH_DRIFT build POST /v1/funnel-ai/guide-step")
    prot, clip, tail = ppc.split(ctx)
    assert "## Original user request" not in clip and "## Original user request" + NL + REQ in prot
    assert "CONTRACTS YOU MUST SATISFY" in prot and "CONTRACT REDO" in prot and tail == ""
    assert "environment.AI_URL" in prot and "environment.API " in prot
    out = ppc.project_context(ctx + NL + NL + "## CRITICAL - contract-drift repair pass" + NL + "fix it", 16000)
    assert out.index("## Project Context") < out.index("## Protected context")   # docs stay first
    assert REQ in out and "CONTRACTS YOU MUST SATISFY" in out and "contract-drift repair pass" in out
    assert out.split("## Protected context")[0].count("d") <= 16100              # the clip is unchanged


def test_render_without_markers_is_byte_identical():
    for ctx in ("", "abc", "x" * 30000):
        legacy = ("" + NL + "## Project Context" + NL + NL + ctx[:16000] + NL) if ctx else ""
        assert ppc.project_context(ctx, 16000) == legacy


def test_clip_telemetry_reports_protected_chars_and_measures_the_clippable_part():
    ctx = _composed()
    rec = pct.measure(ctx, extra_parts=["## Prior attempts" + NL + "m" * 3000], user_message=REQ, cap=16000)
    assert rec["protected_chars"] > 0 and rec["protected_request"] and rec["protected_contracts"] == 1
    assert rec["protected_targets"] and rec["request_frac"] == 1.0
    assert rec["context_chars"] == len(ppc.split(ctx)[1])


def test_unified_and_spec_pipeline_are_wired():
    uni = (AGENT / "v2/agents/unified.py").read_text()
    assert "planner_protected" in uni and ".project_context(context, _ctx_cap)" in uni
    sp = (AGENT / "v2/orchestration/spec_pipeline.py").read_text()
    i_take = sp.index("_ppc.take_contract_parts(_planner_extra_parts")
    i_build = sp.index("planner_context = _build_analyzer_context(")
    i_comp, i_emit = sp.index("planner_context = _ppc.compose("), sp.index("_pct.emit(planner_context")
    assert i_take < i_build < i_comp < i_emit


# -- F2 ----------------------------------------------------------------------------------

def test_target_service_names_the_ai_base_key_and_warns_off_v1():
    t = ts.resolve(GUIDE, APP, CAT, ENV)
    assert t["producer_name"] == "acmeAI" and t["expr"] == "environment.AI_URL" and t["host"] == "ai.acme.test"
    line = ts.target_line(GUIDE, "consumer", t)
    assert "acmeAI" in line and "environment.AI_URL" in line and "Do NOT call it on environment.API" in line
    assert ts.target_line(GUIDE, "producer", t) == ""


def test_claude_runner_law_is_wired():
    src = (AGENT / "claude_runner.py").read_text()
    assert "with_target(contract_law_block(_obj, _role), c, _role, project_id, project, meta)" in src


def _call(base):
    return "return this.http.post(`" + "${" + base + "}/v1/funnel-ai/guide-step`, body)"


def test_plan_gate_rejects_out_of_scope_and_wrong_service():
    oos = {"executor_brief": "`GET /v1/funnels/{funnel_id}/structure` is not referenced; it is out of scope."}
    got = psg.check([STRUCT], oos, project=APP, todo_idx=7, catalog=CAT, texts=ENV)
    assert [g["kind"] for g in got] == ["CONTRACT_OUT_OF_SCOPE"]
    ws = {"executor_brief": _call("environment.API")}
    got = psg.check([GUIDE], ws, project=APP, todo_idx=8, catalog=CAT, texts=ENV)
    assert [g["kind"] for g in got] == ["CONTRACT_WRONG_SERVICE"] and "environment.AI_URL" in got[0]["expected"]
    assert psg.check([GUIDE], {"executor_brief": _call("environment.AI_URL")}, project=APP, todo_idx=8,
                     catalog=CAT, texts=ENV) == []
    assert psg.check([GUIDE], ws, project={"id": "p_v1"}, todo_idx=3, catalog=CAT, texts=ENV) == []  # not a party


def test_plan_gate_hook_is_wired():
    src = (AGENT / "v2/contracts/plan_gate.py").read_text()
    assert "_psg.violations(session=session" in src


# -- F4 / F5 -----------------------------------------------------------------------------

def _gate(found=True):
    v = [{"contract_id": "funnel_ai_guide_step", "check": "wrong_service", "passed": False,
          "detail": "wrong_service POST /v1/funnel-ai/guide-step: client calls it on base 'environment.API'",
          "party_key": "todo_9", "side": "consumer", "evidence": {"base": "environment.API"}}] if found else []
    return SimpleNamespace(verdicts=v, ok=not found)


def test_rows_turn_proven_wrong_service_into_a_consumer_repair_row():
    rows = p2r.rows(_gate(), [GUIDE], {"todo_9": APP}, target_for=lambda c, p: ts.resolve(c, p, CAT, ENV))
    assert len(rows) == 1 and rows[0]["side"] == "consumer" and rows[0]["party_key"] == "todo_9"
    assert rows[0]["reason"] == "wrong_service" and "environment.AI_URL" in rows[0]["directive"]
    adv = SimpleNamespace(verdicts=[{**_gate().verdicts[0], "advisory": True}])
    assert p2r.rows(adv, [GUIDE], {}) == []


def _run(p2, verify_drift=()):
    from v2.contracts.contract_registry import run_finalize_enforce_repair
    calls = []

    async def re_execute(*, party_key, directive, contracts, todo_diffs, todo_projects):
        calls.append((party_key, directive))
        return {**todo_diffs, party_key: {"src/app/services/funnel-guide.service.ts": "+fixed"}}
    res = asyncio.run(run_finalize_enforce_repair(
        tenant_id="t1", contracts=[GUIDE], todo_diffs={"todo_9": {"a.ts": "+x"}}, todo_projects={"todo_9": APP},
        re_execute=re_execute, re_verify=lambda **k: {"drift": list(verify_drift)}, max_attempts=2, p2=p2))
    return res, calls


def test_step_c_repairs_the_p2_row_and_clears_it_only_when_the_recheck_passes():
    seen = []

    def verify(**kw):
        seen.append(kw["todo_diffs"])
        return _gate(found=False)
    p2 = p2r.rechecker(_gate(), verify, contracts=[GUIDE], todo_projects={"todo_9": APP})
    res, calls = _run(p2)
    assert [c[0] for c in calls] == ["todo_9"] and "CONTRACT_WRONG_SERVICE" in calls[0][1]
    assert res["repaired"] == ["todo_9"] and res["resolved"] and seen   # re-checked on the repaired diffs


def test_step_c_fail_closed_when_the_recheck_still_proves_it():
    p2 = p2r.rechecker(_gate(), lambda **kw: _gate(), contracts=[GUIDE], todo_projects={"todo_9": APP})
    res, calls = _run(p2)
    assert len(calls) == 2 and res["repaired"] == [] and res["resolved"] is False
    assert res["residual"] == [] and len(res["p2_residual"]) == 1   # on the card once, via the gate catch


def test_spec_pipeline_v2_wires_f4_and_f5():
    src = (AGENT / "v2/orchestration/spec_pipeline_v2.py").read_text()
    assert "_p2r.step_c_rechecker(ct_result" in src and "p2=_p2)" in src
    assert "_p2r.recheck_unproven(_res" in src and "ct_result=_ct_result" in src


def test_pr_head_recheck_drops_an_unknown_row_the_pr_head_satisfies():
    er = {"resolved": False, "honest_note": "n", "residual": [
        {"contract_id": "funnel_structure_get", "party_key": "todo_8", "reason": "unverifiable",
         "unverifiable": True, "no_facts": True}]}
    diffs = {"todo_7": {"funnel.service.ts": "+get"}, "todo_8": {"stage.ts": "+ui"}}
    projs = {"todo_7": APP, "todo_8": APP}
    seen = {}

    def verify(**kw):
        seen.update(kw["todo_diffs"])
        return {"drift": []}
    out = p2r.recheck_unproven(er, verify, contracts=[STRUCT], todo_diffs=diffs, todo_projects=projs)
    assert out["residual"] == [] and out["resolved"] and out["honest_note"] == ""
    assert set(seen["todo_8"]) == {"funnel.service.ts", "stage.ts"}       # judged at PR level
    kept = p2r.recheck_unproven(er, lambda **kw: {"drift": er["residual"]}, contracts=[STRUCT], todo_diffs=diffs,
                                todo_projects=projs)
    assert kept is er


def test_party_scope_any_step_of_the_same_pr_satisfies(monkeypatch):
    """S-AKXQ8J replay: the structure call landed in a commit of a NON-party step of acmeapp#100."""
    from v2.contracts import party_scope as ps
    from v2.contracts.schema import Contract
    c = Contract.from_dict({**STRUCT, "producer": {"project_id": "p_v1", "todo_idx": 0, "todo_id": "t0"},
                            "consumers": [{"project_id": "p_app", "todo_idx": 6, "todo_id": "t6"},
                                          {"project_id": "p_app", "todo_idx": 7, "todo_id": "t7"}]})
    fact = SimpleNamespace(method="GET", url="/v1/funnels/{funnelId}/structure", file_path="funnel.service.ts", line_no=501)
    diffs = {"t6": {"a.ts": "+x"}, "t7": {"b.ts": "+y"}, "t3": {"funnel.service.ts": "+get"}, "t0": {"c.cs": "+z"}}
    projs = {"t6": APP, "t7": APP, "t3": APP, "t0": {"id": "p_v1"}}
    ex = lambda d, p: [fact] if "funnel.service.ts" in (d or {}) else []
    got = ps.sibling_cover(c, c.consumers[1], [], "GET", "/v1/funnels/{funnel_id}/structure", todo_diffs=diffs,
                           todo_projects=projs, extract=ex)
    assert got and got["sibling"] == "t3" and "funnel.service.ts:501" in got["evidence"]
    projs["t3"] = {"id": "p_other"}
    assert ps.sibling_cover(c, c.consumers[1], [], "GET", "/v1/funnels/{funnel_id}/structure", todo_diffs=diffs,
                            todo_projects=projs, extract=ex) is None
