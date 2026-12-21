"""plan-capture-fix + plan-haiku-first (2026-11-03).

Synthetic fixtures only (no customer code / answers). Runs the REAL
_plan_milestone with the chain walk, the LLM (run_unified_analysis), preread,
budget and the reanalysis detector mocked; the fake LLM "calls" submit_plan by
invoking the real StructuredTool the planner wired, exactly like the engine.

Pins:
  * reanalysis keeps the captured plan when it yields no structured plan;
  * every repair pass (reanalysis / PLAN_REPAIR / CONTRACT_STRICT) gets submit_plan;
  * the engine ends the loop on a successful submit_plan (no «OK» turn);
  * each Haiku failure mode escalates to the Sonnet chain (sticky per todo);
  * ineligible todos go straight to Sonnet;
  * flags off → legacy behaviour (no Haiku call, no tags, tool-less repairs).
"""
from __future__ import annotations

import asyncio
import json
import os
import types

os.environ.setdefault("DATABASE_URL", "postgresql://probe:***@127.0.0.1:1/probe")
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2.agents.planning import planner_tier as pt  # noqa: E402
from v2.agents.unified import UnifiedResult  # noqa: E402
from v2.orchestration import spec_pipeline as sp  # noqa: E402


@pytest.fixture(autouse=True)
def _legacy_tiers(monkeypatch):
    """This file pins the 11-03 behaviour: the 11-05 widening + DeepSeek retry
    tier OFF here (= exact legacy; they are pinned in test_plan_tiers_2026_11_05)."""
    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "0")


SONNET = ("bedrock/global.anthropic.claude-sonnet-5-5", "bedrock_anthropic_classic")
HAIKU = ("bedrock/global.anthropic.claude-haiku-5-5", "bedrock_anthropic_classic")


def _plan_args(paths, summary="You can now see the updated label on the page.", brief=None):
    return {
        "machine_plan": {
            "files_to_modify": [{"path": p, "reason": "update the label"} for p in paths],
            "files_to_create": [], "files_to_delete": [],
        },
        "executor_brief": brief if brief is not None else "".join(
            f"━━━ FILE: {p} ━━━\n--- CURRENT ---\nold\n+++ NEW ---\nnew\n" for p in paths),
        "customer_summary": summary,
    }


def _submit(kw, args):
    """What the engine does when the model calls submit_plan."""
    tools = kw.get("extra_tools") or []
    tool = next(t for t in tools if getattr(t, "name", "") == "submit_plan")
    return tool.invoke(args)


class _Rec:
    def __init__(self):
        self.calls = []   # (kind, model, kwargs, tags)
        self.walks = 0


def _harness(monkeypatch, *, llm, reanalysis=False, todo_desc="update the dashboard label text",
             todo_extra=None, env=None):
    """Patch everything around the REAL _plan_milestone. `llm(kw, model, rec)` is the
    fake model: returns a UnifiedResult (may call _submit(kw, ...))."""
    import v2.agents.unified as unified_mod
    import v2.brain as brain_mod
    import v2.gates as gates_mod
    import v2.orchestration.planner_preread as preread_mod
    import v2.planning_budget as pb
    from cost import context as cctx

    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    rec = _Rec()

    async def _fake_rua(**kw):
        mo = kw.get("model_override") or SONNET
        rec.calls.append((kw.get("context", "")[-60:], mo[0], dict(kw), cctx.get().tags))
        res = llm(kw, mo[0], rec)
        if asyncio.iscoroutine(res):
            res = await res
        return res

    async def _fake_walk(**kw):
        rec.walks += 1
        att = await kw["call_fn"](*SONNET)
        w = types.SimpleNamespace(ok=att.exception is None and att.payload is not None,
                                  error="" if att.exception is None else str(att.exception),
                                  tried=[SONNET[0]], last_attempt=att)
        return w

    async def _fake_preread(**_kw):
        return ""

    _re_state = {"n": 0}

    def _fake_detect(*_a, **_k):
        _re_state["n"] += 1
        if reanalysis and _re_state["n"] == 1:
            return True, "the column does not exist on the table", "self-contradiction"
        return False, "", ""

    monkeypatch.setattr(brain_mod, "run_with_chain", _fake_walk)
    monkeypatch.setattr(unified_mod, "run_unified_analysis", _fake_rua)
    monkeypatch.setattr(gates_mod, "detect_plan_needs_reanalysis", _fake_detect)
    monkeypatch.setattr(pb, "exhausted", lambda *a, **k: False)
    monkeypatch.setattr(pb, "persist", lambda *a, **k: None)
    monkeypatch.setattr(preread_mod, "build_source_preread_block", _fake_preread)
    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {})
    monkeypatch.setattr(pt, "haiku_model", lambda: HAIKU)

    async def _wa(*_a, **_k):
        pass

    session = {"id": "sess_probe", "phone": "+10000000000", "channel": "whatsapp",
               "chat_id": "chat_probe", "tenant_id": "tenant_probe", "data": {}}
    milestone = {"id": "ms_probe_0001", "project_id": "proj_probe",
                 "tenant_id": "tenant_probe", "plan": "", "data": {}}
    todo = {"id": "todo_probe_0001", "description": todo_desc,
            "data": {"analysis": "prior analysis text", **(todo_extra or {})}}
    project = {"id": "proj_probe", "name": "ProbeProject", "tenant_id": "tenant_probe"}

    def run():
        return asyncio.run(sp._plan_milestone(session=session, milestone=milestone, todo=todo,
                                              project=project, wa_send=_wa))
    return rec, run, session


