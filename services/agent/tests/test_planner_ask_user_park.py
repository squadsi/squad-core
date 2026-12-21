"""Regression: a planner ASK_USER question PARKS the todo and the customer's
answer is routed back into THAT todo (2026-09-04 spec_89e4290 / 2026-09-05
spec_66215abe, Example Slack).

Live trace (both days, identical shape):
  11:07:53  [planner] empty plan + anchored ASK_USER → "❓ … needs clarification"
  11:07:53  [pipeline-v2] DAG-parallel todo 2/2 attempt 1/3 failed — retrying
  11:09:56  [planner] corrective retry: fed prior plan failure into planner context
  11:10:56  customer's answer → routing.active_session state=spec_executing_parallel
            → "🚧 Still working. Send ❌ Cancel if you want to stop it."
  11:15:24  ▶ EXEC todo 2/2 on the plan the planner GUESSED on attempt 3

Contract pinned here:
  1. a milestone result carrying `awaiting_user_input` is a PARK for both retry
     loops (same treatment as `awaiting_approval`) — never a retry;
  2. the session sits in `spec_awaiting_planner_answer`: routed by the spec
     orchestrator, NOT a work state, NOT an auto-approvable gate, known to the
     recovery sweep and the stuck invariant;
  3. the next inbound message is the ANSWER: persisted on the milestone, session
     restored to its work state, the SAME todo re-kicked; only an explicit cancel
     cancels ("no" is a valid answer);
  4. the re-plan sees the answer (planner prompt block);
  5. the customer-facing question is no longer cut at 500 chars;
  6. the planner CONTRACTS block resolves the todo index from the real row
     shapes (`todos.order_idx`) — it was None on every call before;
  7. a busy-state "❌ Cancel" (what the bot itself tells people to type) cancels.
"""
from __future__ import annotations

import contextlib
import inspect

import pytest

from v2.orchestration import planner_park as pp
from v2.states import SPEC_AWAITING_PLANNER_ANSWER

# ── 1. park detection ──────────────────────────────────────────────────

def test_parked_kind_recognises_planner_question_and_approval():
    assert pp.parked_kind({"milestones": [{"awaiting_user_input": True}]}) == "planner answer"
    assert pp.parked_kind({"milestones": [{"awaiting_approval": True}]}) == "approval"
    assert pp.parked_kind({"milestones": [{"ok": False, "error": "planner_needs_clarification: x"}]}) == ""
    assert pp.parked_kind({"milestones": [{"awaiting_user_input": False}]}) == ""
    assert pp.parked_kind(None) == ""


def test_both_retry_loops_use_parked_kind_and_halt_gate_uses_halt_states():
    """Source-level pin: the DAG-parallel loop, the serial after-todo handler
    and the layer-boundary halt gate all go through planner_park, so a planner
    question can never again be auto-retried as a failed attempt."""
    from v2.orchestration import spec_pipeline_v2 as sp2
    dag = inspect.getsource(sp2._run_one_todo_parallel_v2)
    serial = inspect.getsource(sp2._after_todo_pipeline_result_v2)
    driver = inspect.getsource(sp2._run_dag_parallel_v2)
    assert "_pp.parked_kind(result)" in dag
    assert "_pp.parked_kind(todo_result)" in serial
    assert "_pp.HALT_STATES" in driver
    assert "_pp.parked_session_state(sid)" in driver, "must not finalize while parked after the last layer"
    assert 'get("awaiting_approval")' not in dag, "approval-only check must be gone"
    one_project = inspect.getsource(sp2._run_one_todo_one_project_v2)
    assert "_pp.park_and_ask(" in one_project
    assert "_pp.with_prior_context(" in one_project


def test_halt_states_cover_every_park():
    assert {"awaiting_approval", "paused", SPEC_AWAITING_PLANNER_ANSWER} <= pp.HALT_STATES


# ── 2. state registration ──────────────────────────────────────────────

