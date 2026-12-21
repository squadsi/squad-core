"""Regression: spec_982def7f6bd94e14 (Example Slack 2026-10-29, session c164936f).

Alex asked for a course-content table in the OLD panel. Spec v1 (draft, never
built) planned a NEW all-courses report + a home-page table. He revised the
location ("on the course page"); the revise regenerated the todos as DIFFS
AGAINST THE UNBUILT DRAFT: «تعديل التقرير المقترح … (بدل إعادة جميع الدورات)»
and «نقل مكان الجدول من الصفحة الرئيسية…». Both steps then ran in PARALLEL
(locked contract edge dropped), both planners hunted for artefacts that never
existed and BOTH asked within 40 s ("which proposed report?", "which table do
you want to MOVE?"), each followed by a "⏸ waiting" banner — and the second
park overwrote the first, so step 1's question could never be answered.

Pinned here:
  a. phantom premises in briefs are detected (original request + revise are
     the only truth), the revise path re-generates once and annotates the rest;
     briefs for an endpoint this request must CREATE say so;
  b. a consumer of an endpoint its sibling must CREATE waits for it (DAG edge);
  c. one planner question on screen per conversation (others queue behind, no
     message, no banner); the answer shows the next one; a step with an open
     question is never re-run by the advance;
  d. planner input carries the "ask only in terms of the original request" rule.
"""
from __future__ import annotations

import contextlib
import copy
import inspect
import json

import pytest

from v2.orchestration import planner_park as pp
from v2.orchestration import premise_guard as pg
from v2.states import SPEC_AWAITING_PLANNER_ANSWER

ORIG = ("في البانل القديمة نحتاج إلى إضافة جدول في الصفحة الرئيسية لكل دورة يعرض جميع تفاصيل "
        "محتويات وأنشطة الدورة بشكل كامل، بحيث يتضمن:\n1. إجمالي عدد فيديوهات الدورة مع عرض مدة "
        "كامل الفيديوهات\n2. إجمالي عدد الأنشطة مع توضيح نوع كل نشاط\n3. إجمالي عدد المرفقات مع "
        "توضيح نوع كل مرفق (pdf,word,excel...)")
REVISE = 'نعم ولكن موقع هذا الجدول يكون في صفحة الدورة، الصفحة التي يظهر فيها "الملفات المستخدمة" و "بحث عن مستخدم"'
TODO0 = {"description": "تعديل التقرير المقترح في وحدة التقارير بحيث يعيد تفاصيل دورة واحدة يتم تحديدها "
                        "بمعرّف الدورة (بدل إعادة جميع الدورات دفعة واحدة)، لأن الجدول سيُعرض الآن داخل صفحة الدورة."}
TODO1 = {"description": "نقل مكان الجدول من الصفحة الرئيسية إلى صفحة الدورة، وهي الصفحة التي تظهر فيها "
                        "\"الملفات المستخدمة\". يجلب الجدول بياناته الفعلية من التقرير الجديد."}
Q274 = ("ما هو مسار التقرير الجديد (الرابط) وشكل البيانات التي يعيدها، وأي جدول بالتحديد في الصفحة "
        "الرئيسية تريد نقله؟")


# ── a. premise detection / annotation ─────────────────────────────────────

def test_real_incident_briefs_are_flagged():
    v = pg.find_phantom_premises([TODO0, TODO1], ORIG + "\n" + REVISE)
    assert [x["idx"] for x in v] == [0, 1]
    assert "المقترح" in v[0]["phrase"] and "نقل" in v[1]["phrase"]


def test_grounded_briefs_and_customer_words_are_not_flagged():
    ok = [{"description": "إضافة تقرير جديد في ReportsController يعيد محتوى دورة واحدة بمعرّفها"},
          {"description": "Create a report endpoint returning one course's content summary"}]
    assert pg.find_phantom_premises(ok, ORIG + REVISE) == []
    # the customer HIMSELF asked to move it → legitimate
    assert pg.find_phantom_premises([TODO1], "انقل الجدول إلى صفحة الدورة") == []
    assert pg.find_phantom_premises([{"description": "move the table to the course page"}],
                                    "please move the table") == []