def _ok(code_exposure=5, rounds=3, ok=True, analysis="OK"):
    return UnifiedResult(ok=ok, error="" if ok else "gate", analysis=analysis,
                         rounds=rounds, code_exposure=code_exposure)


def _tier_of(tags):
    return dict(tags or ()).get("planner_tier")


# ════════════════════════ (1) capture fix ═══════════════════════════════════
def test_reanalysis_keeps_captured_plan_when_pass_returns_string_plan(monkeypatch):
    """ms_ae90223e1 shape: first plan captured; validator says REANALYSIS; the
    reanalysis output carries machine_plan as a JSON STRING (no structured plan).
    The captured plan must be KEPT — no milestone failure, no fresh re-plan."""
    def llm(kw, model, rec):
        if "re-analysis pass" not in kw.get("context", ""):
            _submit(kw, _plan_args(["src/app/label.py"]))
            return _ok()
        assert any(getattr(t, "name", "") == "submit_plan" for t in kw.get("extra_tools") or []), \
            "the reanalysis pass must be offered submit_plan"
        return _ok(analysis='Here is the plan: {"machine_plan": "files_to_modify: src/x.py"}')

    rec, run, _ = _harness(monkeypatch, llm=llm, reanalysis=True,
                           env={})
    res = run()
    assert res["ok"] is True, res.get("error")
    assert "src/app/label.py" in res["plan_text"]
    assert rec.walks == 1


def test_keep_captured_plan_pure():
    good = json.dumps(_plan_args(["a.py"]))
    parse, detect = sp._parse_plan_json, sp._detect_planner_marker
    keep = lambda txt, ok=True: pt.keep_captured_plan(good, _ok(ok=ok, analysis=txt), parse, detect)  # noqa: E731
    assert keep("prose with machine_plan as a string") is True
    assert keep(json.dumps(_plan_args([]))) is True                         # empty
    assert keep(json.dumps(_plan_args(["b.py"], summary="BLOCKED: x"))) is True
    assert keep(json.dumps(_plan_args(["b.py"]))) is False                  # usable replacement
    assert keep(json.dumps(_plan_args(["b.py"])), ok=False) is True         # gate-rejected
    assert keep("NO_CHANGES_NEEDED: already there") is False
    assert keep(json.dumps(_plan_args([], summary="ASK_USER: which page?"))) is False
    # previous plan not valid → never keep (legacy adopt)
    assert pt.keep_captured_plan("prose", _ok(analysis="x"), parse, detect) is False


# ════════════════════════ no «OK» turn ══════════════════════════════════════
def _tr(name, result):
    return types.SimpleNamespace(name=name, result=result)