def test_state_registered_everywhere_it_must_be():
    import v2.orchestration.spec_orchestrator as so
    from v2 import recovery_agent as ra
    from v2 import stuck_invariant as si

    assert SPEC_AWAITING_PLANNER_ANSWER in so.SPEC_FLOW_STATES, "must route to the spec orchestrator"
    assert SPEC_AWAITING_PLANNER_ANSWER not in so.SpecOrchestrator._WORK_STATES, (
        "a parked question is interactive — replies must be processed, not 'busy'-rejected")
    assert SPEC_AWAITING_PLANNER_ANSWER not in so.PARKED_GATE_STATES, (
        "never in the auto-approvable gate set: nobody may synthesize a customer's answer")
    assert ra.STALE_TIMEOUTS.get(SPEC_AWAITING_PLANNER_ANSWER) == 21600
    assert SPEC_AWAITING_PLANNER_ANSWER in ra._PARKED_GATE_STATES, "sweep prompts, never kills"
    assert SPEC_AWAITING_PLANNER_ANSWER in si._PARKED_STATES


def test_route_session_dispatches_parked_state_before_work_state_check():
    import v2.orchestration.spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._route_session)
    i_park = src.index("_pp.SPEC_AWAITING_PLANNER_ANSWER")
    i_work = src.index("if state in self._WORK_STATES")
    assert i_park < i_work


# ── 3. answer routing ──────────────────────────────────────────────────

class _FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))

    def fetchone(self):
        return None


def _install_db_stub(monkeypatch, log):
    import db as _db

    @contextlib.contextmanager
    def _cur():
        yield _FakeCursor(log)

    monkeypatch.setattr(_db, "get_cursor", _cur, raising=False)


def _parked_session(sid: str) -> dict:
    return {
        "id": sid, "phone": "+905348707240", "state": SPEC_AWAITING_PLANNER_ANSWER,
        "channel": "slack", "chat_id": "C1",
        "data": {
            "spec_id": "spec_66215abeaf774666",
            pp.PENDING_KEY: {
                "spec_id": "spec_66215abeaf774666", "milestone_id": "ms_60f5334be",
                "todo_id": "todo_2", "todo_idx": 1, "project_id": "proj_ce367410ff14",
                "project_name": "New Panel", "question": "Do the admin endpoints exist?",
                "prev_state": "spec_executing_parallel",
            },
        },
    }


@pytest.mark.asyncio()
async def test_answer_persists_restores_state_and_rekicks_same_todo(monkeypatch):
    import v2.orchestration.session_manager as sm
    import v2.orchestration.spec_orchestrator as so
    import v2.orchestration.spec_pipeline_v2 as sp2
    import v2.spec as vspec

    sid = "bcbc4f11-ff00-4000-0000-000000000000"
    session = _parked_session(sid)
    sql_log: list = []
    _install_db_stub(monkeypatch, sql_log)
    updates: list = []
    monkeypatch.setattr(sm, "update", lambda s, **kw: updates.append((s, kw)), raising=False)
    monkeypatch.setattr(sm, "get_session_by_id",
                        lambda s: {**session, "state": "spec_executing_parallel"}, raising=False)
    monkeypatch.setattr(vspec, "get_spec", lambda s: {"id": s, "user_message": "x"}, raising=False)
    kicks: list = []
    monkeypatch.setattr(sp2, "_safe_kickoff_task", lambda **kw: kicks.append(kw), raising=False)
    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)

    sent: list = []

    async def _wa_send(*a, **k):
        sent.append(a)

    orch = so.SpecOrchestrator(_wa_send)
    cancelled = {"n": 0}
    monkeypatch.setattr(orch, "_cancel_execution", lambda s: cancelled.__setitem__("n", cancelled["n"] + 1))

    answer = "هذه البيانات سيتم اضافتها في قاعدة البيانات مادخلك فيها"
    out = await orch._route_session(
        session, answer, tenant_id="t", workspace_id="w", channel="slack", chat_id="C1")

    assert "Still working" not in (out or "")
    assert cancelled["n"] == 0, "an answer is not a cancel"
    # answer persisted on the milestone, park marker cleared
    ms_updates = [(sql, p) for sql, p in sql_log if "UPDATE milestones" in sql]
    assert ms_updates and ms_updates[0][1][1] == "ms_60f5334be"
    assert '"ask_user_answer"' in ms_updates[0][1][0] and answer in ms_updates[0][1][0]
    assert '"awaiting_user_input": false' in ms_updates[0][1][0]
    # session restored to its work state, pending question cleared
    assert updates and updates[-1][0] == sid
    assert updates[-1][1]["state"] == "spec_executing_parallel"
    assert updates[-1][1]["data"][pp.PENDING_KEY] is None
    # the SAME todo re-kicked
    assert len(kicks) == 1 and kicks[0]["idx"] == 1 and kicks[0]["sid"] == sid
    assert kicks[0]["spec"]["id"] == "spec_66215abeaf774666"
    assert "todo 2" in out and "New Panel" in out


