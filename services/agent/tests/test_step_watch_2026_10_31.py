"""2026-10-31 (Alex, ini_677e5dfb8a es84): a project step parked on a planner
question sat 'executing' 60+ min in silence. initiatives/step_watch.py:
the question is surfaced (or self-answered when it is a false 'file not
found' about a file an earlier step of the same spec created), and a step
with no progress for N minutes is resumed once, then escalated."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import step_watch as sw
from v2.epics import driver
from v2.epics import orchestrator as eo

T = "tenant_x"
INI = {"id": "ini_1", "name": "P"}
ES = {"id": 84, "epic_id": 29, "title": "توحيد شكل الاستجابة", "status": "dispatched",
      "spec_id": "spec_1", "initiative_id": "ini_1"}
FILES = ["Controllers/FunnelAiController.cs", "Program.cs", "Models/FunnelGenerationDtos.cs",
         "Services/AiFunnelGenerator.cs"]
Q_FALSE = ("لم أجد AiFunnelGenerator في مستودع خدمة الذكاء الاصطناعي. بحسب فهرس الكود هو في "
           "مستودع V1. هل تؤكد أن التعديل يجب أن يتم داخل مستودع V1؟")


def _run(c):
    return asyncio.run(c)


def _sess(question=Q_FALSE, state="spec_awaiting_planner_answer", todo_idx=1):
    return {"id": "sess-1", "phone": "epic:29:84", "chat_id": "epic:29:84", "state": state,
            "tenant_id": T,
            "data": {"pending_planner_question": {
                "question": question, "todo_idx": todo_idx, "milestone_id": "ms_2",
                "asked_at": "2026-10-31T11:35:03+00:00", "project_id": "proj_ai",
                "project_name": "AI Project", "spec_id": "spec_1"},
                "todo_pipeline_v2": {"todo_idx": todo_idx, "completed_todos": [
                    {"idx": 0, "ok": True, "milestones": [
                        {"ok": True, "project_id": "proj_ai", "files_changed": FILES,
                         "branch": "squadcode/x"}]},
                    {"idx": 1, "ok": False, "milestones": [
                        {"ok": False, "project_id": "proj_ai", "files_changed": ["Other.cs"]}]}]}}}


@pytest.fixture
def ev(monkeypatch):
    rows: list = []
    monkeypatch.setattr(sw, "_rows", lambda epic_id: [dict(r) for r in rows])
    monkeypatch.setattr(sw, "_record", lambda epic_id, key, **d: rows.append({"key": key, **d}))
    ops: list = []
    monkeypatch.setattr(sw, "ops_attention", lambda t, **k: ops.append(k))
    sent: list = []

    async def _notice(t, ini, en, ar):
        sent.append(ar)
        return 1
    monkeypatch.setattr(sw, "notice", _notice)
    resumed: list = []

    async def _resume(sess, text, orch):
        resumed.append(text)
        return "ok"
    monkeypatch.setattr(sw, "_resume_with", _resume)
    return {"rows": rows, "ops": ops, "sent": sent, "resumed": resumed}


# ── driver ──────────────────────────────────────────────────────────────

def test_planner_park_is_never_a_silent_wait():
    assert driver.driver_action("spec_awaiting_planner_answer") == "planner_ask"
    assert driver.driver_action("spec_awaiting_planner_answer", "completed") == "done"
    assert "spec_awaiting_planner_answer" not in driver.HUMAN_PARK_STATES
    assert driver.driver_action("spec_executing_parallel") == "wait"


# ── pure helpers ────────────────────────────────────────────────────────

def test_earlier_work_only_successful_earlier_steps_same_repo():
    w = sw.earlier_work(_sess(), "proj_ai", 1)
    assert w["files"] == FILES and w["branch"] == "squadcode/x"
    assert sw.earlier_work(_sess(), "proj_v1", 1)["files"] == []
    assert sw.earlier_work(_sess(), "proj_ai", 0)["files"] == []


def test_named_files_matches_stem_but_not_generic_words():
    assert sw.named_files(Q_FALSE, FILES) == ["Services/AiFunnelGenerator.cs"]
    assert sw.named_files("where is Program?", FILES) == ["Program.cs"]
    assert sw.named_files("which request shape do you want?", FILES) == []
    assert sw.named_files("XAiFunnelGeneratorY", FILES) == []


def test_self_answer_note_grounds_without_deciding():
    note = sw.self_answer_note(Q_FALSE, sw.earlier_work(_sess(), "proj_ai", 1), "AI Project")
    assert "not from the customer" in note and "Services/AiFunnelGenerator.cs" in note
    assert "squadcode/x" in note and "approved plan" in note
    assert sw.self_answer_note("what fields?", {"files": FILES}, "AI") == ""


@pytest.mark.parametrize("kw,want", [
    (dict(sess_state="spec_executing_parallel", age_min=10, live_job=False, attempts=0, escalated=False), "none"),
    (dict(sess_state="spec_executing_parallel", age_min=20, live_job=True, attempts=0, escalated=False), "none"),
    (dict(sess_state="spec_executing_parallel", age_min=20, live_job=False, attempts=0, escalated=False), "resume"),
    (dict(sess_state="spec_executing_parallel", age_min=20, live_job=False, attempts=1, escalated=False), "escalate"),
    (dict(sess_state="spec_executing_parallel", age_min=20, live_job=False, attempts=1, escalated=True), "none"),
    (dict(sess_state="spec_awaiting_planner_answer", age_min=90, live_job=False, attempts=0, escalated=False), "none"),
    (dict(sess_state="awaiting_approval", age_min=90, live_job=False, attempts=0, escalated=False), "none"),
    (dict(sess_state="", age_min=90, live_job=False, attempts=0, escalated=False), "escalate"),
])
def test_stall_decision(kw, want):
    assert sw.stall_decision(limit=15, **kw) == want


# ── planner park ────────────────────────────────────────────────────────

def test_false_question_is_answered_by_squad_once(ev):
    out = _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))
    assert out["action"] == "planner_self_answered"
    assert len(ev["resumed"]) == 1 and "AiFunnelGenerator" in ev["resumed"][0]
    assert ev["ops"] and ev["ops"][0]["level"] == "info"
    # the same park seen by the next tick: nothing more
    assert _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))["action"] == "planner_wait"
    # the planner asks AGAIN on the same milestone (new asked_at) → a person decides
    s2 = _sess()
    s2["data"]["pending_planner_question"]["asked_at"] = "2026-10-31T11:50:00+00:00"
    asked = []

    async def _ask(**k):
        asked.append(k)
        return 501
    import initiatives.approvals as ap
    ap_orig = ap.ask_open_question
    ap.ask_open_question = _ask
    try:
        assert _run(sw.on_planner_park(T, INI, ES, s2, orch=None))["action"] == "planner_asked"
    finally:
        ap.ask_open_question = ap_orig
    assert len(ev["resumed"]) == 1 and asked[0]["subject_key"] == "84"


def test_real_question_goes_to_the_A_and_the_answer_resumes_the_same_session(ev, monkeypatch):
    import initiatives.approvals as ap
    import initiatives.store as st
    asked = []

    async def _ask(**k):
        asked.append(k)
        return 777
    monkeypatch.setattr(ap, "ask_open_question", _ask)
    sess = _sess(question="Which response shape do you want for errors: 400 or 422?")
    out = _run(sw.on_planner_park(T, INI, ES, sess, orch=None))
    assert out == {"action": "planner_asked", "decision_id": 777}
    a = asked[0]
    assert a["subject_kind"] == "epic_spec" and a["subject_key"] == "84"
    assert "400 or 422" in a["question_ar"] and "«" in a["question_ar"]
    pp = a["snapshot_extra"]["planner_park"]
    # ticks before the answer: no second card, no resume
    assert _run(sw.on_planner_park(T, INI, ES, sess, orch=None))["action"] == "planner_wait"
    assert len(asked) == 1 and ev["resumed"] == []
    # the A answers (execution.on_answer → step_watch.planner_answer)
    monkeypatch.setattr(st, "_load", lambda v: v)
    q = {"id": 777, "raci_snapshot": {"planner_park": pp}, "subject_kind": "epic_spec",
         "subject_key": "84"}
    assert sw.planner_answer(T, "ini_1", q, "422") == {"planner_answer_epic_spec": 84}
    assert sw.planner_answer(T, "ini_1", {"id": 1, "raci_snapshot": {}}, "x") == {}
    out = _run(sw.on_planner_park(T, INI, ES, sess, orch=None))
    assert out["action"] == "planner_answered" and ev["resumed"] == ["422"]
    assert _run(sw.on_planner_park(T, INI, ES, sess, orch=None))["action"] == "planner_wait"


def test_on_answer_routes_planner_answers_first(monkeypatch):
    from initiatives import execution
    seen = []
    monkeypatch.setattr(sw, "planner_answer", lambda *a: seen.append(a) or {"planner_answer_epic_spec": 84})
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    out = execution.on_answer(tenant_id=T, initiative_id="ini_1",
                              question={"id": 9, "subject_kind": "epic_spec", "subject_key": "84"},
                              answer="422", user_id="u")
    assert out == {"planner_answer_epic_spec": 84} and seen


# ── stall ───────────────────────────────────────────────────────────────

@pytest.fixture
def stall(monkeypatch, ev):
    import db
    import v2.spec as vspec
    from v2.orchestration import spec_pipeline_v2 as p2
    now = datetime(2026, 10, 31, 12, 35, tzinfo=timezone.utc)
    st = {"last": now - timedelta(minutes=60), "live": False, "kicked": [],
          "spec": {"id": "spec_1", "state": "executing", "session_id": "sess-1"}}
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"last_ts": st["last"], "live_job": st["live"]})
    monkeypatch.setattr(vspec, "get_spec", lambda sid: st["spec"])
    monkeypatch.setattr(p2, "_safe_kickoff_task", lambda **k: st["kicked"].append(k))
    st["now"] = now
    return st


def test_stalled_step_is_resumed_once_then_escalated(stall, ev):
    sess = _sess(state="spec_executing_parallel")
    out = _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))
    assert out == {"action": "stall_resumed", "todo_idx": 1}
    assert stall["kicked"][0]["idx"] == 1 and stall["kicked"][0]["sid"] == "sess-1"
    assert ev["ops"][-1]["fp"] == "step_stall:spec_1" and "11:35" in ev["sent"][-1]
    assert "رجّعت شغّلتها" in ev["sent"][-1]
    # stalls again → escalate once, no second automatic resume
    out = _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))
    assert out["action"] == "stall_escalated" and len(stall["kicked"]) == 1
    assert ev["ops"][-1]["level"] == "error" and "فريق Squad" in ev["sent"][-1]
    assert _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))["action"] == "wait"
    assert len(ev["sent"]) == 2


def test_no_action_while_progressing_or_a_job_is_live_or_terminal(stall, ev):
    sess = _sess(state="spec_executing_parallel")
    stall["last"] = stall["now"] - timedelta(minutes=5)
    assert _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))["action"] == "wait"
    stall["last"] = stall["now"] - timedelta(minutes=60)
    stall["live"] = True
    assert _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))["action"] == "wait"
    stall["live"] = False
    stall["spec"] = {"id": "spec_1", "state": "completed"}
    assert _run(sw.check_stall(T, INI, ES, sess, "spec_1", None, now=stall["now"]))["action"] == "wait"
    assert stall["kicked"] == [] and ev["sent"] == []


# ── orchestrator routing ────────────────────────────────────────────────

@pytest.fixture
def adv(monkeypatch):
    import initiatives.store as st
    import v2.spec as vspec
    from initiatives import gate_guard
    from v2.orchestration import session_manager as sm
    s = {"sess": None, "spec_state": "executing", "calls": []}
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda epic_id, *_a: [])
    monkeypatch.setattr(sm, "get_active_session", lambda phone, t=None: s["sess"])
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"state": s["spec_state"]})
    monkeypatch.setattr(eo, "_update_spec", lambda i, **f: s["calls"].append(("upd", i, f)))
    monkeypatch.setattr(st, "get", lambda t, i: dict(INI))

    async def _park(t, ini, es, sess, orch):
        s["calls"].append(("park", es["id"]))
        return {"action": "planner_asked"}

    async def _stall(t, ini, es, sess, spec_id, orch):
        s["calls"].append(("stall", spec_id))
        return {"action": "stall_resumed"}
    monkeypatch.setattr(sw, "on_planner_park", _park)
    monkeypatch.setattr(sw, "check_stall", _stall)
    return s


def test_advance_routes_planner_park_and_stall_for_project_steps_only(adv):
    adv["sess"] = {"id": "sess-1", "state": "spec_awaiting_planner_answer", "data": {}}
    out = _run(eo.advance_epic_spec(dict(ES), tenant_id=T, workspace_id="", orch=None))
    assert out["action"] == "planner_asked" and ("park", 84) in adv["calls"]
    assert not [c for c in adv["calls"] if c[0] == "upd" and c[2].get("status") == "blocked"]
    adv["sess"] = {"id": "sess-1", "state": "spec_executing_parallel", "data": {}}
    out = _run(eo.advance_epic_spec(dict(ES), tenant_id=T, workspace_id="", orch=None))
    assert out["action"] == "stall_resumed" and ("stall", "spec_1") in adv["calls"]
    # a classic epic (no project) keeps its old behaviour
    adv["calls"].clear()
    classic = {k: v for k, v in ES.items() if k != "initiative_id"}
    out = _run(eo.advance_epic_spec(classic, tenant_id=T, workspace_id="", orch=None))
    assert out["action"] == "wait" and adv["calls"] == []