def test_question_inventing_move_is_detected():
    assert pg.question_invents_premise(Q274, ORIG + REVISE)
    assert not pg.question_invents_premise("ما هي أنواع الأنشطة التي تريد عرضها؟", ORIG + REVISE)


def test_corrective_directive_names_phrases_and_rule():
    d = pg.corrective_directive(pg.find_phantom_premises([TODO0, TODO1], ORIG + REVISE))
    assert "التقرير المقترح" in d and "NEVER built" in d and "CREATE" in d


def _contract(producer_creates):
    c = {"id": "course_content_summary", "type": "http_api", "status": "locked",
         "endpoint": {"method": "GET", "path": "/api/Reports/course-content-summary/{courseId}"},
         "producer": {"todo_idx": 0}, "consumers": [{"todo_idx": 1}]}
    if producer_creates is not None:
        c["producer_creates"] = producer_creates
    return c


def test_annotate_new_endpoint_producer_and_consumer():
    todos = [copy.deepcopy(TODO0), copy.deepcopy(TODO1)]
    n = pg.annotate_creates(todos, [_contract(True)])
    assert n == 2
    assert "تُنشئه من الصفر" in todos[0]["description"]
    assert "تُنشئه الخطوة 1" in todos[1]["description"] and "course-content-summary" in todos[1]["description"]
    assert pg.annotate_creates(todos, [_contract(True)]) == 0, "idempotent"


def test_annotate_never_touches_existing_or_unknown_endpoints():
    for flag in (False, None):
        todos = [copy.deepcopy(TODO0), copy.deepcopy(TODO1)]
        assert pg.annotate_creates(todos, [_contract(flag)]) == 0
        assert todos[0]["description"] == TODO0["description"]


def test_annotate_phantom_violations_english():
    todos = [{"description": "Modify the proposed report to return one course"}]
    v = pg.find_phantom_premises(todos, "add a course table")
    assert v and pg.annotate_creates(todos, None, v) == 1
    assert "CREATES it" in todos[0]["description"]


def test_revise_draft_context_says_never_built():
    from v2.orchestration import revise_guard as rg
    ctx = rg.build_draft_context([{"description": "add report", "project_ids": ["p"]}], {"p": "Backend v1"})
    assert "DELTA" in ctx and "NEVER built" in ctx


def test_revise_path_rechecks_before_superseding():
    from v2.orchestration import spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._regenerate_spec_with_feedback)
    assert "_pg.find_phantom_premises(" in src and "_pg.corrective_directive(" in src
    assert "_pg.annotate_creates(" in src
    assert src.index("find_phantom_premises") < src.index('state="revising"')


def test_spec_gen_stamps_producer_creates_and_persist_annotates():
    from v2 import spec as vspec
    from v2.agents import spec_generator as sg
    assert 'sibling_creates = c["producer_creates"] = bool(_why_new)' in inspect.getsource(sg._ground_contracts)
    assert "annotate_creates(todos or [], contracts or [])" in inspect.getsource(vspec.persist_spec_bundle)


# ── b. dependency ordering ────────────────────────────────────────────────

def _todos2():
    return [{"description": "x", "project_ids": ["b"],
             "data": {"title": "backend report", "touches_files_glob": ["api/**"]}},
            {"description": "y", "project_ids": ["p"],
             "data": {"title": "panel table", "touches_files_glob": ["web/**"]}}]


def test_consumer_of_new_endpoint_waits_for_producer():
    from v2.dag_builder import compute_layers
    dag = compute_layers(_todos2(), contracts=[_contract(True)], parallelize_locked=True)
    assert [sorted(L.node_ids) for L in dag.layers] == [[0], [1]]