@pytest.mark.asyncio()
@pytest.mark.parametrize("text", ["❌", "❌ Cancel", ":x: cancel".replace(":x:", "❌"), "cancel", "إلغاء", "stop"])
async def test_explicit_cancel_while_parked_cancels(monkeypatch, text):
    import v2.orchestration.session_manager as sm
    import v2.orchestration.spec_orchestrator as so

    session = _parked_session("bcbc4f11-ff00-4000-0000-000000000001")
    sql_log: list = []
    _install_db_stub(monkeypatch, sql_log)
    monkeypatch.setattr(sm, "update", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)

    async def _wa_send(*a, **k):
        pass

    orch = so.SpecOrchestrator(_wa_send)
    cancelled = {"n": 0}
    monkeypatch.setattr(orch, "_cancel_execution", lambda s: cancelled.__setitem__("n", 1))
    out = await orch._route_session(
        session, text, tenant_id="t", workspace_id="w", channel="slack", chat_id="C1")
    assert cancelled["n"] == 1, f"{text!r} must cancel"
    assert "Cancelled" in out
    assert not [s for s, _ in sql_log if "UPDATE milestones" in s], "a cancel is not an answer"


def test_strict_cancel_never_treats_a_plain_no_as_cancel():
    """The planner may ask a yes/no question; "no" is an ANSWER."""
    assert pp.is_cancel_strict(None, "no") is False
    assert pp.is_cancel_strict(None, "n") is False
    assert pp.is_cancel_strict(None, "no, those will be seeded in the DB") is False
    assert pp.is_cancel_strict(None, "❌") is True
    assert pp.is_cancel_strict(None, "❌ Cancel") is True
    assert pp.is_cancel_strict(None, "cancel") is True
    assert pp.is_cancel_strict("cancel_task", "anything") is True


# ── 4. the re-plan sees the answer ─────────────────────────────────────

def test_customer_answer_block_requires_both_question_and_answer():
    ms = {"data": {"ask_user_question": "Which table?", "ask_user_answer": "MAS_DEF_NationalDayOffer"}}
    block = pp.customer_answer_block(ms)
    assert "Which table?" in block and "MAS_DEF_NationalDayOffer" in block
    assert "Do NOT ask this question again" in block
    assert pp.customer_answer_block({"data": {"ask_user_question": "Q"}}) == ""
    assert pp.customer_answer_block({"data": "not-a-dict"}) == ""
    assert pp.customer_answer_block(None) == ""


def test_plan_milestone_injects_the_answer_block():
    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._plan_milestone)
    assert "_pp.customer_answer_block(milestone)" in src


# ── 5. question not truncated ──────────────────────────────────────────

def test_ask_user_question_no_longer_cut_at_500_chars():
    from v2.orchestration.spec_pipeline import _plan_declares_ask_user
    q = ("Do the admin endpoints for creating, editing, and activating the "
         "National Day offer already exist on the backend? ") * 12  # ≈1,300 chars
    q = q.strip()
    assert len(q) > 500
    got = _plan_declares_ask_user({"customer_summary": "ASK_USER: " + q})
    assert got == q
    assert pp.QUESTION_MAX_CHARS >= 2000