def test_engine_wires_end_on_submit_before_next_round():
    import inspect

    import v2.agents.unified as u
    src = inspect.getsource(u.QueryEngine.run)
    i = src.index("should_end_on_submit")
    j = src.index("break", i)
    assert src.index("tool_results = await self._execute_tools") < i
    # REGRESSION (live 2026-11-03 15:14): breaking with final_text == "" made
    # run_unified_analysis return ok=False "Analysis produced no output" and the
    # milestone failed with a perfectly captured plan. The ack MUST be set first.
    assert "final_text = _ptier.SUBMIT_ACK_TEXT" in src[i:j]
    assert pt.SUBMIT_ACK_TEXT.strip()
    # the success prefix the predicate keys on is what the real tool returns
    from v2.tool_schemas import build_submit_plan_tool
    cap: dict = {}
    t = build_submit_plan_tool(cap)
    if t is not None:
        out = t.invoke(_plan_args(["a.py"]))
        assert str(out).startswith(pt.SUBMIT_PLAN_OK_PREFIX)


# ════════════════════════ (2) Haiku first ═══════════════════════════════════
def test_haiku_accepted_plan(monkeypatch):
    def llm(kw, model, rec):
        _submit(kw, _plan_args(["src/app/label.py"]))
        return _ok()

    rec, run, _ = _harness(monkeypatch, llm=llm)
    res = run()
    assert res["ok"] is True
    assert rec.walks == 0, "an accepted Haiku plan must not run the Sonnet chain"
    assert [c[1] for c in rec.calls] == [HAIKU[0]]
    assert _tier_of(rec.calls[0][3]) == "haiku"


async def _slow(*_a, **_k):
    await asyncio.sleep(5)
    return _ok()


_FAILS = {
    "provider_error": lambda kw: (_ for _ in ()).throw(RuntimeError("bedrock 500")),
    "timeout": lambda kw: _slow(),
    "turn_cap": lambda kw: _ok(rounds=14, analysis=""),
    "no_submit_plan": lambda kw: _ok(rounds=3, analysis="prose plan " * 50),
    "gate_reject": lambda kw: _ok(rounds=3, ok=False, analysis="short"),
    "empty_plan": lambda kw: (_submit(kw, _plan_args([])), _ok())[1],
    "marker_blocked": lambda kw: (_submit(kw, _plan_args([], summary="BLOCKED: no source")), _ok())[1],
    "marker_no_changes_needed": lambda kw: (_submit(kw, _plan_args([], summary="NO_CHANGES_NEEDED: done")), _ok())[1],
    "marker_ask_user": lambda kw: (_submit(kw, _plan_args([], summary="ASK_USER: which page?")), _ok())[1],
    "plan_over_3_files": lambda kw: (_submit(kw, _plan_args(["a.py", "b.py", "c.py", "d.py"])), _ok())[1],
    "invalid_path": lambda kw: (_submit(kw, _plan_args(["src/*.py"])), _ok())[1],
    "invalid_plan": lambda kw: (_submit(kw, _plan_args(["a.py"], brief="  ")), _ok())[1],
    "missing_files": lambda kw: (_submit(kw, _plan_args(["src/ghost.py"])), _ok())[1],
}


def test_haiku_plan_needing_followup_pass_replans_fully_on_sonnet(monkeypatch):
    """validator/contract reject after a Haiku plan → the Haiku plan is abandoned
    and the WHOLE planning re-runs on Sonnet (never a Haiku plan + repair)."""
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        if model == HAIKU[0]:
            _submit(kw, _plan_args(["src/app/haiku.py"]))
        else:
            _submit(kw, _plan_args(["src/app/sonnet.py"]))
        return _ok()

    rec, run, _ = _harness(monkeypatch, llm=llm, reanalysis=True)
    res = run()
    assert res["ok"] is True, res.get("error")
    assert "src/app/sonnet.py" in res["plan_text"]
    assert rec.walks == 1
    assert dict(rec.calls[-1][3] or ()).get("escalation_reason") == "followup_reanalysis"
    assert not any(c[1] == HAIKU[0] and "re-analysis pass" in c[2].get("context", "") for c in rec.calls)