def test_locked_contract_on_existing_endpoint_still_parallel():
    from v2.dag_builder import compute_layers
    dag = compute_layers(_todos2(), contracts=[_contract(None)], parallelize_locked=True)
    assert [sorted(L.node_ids) for L in dag.layers] == [[0, 1]]


# ── c. one question at a time ─────────────────────────────────────────────

class _Store:
    def __init__(self, sid):
        self.sid = sid
        self.data: dict = {}


class _Cur:
    def __init__(self, store):
        self.s = store
        self._row = None

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        if q.startswith("SELECT data FROM v2_sessions"):
            self._row = {"data": copy.deepcopy(self.s.data)}
        elif q.startswith("UPDATE v2_sessions SET data"):
            self.s.data.update(json.loads(params[0]))
        else:
            self._row = None

    def fetchone(self):
        return self._row


@pytest.fixture()
def store(monkeypatch):
    import db as _db
    import v2.orchestration.session_manager as sm
    st = _Store("c164936f-1b4d-4564-924a-318f9284c14a")
    st.state = "spec_executing_parallel"

    @contextlib.contextmanager
    def _cur():
        yield _Cur(st)

    def _upd(sid, **kw):
        if "state" in kw:
            st.state = kw["state"]
        st.data.update(kw.get("data") or {})

    monkeypatch.setattr(_db, "get_cursor", _cur, raising=False)
    monkeypatch.setattr(sm, "update", _upd, raising=False)
    return st


def _sess(st):
    return {"id": st.sid, "phone": "usr_x", "state": "spec_executing_parallel",
            "channel": "slack", "chat_id": "C0B", "data": {"spec_id": "spec_982def7f6bd94e14"}}


async def _ask(st, sent, idx, mid, pname, q):
    async def _send(wa, phone, text, ch, chat):
        sent.append(text)

    return await pp.park_and_ask(
        session=_sess(st), spec_id="spec_982def7f6bd94e14", todo={"id": f"todo_{idx}"},
        todo_idx=idx, total=2, milestone={"id": mid, "project_id": "p"}, project_name=pname,
        question=q, wa_send=None, safe_send=_send)


@pytest.mark.asyncio()
async def test_second_question_queues_silently_and_answer_shows_it(store, monkeypatch):
    import v2.orchestration.spec_orchestrator as so
    import v2.orchestration.spec_pipeline_v2 as sp2
    import v2.spec as vspec
    sent: list = []
    assert await _ask(store, sent, 0, "ms_backend", "Backend v1", "Q-backend") is True
    assert await _ask(store, sent, 1, "ms_panel", "Admin Panel", "Q-panel") is True
    assert len(sent) == 1 and "Q-backend" in sent[0], "only ONE question on screen"
    assert store.state == SPEC_AWAITING_PLANNER_ANSWER
    assert store.data[pp.PENDING_KEY]["milestone_id"] == "ms_backend", "first question NOT overwritten"
    assert [q["milestone_id"] for q in store.data[pp.QUEUE_KEY]] == ["ms_panel"]
    assert pp.todo_waiting_on_customer(store.sid, 1) and pp.todo_waiting_on_customer(store.sid, 0)

    kicks: list = []
    monkeypatch.setattr(sp2, "_safe_kickoff_task", lambda **kw: kicks.append(kw), raising=False)
    monkeypatch.setattr(vspec, "get_spec", lambda s: {"id": s, "user_message": ORIG}, raising=False)
    import v2.orchestration.session_manager as sm
    monkeypatch.setattr(sm, "get_session_by_id", lambda s: _sess(store), raising=False)
    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)

    async def _wa(*a, **k):
        return None

    orch = so.SpecOrchestrator(_wa)
    sess = {**_sess(store), "state": SPEC_AWAITING_PLANNER_ANSWER, "data": copy.deepcopy(store.data)}
    out = pp.handle_planner_answer(orch, sess, "أنشئ تقرير محتويات الدورة", "slack", "C0B")
    out = await out
    assert "re-planning *Backend v1*" in out and "Q-panel" in out, "ack + the NEXT question, one message"
    assert store.state == SPEC_AWAITING_PLANNER_ANSWER, "still parked on the next question"
    assert store.data[pp.PENDING_KEY]["milestone_id"] == "ms_panel"
    assert store.data[pp.QUEUE_KEY] == []
    assert [k["idx"] for k in kicks] == [0], "the answered step resumes"
    assert not pp.todo_waiting_on_customer(store.sid, 0)
    assert pp.todo_waiting_on_customer(store.sid, 1)