# ── 6. contract party resolution ───────────────────────────────────────

def test_contract_todo_idx_reads_real_row_shapes():
    # todos.order_idx is a TOP-LEVEL column; milestones have no todo_idx at all.
    assert pp.contract_todo_idx({"todo_id": "t2", "data": {}}, {"id": "t2", "order_idx": 1}) == 1
    assert pp.contract_todo_idx({}, {"order_idx": "0"}) == 0
    # legacy / optional locations still honoured
    assert pp.contract_todo_idx({"data": {"todo_idx": 3}}, {"data": {}}) == 3
    assert pp.contract_todo_idx({"todo_idx": 2}, {}) == 2
    assert pp.contract_todo_idx({"todo_id": "t2"}, {"id": "t2"}) is None


def test_contract_is_party_by_index_and_by_stable_id():
    c = {
        "id": "create_national_day_offer",
        "producer": {"project_id": "proj_backend", "todo_idx": 0, "todo_id": "t1"},
        "consumers": [{"project_id": "proj_panel", "todo_idx": 1, "todo_id": "t2"}],
    }
    assert pp.contract_is_party(c, project_id="proj_panel", todo_idx=1, todo_id="t2")
    assert pp.contract_is_party(c, project_id="proj_backend", todo_idx=0, todo_id="")
    # stable id wins over a reordered index
    assert pp.contract_is_party(c, project_id="proj_panel", todo_idx=7, todo_id="t2")
    assert not pp.contract_is_party(c, project_id="proj_other", todo_idx=1, todo_id="")
    assert not pp.contract_is_party(None, project_id="p", todo_idx=0, todo_id="")


def test_planner_contract_block_uses_row_shape_resolver():
    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._plan_milestone)
    assert "_pp.contract_todo_idx(milestone, todo)" in src
    assert "_pp.contract_is_party(" in src
    assert 'milestone.get("todo_idx")' not in src


# ── 7. busy-state cancel accepts what the bot tells people to type ─────

def test_work_state_cancel_accepts_emoji_prefixed_and_multilingual():
    for t in ("❌", "❌ Cancel", "❌cancel", "cancel", "Cancel", "stop", "abort", "إلغاء", "iptal", "no", "n"):
        assert pp.looks_like_cancel(None, t), t
    for t in ("هذه البيانات سيتم اضافتها في قاعدة البيانات", "no fields please", "continue", ""):
        assert not pp.looks_like_cancel(None, t), t
    assert pp.looks_like_cancel("cancel_task", "")


@pytest.mark.asyncio()
async def test_route_session_work_state_emoji_cancel_cancels(monkeypatch):
    import v2.orchestration.spec_orchestrator as so

    session = {"id": "8b2277e2-bc4a-4e2f-ba34-bdefd02effef", "phone": "+905348707240",
               "state": "spec_executing_parallel", "data": {"spec_id": "spec_1"}}
    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)

    async def _wa_send(*a, **k):
        pass

    orch = so.SpecOrchestrator(_wa_send)
    cancelled = {"n": 0}
    monkeypatch.setattr(orch, "_cancel_execution", lambda s: cancelled.__setitem__("n", 1))
    await orch._route_session(
        session, "❌ Cancel", tenant_id="t", workspace_id="w", channel="slack", chat_id="C1")
    assert cancelled["n"] == 1


# ── prior-todos context reaches the planner when analysis is merged ────

def test_with_prior_context_appends_block_only_when_present():
    assert pp.with_prior_context("build it", "") == "build it"
    out = pp.with_prior_context("build it", "## Previous todos\n- Backend: ✅ on `b1`")
    assert out.startswith("build it\n\n## Previous todos")


def test_full_pipeline_passes_history_block_to_planner_when_merged():
    from v2.orchestration import spec_pipeline_v2 as sp2
    src = inspect.getsource(sp2._run_one_todo_full_pipeline_v2)
    assert 'prior_todos_context=(history_block if _merged_ap else "")' in src