def test_haiku_late_reject_reruns_on_sonnet(monkeypatch):
    seen = []

    async def fake_pm(**kw):
        tier = kw.get("_planner_tier")
        seen.append(dict(tier))
        if tier["tier"] == "haiku":
            return {"ok": False, "error": "planner_emitted_empty_plan"}
        return {"ok": True, "plan_text": "sonnet plan"}

    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {})
    res = asyncio.run(pt.run_tiered(
        fake_pm, session={"id": "s", "data": {}}, milestone={"id": "ms_x", "data": {}},
        todo={"id": "t", "description": "update the label"}, project={}, wa_send=None))
    assert res["ok"] is True
    assert [s["tier"] for s in seen] == ["haiku", "sonnet_fallback"]
    assert seen[1]["escalation_reason"] == "late_reject"


def test_replan_in_same_session_is_a_retry_even_with_stale_milestone(monkeypatch):
    """A corrective / answerability re-plan passes the PRE-planning milestone
    dict; the session marker + fresh DB data still make it a Sonnet retry."""
    seen = []

    async def fake_pm(**kw):
        seen.append(dict(kw["_planner_tier"]))
        return {"ok": True}

    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {})
    sess = {"id": "s", "data": {}}
    kw = dict(session=sess, milestone={"id": "ms_y", "data": {}},
              todo={"id": "t_y", "description": "update the label"}, project={}, wa_send=None)
    asyncio.run(pt.run_tiered(fake_pm, **kw))
    asyncio.run(pt.run_tiered(fake_pm, **kw))
    assert seen[0]["tier"] == "haiku"
    assert seen[1] == {"tier": "sonnet_direct", "escalation_reason": "", "direct_reason": "retry"}
    # fresh DB data (an earlier attempt banked rounds) → retry on a NEW session
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {"planning_rounds_total": 9})
    seen.clear()
    asyncio.run(pt.run_tiered(fake_pm, **{**kw, "session": {"id": "s2", "data": {}}}))
    assert seen[0]["direct_reason"] == "retry"


def test_cost_tags_reach_costs_metadata(monkeypatch):
    from cost import attribution
    from cost import context as cctx
    tok = cctx.set_context(stage="planning", tags=pt.tags("sonnet_fallback", "turn_cap"))
    try:
        res = attribution.resolve({"spec_id": None, "session_id": None, "todo_id": None,
                                   "project_id": None, "tenant_id": "t", "stage": "planning"})
    finally:
        cctx.reset(tok)
    assert res["_meta"]["planner_tier"] == "sonnet_fallback"
    assert res["_meta"]["escalation_reason"] == "turn_cap"
    # no tags → metadata unchanged
    tok = cctx.set_context(stage="planning")
    try:
        res = attribution.resolve({"spec_id": None, "session_id": None, "todo_id": None,
                                   "project_id": None, "tenant_id": "t", "stage": "planning"})
    finally:
        cctx.reset(tok)
    assert "planner_tier" not in res["_meta"]


def test_kpi_query_shape():
    import datetime as dt

    from v2.agents.planning.planner_tier_kpi import kpi
    t0 = dt.datetime(2026, 11, 3, 14, 0)
    m = dt.timedelta(minutes=1)
    rows = [
        ("t1", "s1", t0, HAIKU[0], "haiku", "", "", 900, 10_000),
        ("t2", "s2", t0, HAIKU[0], "haiku", "", "", 800, 10_000),
        ("t2", "s2", t0 + m, SONNET[0], "sonnet_fallback", "turn_cap", "", 2000, 200_000),
        ("t3", "s3", t0, SONNET[0], "sonnet_direct", "", "migration_schema", 2500, 300_000),
        ("t3", "s3", t0 + 30 * m, SONNET[0], "sonnet_direct", "", "migration_schema", 2500, 300_000),
    ]

    class Cur:
        def __init__(self):
            self.q = None

        def execute(self, sql, args):
            self.q = sql

        def fetchall(self):
            return rows if "from costs" in self.q else [("s1",), ("s3",)]

    out = kpi(Cur(), "2026-11-03")
    assert out["haiku_todos"] == 2
    assert out["first_try_capture_rate"] == 0.5
    assert out["escalation_reasons"] == {"turn_cap": 1}
    assert out["direct_reasons"] == {"migration_schema": 1}
    assert out["attempts_per_todo"]["sonnet_direct"]["max"] == 2
    assert out["merged_steps"]["haiku_touched"] == 1 and out["merged_steps"]["sonnet_only"] == 1
