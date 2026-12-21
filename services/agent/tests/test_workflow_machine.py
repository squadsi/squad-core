"""
Tests for workflow/machine.py — WorkflowMachine public interface

Critical purpose:
  If main.py or runners.py calls a method on WorkflowMachine that doesn't exist,
  these tests catch it BEFORE runtime.

Coverage:
  1. WorkflowMachine has all methods called by main.py and runners.py
  2. advance() — valid transitions succeed, invalid fail
  3. get_task() — returns dict or None
  4. get_trace() — returns list
  5. risk_badge() — returns string
  6. needs_approval() — returns bool
  7. patch() — non-blocking update
  8. block_task() — transitions to BLOCKED
  9. get_block_info() — returns info after block
 10. Full integration: create task → advance through states → verify trace
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration

from workflow.machine import WorkflowMachine, get_machine
from workflow.states import RiskLevel, State, TaskType
from workflow.task_store import create_task, transition

# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    """Mock task_store for tests — no real DB needed."""
    import workflow.task_store as ts
    _store = {}

    def mock_save(phone, data):
        _store[phone] = data
    def mock_load(phone):
        return _store.get(phone)
    def mock_delete(phone):
        _store.pop(phone, None)
    def mock_init():
        pass

    monkeypatch.setattr(ts, "save_state", mock_save, raising=False)
    monkeypatch.setattr(ts, "load_state", mock_load, raising=False)
    monkeypatch.setattr(ts, "delete_state", mock_delete, raising=False)
    monkeypatch.setattr(ts, "init_db", mock_init, raising=False)


def _machine(phone="905348707240") -> WorkflowMachine:
    return get_machine(phone)


def _create_task(machine: WorkflowMachine, task_type="bug_fix", risk="medium") -> str:
    """Create a task via task_store directly (machine.start() doesn't expose all params)."""
    tt = TaskType(task_type) if task_type in TaskType._value2member_map_ else TaskType.BUG_FIX
    rl = RiskLevel(risk) if risk in RiskLevel._value2member_map_ else RiskLevel.MEDIUM
    task_id = create_task(
        phone=machine.phone,
        raw_request="fix pricing bug",
        project_id="proj_api",
        risk_level=rl,
        task_type=tt,
    )
    # Advance to TASK_REGISTERED (create_task leaves it in INTAKE)
    transition(task_id, State.TASK_REGISTERED, reason="test_setup")
    return task_id


# ─────────────────────────────────────────────
# 1. Contract: all methods used by main.py and runners.py MUST EXIST
# ─────────────────────────────────────────────

class TestWorkflowMachineContract:
    """
    These tests exist to prevent silent AttributeError crashes at runtime.
    Every method called in main.py or runners.py must be listed here.
    """

    REQUIRED_METHODS = [
        # Used in main.py
        "start",          # task creation
        "advance",
        "get_task",       # ← was missing, caused 15-min outage
        "get_trace",
        "risk_badge",
        "needs_approval",
        "patch",
        "block_task",
        "get_block_info",
        "current_state",
        "is_blocked",
        # Used in runners.py
        # (get_machine is a module function, not a method)
    ]

    def test_all_required_methods_exist(self):
        machine = _machine()
        missing = [m for m in self.REQUIRED_METHODS if not hasattr(machine, m)]
        assert missing == [], f"WorkflowMachine is missing methods: {missing}"

    def test_all_required_methods_are_callable(self):
        machine = _machine()
        not_callable = [
            m for m in self.REQUIRED_METHODS
            if hasattr(machine, m) and not callable(getattr(machine, m))
        ]
        assert not_callable == [], f"These exist but are not callable: {not_callable}"

    def test_get_machine_returns_workflow_machine(self):
        machine = get_machine("905348707240")
        assert isinstance(machine, WorkflowMachine)

    def test_get_machine_is_consistent_for_same_phone(self):
        m1 = get_machine("905348707240")
        m2 = get_machine("905348707240")
        assert type(m1) == type(m2)


# ─────────────────────────────────────────────
# 2. create()
# ─────────────────────────────────────────────

class TestCreate:
    def test_start_returns_task_dict(self):
        machine = _machine()
        result = machine.start(raw_request="fix pricing bug", project_id="proj_api")
        assert isinstance(result, dict)
        assert "task_id" in result

    def test_created_task_in_task_registered(self):
        machine = _machine()
        task_id = _create_task(machine)
        task = machine.get_task(task_id)
        assert task is not None
        assert task["state"] == State.TASK_REGISTERED.value

    def test_create_unique_ids(self):
        machine = _machine()
        ids = {_create_task(machine) for _ in range(10)}
        assert len(ids) == 10


# ─────────────────────────────────────────────
# 3. get_task()
# ─────────────────────────────────────────────

class TestGetTask:
    def test_get_task_returns_dict_for_existing(self):
        machine = _machine()
        task_id = _create_task(machine)
        task = machine.get_task(task_id)
        assert isinstance(task, dict)

    def test_get_task_returns_none_for_unknown(self):
        machine = _machine()
        result = machine.get_task("tsk_nonexistent_xyz")
        assert result is None

    def test_get_task_has_required_fields(self):
        machine = _machine()
        task_id = _create_task(machine)
        task = machine.get_task(task_id)
        required = ["task_id", "state", "task_type", "risk_level"]
        for field in required:
            assert field in task, f"Missing field: {field}"

    def test_get_task_task_id_matches(self):
        machine = _machine()
        task_id = _create_task(machine)
        task = machine.get_task(task_id)
        assert task["task_id"] == task_id


# ─────────────────────────────────────────────
# 4. advance()
# ─────────────────────────────────────────────

class TestAdvance:
    def test_valid_transition_returns_task(self):
        machine = _machine()
        task_id = _create_task(machine)
        result = machine.advance(task_id, State.EVIDENCE_COLLECTION, reason="test")
        assert result is not None

    def test_advance_updates_current_state(self):
        machine = _machine()
        task_id = _create_task(machine)
        machine.advance(task_id, State.EVIDENCE_COLLECTION, reason="test")
        task = machine.get_task(task_id)
        assert task["state"] == State.EVIDENCE_COLLECTION.value

    def test_advance_through_full_happy_path(self):
        machine = _machine()
        task_id = _create_task(machine)
        path = [
            State.EVIDENCE_COLLECTION,
            State.ANALYSIS,
            State.PLAN_BUILT,
            State.PLAN_VALIDATED,
            State.AWAITING_APPROVAL,
            State.EXECUTION,
            State.POST_VERIFICATION,
            State.PR_PREPARED,
            State.FEEDBACK,
            State.CLOSED,
        ]
        for state in path:
            result = machine.advance(task_id, state, reason=f"test→{state.value}")
            assert result is not None, f"Failed to advance to {state}"

        task = machine.get_task(task_id)
        assert task["state"] == State.CLOSED.value

    def test_advance_unknown_task_graceful(self):
        machine = _machine()
        # Should not raise — just return None/False
        result = machine.advance("tsk_unknown", State.ANALYSIS, reason="test")
        assert result is None or result is False

    def test_advance_with_artifacts(self):
        machine = _machine()
        task_id = _create_task(machine)
        result = machine.advance(
            task_id, State.EVIDENCE_COLLECTION,
            reason="test",
            artifacts={"files_read": ["src/pricing.py"]}
        )
        assert result is not None


# ─────────────────────────────────────────────
# 5. get_trace()
# ─────────────────────────────────────────────

class TestGetTrace:
    def test_trace_returns_list(self):
        machine = _machine()
        task_id = _create_task(machine)
        trace = machine.get_trace(task_id)
        assert isinstance(trace, list)

    def test_trace_has_entries_after_advance(self):
        machine = _machine()
        task_id = _create_task(machine)
        machine.advance(task_id, State.EVIDENCE_COLLECTION, reason="test")
        trace = machine.get_trace(task_id)
        assert len(trace) > 0

    def test_trace_unknown_task_returns_list(self):
        machine = _machine()
        trace = machine.get_trace("tsk_nonexistent")
        assert isinstance(trace, list)


# ─────────────────────────────────────────────
# 6. needs_approval()
# ─────────────────────────────────────────────

class TestNeedsApproval:
    def test_returns_bool(self):
        machine = _machine()
        task_id = _create_task(machine, risk="medium")
        result = machine.needs_approval(task_id)
        assert isinstance(result, bool)

    def test_high_risk_needs_approval(self):
        machine = _machine()
        task_id = _create_task(machine, risk="high")
        assert machine.needs_approval(task_id) is True

    def test_critical_risk_needs_approval(self):
        machine = _machine()
        task_id = _create_task(machine, risk="critical")
        assert machine.needs_approval(task_id) is True

    def test_low_risk_no_approval(self):
        machine = _machine()
        task_id = _create_task(machine, risk="low")
        assert machine.needs_approval(task_id) is False

    def test_medium_risk_no_approval(self):
        machine = _machine()
        task_id = _create_task(machine, risk="medium")
        assert machine.needs_approval(task_id) is False


# ─────────────────────────────────────────────
# 7. risk_badge()
# ─────────────────────────────────────────────

class TestRiskBadge:
    def test_returns_string(self):
        machine = _machine()
        task_id = _create_task(machine)
        badge = machine.risk_badge(task_id)
        assert isinstance(badge, str)

    def test_unknown_task_returns_string(self):
        machine = _machine()
        badge = machine.risk_badge("tsk_unknown")
        assert isinstance(badge, str)


# ─────────────────────────────────────────────
# 8. patch()
# ─────────────────────────────────────────────

class TestPatch:
    def test_patch_non_blocking(self):
        machine = _machine()
        task_id = _create_task(machine)
        # Should not raise
        machine.patch(task_id, {"evidence": ["file1.py", "file2.py"]})

    def test_patch_unknown_task_non_blocking(self):
        machine = _machine()
        machine.patch("tsk_unknown", {"key": "value"})


# ─────────────────────────────────────────────
# 9. block_task() + get_block_info()
# ─────────────────────────────────────────────

class TestBlockTask:
    def test_block_task_transitions_to_blocked(self):
        machine = _machine()
        task_id = _create_task(machine)
        machine.block_task(
            task_id,
            reason="missing evidence",
            resume_from=State.EVIDENCE_COLLECTION,
        )
        task = machine.get_task(task_id)
        assert task["state"] == State.BLOCKED.value

    def test_get_block_info_returns_info(self):
        machine = _machine()
        task_id = _create_task(machine)
        machine.block_task(
            task_id,
            reason="test block",
            resume_from=State.EVIDENCE_COLLECTION,
        )
        info = machine.get_block_info(task_id)
        assert info is not None


# ─────────────────────────────────────────────
# 10. Cross-project flow (regression for the 15-min outage)
# ─────────────────────────────────────────────

class TestCrossProjectFlow:
    """
    Regression test: simulates exact call sequence from main.py _run_cp_analysis.
    This test would have caught the get_task AttributeError before it hit production.
    """

    def test_cp_analysis_call_sequence(self):
        """Exact sequence from main.py lines 728-737"""
        machine = _machine()
        task_id = _create_task(machine, task_type="feature_request", risk="high")

        # Simulate cross-project analysis completion
        machine.advance(task_id, State.EVIDENCE_COLLECTION,
                        reason="Cross-project plan confirmed by user")
        machine.patch(task_id, {"evidence": ["analysis1", "analysis2"]})
        machine.advance(task_id, State.ANALYSIS,
                        reason="Evidence collected from all projects")
        machine.advance(task_id, State.PLAN_BUILT,
                        reason="Analysis complete, plan ready")
        machine.advance(task_id, State.PLAN_VALIDATED,
                        reason="Awaiting user confirmation")

        # This was the line that crashed with AttributeError
        needs_approval = machine.needs_approval(task_id)
        assert isinstance(needs_approval, bool)

        if needs_approval:
            machine.advance(task_id, State.AWAITING_APPROVAL,
                            reason="High-risk task requires approval")
            wf_task = machine.get_task(task_id)     # ← was: AttributeError
            assert wf_task is not None
            wf_badge = machine.risk_badge(task_id)
            wf_type = wf_task.get("task_type", "")

            assert isinstance(wf_badge, str)
            assert isinstance(wf_type, str)

    def test_runners_call_sequence(self):
        """Exact sequence from handlers/runners.py state gate"""
        machine = _machine()
        task_id = _create_task(machine)

        # Simulate agent starting
        machine.advance(task_id, State.EVIDENCE_COLLECTION, reason="agent_started")

        # Simulate agent finishing with evidence
        machine.advance(task_id, State.ANALYSIS, reason="evidence_sufficient")
        machine.advance(task_id, State.PLAN_BUILT, reason="analysis_complete")
        machine.advance(task_id, State.PLAN_VALIDATED, reason="plan_validated")
        machine.advance(task_id, State.EXECUTION, reason="execution_start")
        machine.advance(task_id, State.POST_VERIFICATION, reason="verification")
        machine.advance(task_id, State.PR_PREPARED, reason="pr_created:https://github.com/pr/1")

        # get_task must work here (used in runners.py state gate)
        task = machine.get_task(task_id)     # ← would crash without the fix
        assert task is not None
        assert task["state"] == State.PR_PREPARED.value
