"""
tests/test_collaborate_gates.py — State machine GATES integration tests.

These verify that collect_evidence() and analyze_evidence() are REAL GATES:
- Thin analysis -> BLOCKED (never reaches PLAN_BUILT or EXECUTION)
- Rich analysis -> passes all gates -> PLAN_BUILT

Both domain functions expect task.current_state == TASK_REGISTERED
(the state at registration time; they don't read live DB state).

All db calls from workflow.task_store are mocked via db.get_cursor().
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from psycopg2.extras import Json

from workflow.analysis import analyze_evidence
from workflow.analysis_models import AnalysisFact, AnalysisHypothesis, AnalysisInput
from workflow.evidence_collection import collect_evidence
from workflow.evidence_collection_models import (
    EvidenceCollectionInput,
    EvidenceItem,
    build_evidence_collection_success,
)
from workflow.machine import get_machine
from workflow.states import RiskLevel, State, TaskType
from workflow.task_registration_models import RegisteredTask

THIN_OUTPUT = "short"

RICH_OUTPUT = "\n".join([
    "The pricing calculation in pricing.py line 42 uses hardcoded values instead of database config.",
    "The get_price() function does not account for discount codes causing incorrect totals.",
    "The subscription model in models/subscription.py has a stale price field not synced with Stripe.",
    "The webhook handler in webhooks/stripe.py ignores price_updated events silently.",
    "Unit tests in tests/test_pricing.py cover only the happy path and miss all edge cases.",
])


# ─────────────────────────────────────────────
# In-memory DB simulation for workflow tasks/traces
# ─────────────────────────────────────────────

class FakeWorkflowDB:
    def __init__(self):
        self.tasks = {}  # task_id -> dict
        self.traces = []  # list of trace dicts
        self._trace_id = 0

    def make_cursor_ctx(self):
        mock_cursor = MagicMock()
        db_ref = self

        def execute_side_effect(sql, params=None):
            sql_stripped = sql.strip()
            sql_upper = sql_stripped.upper()

            if sql_upper.startswith("INSERT INTO WORKFLOW_TASKS"):
                task_id = params[0]
                db_ref.tasks[task_id] = {
                    "task_id": params[0],
                    "phone": params[1],
                    "project_id": params[2],
                    "repo_scope": params[3].adapted if hasattr(params[3], 'adapted') else params[3],
                    "state": params[4],
                    "risk_level": params[5],
                    "task_type": params[6],
                    "raw_request": params[7],
                    "data": params[8].adapted if hasattr(params[8], 'adapted') else params[8],
                    "block_info": None,
                    "created_at": datetime.now(timezone.utc),
                    "updated_at": datetime.now(timezone.utc),
                }
            elif sql_upper.startswith("INSERT INTO WORKFLOW_TRACES"):
                db_ref._trace_id += 1
                db_ref.traces.append({
                    "id": db_ref._trace_id,
                    "task_id": params[0],
                    "from_state": params[1],
                    "to_state": params[2],
                    "actor": params[3] if len(params) > 3 else "system",
                    "action": params[4] if len(params) > 4 else "transition",
                    "reason": params[5] if len(params) > 5 else "",
                    "artifacts": params[6].adapted if len(params) > 6 and hasattr(params[6], 'adapted') else {},
                })
            elif sql_upper.startswith("SELECT * FROM WORKFLOW_TASKS WHERE TASK_ID"):
                task_id = params[0]
                task = db_ref.tasks.get(task_id)
                mock_cursor.fetchone.return_value = dict(task) if task else None
            elif sql_upper.startswith("SELECT STATE FROM WORKFLOW_TASKS"):
                task_id = params[0]
                task = db_ref.tasks.get(task_id)
                mock_cursor.fetchone.return_value = {"state": task["state"]} if task else None
            elif sql_upper.startswith("SELECT STATE, BLOCK_INFO"):
                task_id = params[0]
                task = db_ref.tasks.get(task_id)
                mock_cursor.fetchone.return_value = {"state": task["state"], "block_info": task.get("block_info")} if task else None
            elif sql_upper.startswith("SELECT DATA FROM WORKFLOW_TASKS"):
                task_id = params[0]
                task = db_ref.tasks.get(task_id)
                mock_cursor.fetchone.return_value = {"data": task.get("data", {})} if task else None
            elif sql_upper.startswith("SELECT * FROM WORKFLOW_TASKS") and "PHONE" in sql_upper:
                phone = params[0]
                matching = [t for t in db_ref.tasks.values()
                            if t["phone"] == phone and t["state"] != "closed"]
                if matching:
                    task = sorted(matching, key=lambda t_: str(t_["created_at"]), reverse=True)[0]
                    mock_cursor.fetchone.return_value = dict(task)
                else:
                    mock_cursor.fetchone.return_value = None
            elif sql_upper.startswith("SELECT * FROM WORKFLOW_TRACES"):
                task_id = params[0]
                traces = [t for t in db_ref.traces if t["task_id"] == task_id]
                mock_cursor.fetchall.return_value = [dict(tr) for tr in traces]
            elif sql_upper.startswith("UPDATE WORKFLOW_TASKS SET STATE"):
                if "BLOCK_INFO=NULL" in sql_upper.replace(" ", ""):
                    # transition: SET state=%s, block_info=NULL
                    new_state = params[0]
                    task_id = params[1]
                    if task_id in db_ref.tasks:
                        db_ref.tasks[task_id]["state"] = new_state
                        db_ref.tasks[task_id]["block_info"] = None
                elif "BLOCK_INFO=%S" in sql_upper.replace(" ", ""):
                    # block: SET state=%s, block_info=%s
                    new_state = params[0]
                    block_info = params[1]
                    if hasattr(block_info, 'adapted'):
                        block_info = block_info.adapted
                    task_id = params[2]
                    if task_id in db_ref.tasks:
                        db_ref.tasks[task_id]["state"] = new_state
                        db_ref.tasks[task_id]["block_info"] = block_info
                else:
                    new_state = params[0]
                    task_id = params[1]
                    if task_id in db_ref.tasks:
                        db_ref.tasks[task_id]["state"] = new_state
            elif sql_upper.startswith("UPDATE WORKFLOW_TASKS SET DATA"):
                data_val = params[0]
                if hasattr(data_val, 'adapted'):
                    data_val = data_val.adapted
                task_id = params[1]
                if task_id in db_ref.tasks:
                    db_ref.tasks[task_id]["data"] = data_val

        mock_cursor.execute.side_effect = execute_side_effect
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = []

        ctx = MagicMock()
        ctx.__enter__ = MagicMock(return_value=mock_cursor)
        ctx.__exit__ = MagicMock(return_value=False)
        return ctx


@pytest.fixture(autouse=True)
def setup_db():
    fake = FakeWorkflowDB()
    with patch("workflow.task_store.db") as mock_db:
        mock_db.get_cursor.side_effect = lambda: fake.make_cursor_ctx()
        yield fake


def _make_task(task_type=TaskType.ANALYSIS_ONLY, risk=RiskLevel.LOW, phone="905") -> str:
    from workflow.task_store import create_task, transition
    tid = create_task(phone=phone, raw_request="fix pricing bug",
                      project_id="p1", risk_level=risk, task_type=task_type)
    transition(tid, State.TASK_REGISTERED, reason="test")
    return tid


def _rt(task_id: str, task_type=TaskType.ANALYSIS_ONLY, risk=RiskLevel.LOW) -> RegisteredTask:
    return RegisteredTask(
        task_id=task_id, company_id="c", workspace_id="w", project_id="p",
        created_by="905", current_state=State.TASK_REGISTERED, status="active",
        raw_request="fix pricing", normalized_request="fix pricing",
        task_type=task_type, task_type_confidence=0.8,
        sensitive_areas=(), risk_level=risk, risk_score=0, risk_reasons=(),
        scope_confidence=0.9, repo_candidates=(), channel="whatsapp",
    )


def _ev_items(text: str) -> tuple:
    lines = [l.strip() for l in text.split("\n") if len(l.strip()) > 30]
    return tuple(
        EvidenceItem(evidence_id=f"ev_{i}", kind="agent_output", source_type="analysis",
                     source_ref="collaborate", summary=l, confidence=0.75)
        for i, l in enumerate(lines[:20])
    )


def _run_ev_gate(tid: str, text: str, task_type=TaskType.ANALYSIS_ONLY):
    from workflow.evidence_collection_models import SearchRecord
    _searches = (SearchRecord(query="pricing", source="codebase", result_count=3),)
    return collect_evidence(EvidenceCollectionInput(
        task=_rt(tid, task_type), evidence_items=_ev_items(text),
        files_read=(), searches=_searches,
    ))


def _run_an_gate(tid: str, text: str, ec_result, task_type=TaskType.ANALYSIS_ONLY):
    lines = [l.strip() for l in text.split("\n") if len(l.strip()) > 20 and "?" not in l]
    facts = tuple(
        AnalysisFact(fact_id=f"f{i}", name=f"fact_{i}", value=l,
                     source_ref="collaborate", confidence=0.7)
        for i, l in enumerate(lines[:10])
    )
    hyp_lines = [l.strip() for l in text.split("\n") if "?" in l]
    hyps = tuple(
        AnalysisHypothesis(hypothesis_id=f"h{i}", statement=l, supported_by=())
        for i, l in enumerate(hyp_lines[:5])
    )
    return analyze_evidence(AnalysisInput(
        task=_rt(tid, task_type), evidence_result=ec_result,
        problem_summary=text[:500], facts=facts, hypotheses=hyps, unknowns=(),
    )), facts


def _passing_ec(tid: str) -> object:
    from workflow.evidence_collection_models import SearchRecord
    _searches = (SearchRecord(query="pricing", source="codebase", result_count=3),)
    return build_evidence_collection_success(
        task_id=tid,
        evidence_items=_ev_items(RICH_OUTPUT),
        files_read=(), searches=_searches,
    )


# ─────────────────────────────────────────────
# Evidence Gate
# ─────────────────────────────────────────────

class TestEvidenceGate:
    def test_thin_output_blocked(self):
        tid = _make_task()
        result = _run_ev_gate(tid, THIN_OUTPUT)
        assert not result.enough_evidence

    def test_rich_output_passes(self):
        tid = _make_task()
        result = _run_ev_gate(tid, RICH_OUTPUT)
        assert result.enough_evidence, f"block_reason={result.block_reason}"

    def test_blocked_gate_stays_blocked(self):
        from workflow.task_store import transition
        tid = _make_task()
        result = _run_ev_gate(tid, THIN_OUTPUT)
        m = get_machine("905")
        m.advance(tid, State.EVIDENCE_COLLECTION, reason="t")
        if not result.enough_evidence:
            m.block_task(tid, reason="evidence gate", resume_from=State.EVIDENCE_COLLECTION)
        assert m.get_task(tid)["state"] == State.BLOCKED.value

    def test_passed_gate_advances_to_analysis(self):
        tid = _make_task()
        result = _run_ev_gate(tid, RICH_OUTPUT)
        m = get_machine("905")
        m.advance(tid, State.EVIDENCE_COLLECTION, reason="t")
        if result.enough_evidence:
            m.advance(tid, State.ANALYSIS, reason="evidence gate passed")
        assert m.get_task(tid)["state"] == State.ANALYSIS.value


# ─────────────────────────────────────────────
# Analysis Gate
# ─────────────────────────────────────────────

class TestAnalysisGate:
    def test_thin_output_blocked(self):
        tid = _make_task()
        ec = _passing_ec(tid)
        result, _ = _run_an_gate(tid, THIN_OUTPUT, ec)
        assert not result.ready_for_planning

    def test_rich_output_passes(self):
        tid = _make_task()
        ec = _passing_ec(tid)
        result, _ = _run_an_gate(tid, RICH_OUTPUT, ec)
        assert result.ready_for_planning, f"block_reason={result.block_reason}"

    def test_passed_gate_advances_to_plan_built(self):
        tid = _make_task()
        ec = _passing_ec(tid)
        result, _ = _run_an_gate(tid, RICH_OUTPUT, ec)
        m = get_machine("905")
        m.advance(tid, State.EVIDENCE_COLLECTION, reason="t")
        m.advance(tid, State.ANALYSIS, reason="t")
        if result.ready_for_planning:
            m.advance(tid, State.PLAN_BUILT, reason="analysis gate passed")
        assert m.get_task(tid)["state"] == State.PLAN_BUILT.value

    def test_blocked_gate_never_reaches_execution(self):
        tid = _make_task()
        ec = _passing_ec(tid)
        result, _ = _run_an_gate(tid, THIN_OUTPUT, ec)
        m = get_machine("905")
        m.advance(tid, State.EVIDENCE_COLLECTION, reason="t")
        m.advance(tid, State.ANALYSIS, reason="t")
        if not result.ready_for_planning:
            m.block_task(tid, reason="analysis gate", resume_from=State.ANALYSIS)
        task = m.get_task(tid)
        assert task["state"] == State.BLOCKED.value
        assert task["state"] != State.EXECUTION.value


# ─────────────────────────────────────────────
# Full gate sequence
# ─────────────────────────────────────────────

class TestFullGateSequence:
    def test_rich_analysis_reaches_plan_built_through_all_gates(self):
        tid = _make_task()
        m = get_machine("905")

        m.advance(tid, State.EVIDENCE_COLLECTION, reason="analysis started")
        assert m.get_task(tid)["state"] == State.EVIDENCE_COLLECTION.value

        ec = _run_ev_gate(tid, RICH_OUTPUT)
        assert ec.enough_evidence, "Evidence gate must pass for rich output"
        m.advance(tid, State.ANALYSIS, reason="evidence gate passed")
        assert m.get_task(tid)["state"] == State.ANALYSIS.value

        an, _ = _run_an_gate(tid, RICH_OUTPUT, ec)
        assert an.ready_for_planning, "Analysis gate must pass for rich output"
        m.advance(tid, State.PLAN_BUILT, reason="analysis gate passed")
        assert m.get_task(tid)["state"] == State.PLAN_BUILT.value

        trace = m.get_trace(tid)
        states = [e.get("to_state") for e in trace]
        assert State.EVIDENCE_COLLECTION.value in states
        assert State.ANALYSIS.value in states
        assert State.PLAN_BUILT.value in states

    def test_thin_analysis_blocked_before_plan_built(self):
        tid = _make_task()
        m = get_machine("905")
        m.advance(tid, State.EVIDENCE_COLLECTION, reason="analysis started")

        ec = _run_ev_gate(tid, THIN_OUTPUT)
        assert not ec.enough_evidence
        m.block_task(tid, reason="evidence gate blocked", resume_from=State.EVIDENCE_COLLECTION)

        task = m.get_task(tid)
        assert task["state"] == State.BLOCKED.value
        assert task["state"] != State.PLAN_BUILT.value
        assert task["state"] != State.EXECUTION.value

    def test_no_jump_from_task_registered_to_execution(self):
        tid = _make_task()
        m = get_machine("905")
        result = m.advance(tid, State.EXECUTION, reason="attempted jump")
        assert result is None or result is False
        assert m.get_task(tid)["state"] == State.TASK_REGISTERED.value