@pytest.mark.asyncio()
async def test_last_answer_restores_work_state(store, monkeypatch):
    import v2.orchestration.session_manager as sm
    import v2.orchestration.spec_orchestrator as so
    import v2.orchestration.spec_pipeline_v2 as sp2
    import v2.spec as vspec
    sent: list = []
    await _ask(store, sent, 1, "ms_panel", "Admin Panel", "Q-panel")
    monkeypatch.setattr(sp2, "_safe_kickoff_task", lambda **kw: None, raising=False)
    monkeypatch.setattr(vspec, "get_spec", lambda s: {"id": s}, raising=False)
    monkeypatch.setattr(sm, "get_session_by_id", lambda s: _sess(store), raising=False)
    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)

    async def _wa(*a, **k):
        return None

    sess = {**_sess(store), "state": SPEC_AWAITING_PLANNER_ANSWER, "data": copy.deepcopy(store.data)}
    out = await pp.handle_planner_answer(so.SpecOrchestrator(_wa), sess, "نعم", "slack", "C0B")
    assert "❓" not in out
    assert store.state == "spec_executing_parallel" and store.data[pp.PENDING_KEY] is None


def test_same_step_re_ask_replaces_its_own_question(store):
    import asyncio
    sent: list = []
    asyncio.run(_ask(store, sent, 1, "ms_panel", "Admin Panel", "Q1"))
    asyncio.run(_ask(store, sent, 1, "ms_panel", "Admin Panel", "Q2"))
    assert len(sent) == 2 and store.data[pp.PENDING_KEY]["question"] == "Q2"
    assert store.data.get(pp.QUEUE_KEY) == []


def test_parked_step_gets_no_extra_banner_and_empty_send_is_dropped():
    import asyncio

    import v2.orchestration.spec_pipeline_v2 as sp2
    msg = sp2._format_todo_preview_message(
        {"description": "x"}, {"ok": False, "milestones": [{"awaiting_user_input": True}]}, 1, 2)
    assert msg == ""
    calls: list = []

    async def _wa(*a):
        calls.append(a)

    assert asyncio.run(sp2._safe_send(_wa, "p", "  ", "slack", "C")) is None and calls == []


@pytest.mark.asyncio()
async def test_kickoff_skips_a_step_whose_question_is_open(monkeypatch):
    import v2.orchestration.spec_pipeline_v2 as sp2
    from job_queue import durable_hooks as dqh
    monkeypatch.setattr(sp2._pp, "todo_waiting_on_customer", lambda sid, idx: idx == 1)
    routed: list = []
    monkeypatch.setattr(dqh, "route_todo", lambda *a, **k: routed.append(a) or True)
    await sp2._kickoff_todo_v2(session={"id": "s1"}, spec={"id": "sp"}, idx=1, feedback="", wa_send=None)
    assert routed == []
    await sp2._kickoff_todo_v2(session={"id": "s1"}, spec={"id": "sp"}, idx=0, feedback="", wa_send=None)
    assert len(routed) == 1


# ── d. questions phrased against the original request ─────────────────────

def test_planner_input_carries_question_rules():
    import v2.orchestration.spec_pipeline_v2 as sp2
    out = pg.with_question_rules("build it")
    assert out.startswith("build it\n\n## Questions to the customer") and "CREATE" in out
    assert pg.with_question_rules("") == ""
    src = inspect.getsource(sp2._run_one_todo_one_project_v2)
    assert "_pg_rules(_pp.with_prior_context(" in src
