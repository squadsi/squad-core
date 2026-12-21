"""
test_workflow_state.py — Integration tests for workflow state machine

Tests REAL state transitions:
- Task lifecycle states
- Valid/invalid transitions
- State persistence
- Trace logging
"""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

from workflow.states import (
    ALLOWED_TRANSITIONS,
    RiskLevel,
    State,
    TaskType,
    can_transition,
    is_active_state,
    is_terminal_state,
)
from workflow.task_store import (
    block,
    close_task,
    create_task,
    get_active_task,
    get_task,
    get_trace,
    init_db,
    resume,
    transition,
    update_task_data,
)


@pytest.fixture(scope="module", autouse=True)
def setup_workflow_db():
    """Initialize workflow database for tests."""
    data_path = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
    data_path.mkdir(exist_ok=True)
    init_db()


@pytest.fixture
def test_phone():
    """Test phone number."""
    return "905551234567"


class TestTaskCreation:
    """Test task creation."""

    def test_create_task_returns_id(self, test_phone):
        """Create task returns task ID."""
        task_id = create_task(
            phone=test_phone,
            raw_request="Fix the login bug",
            project_id="test_project"
        )
        assert task_id is not None
        assert task_id.startswith("tsk_")

    def test_create_task_initial_state(self, test_phone):
        """New task starts in intake state."""
        task_id = create_task(
            phone=test_phone,
            raw_request="Review the authentication code"
        )
        task = get_task(task_id)
        assert task["state"] == State.INTAKE.value

    def test_create_task_with_risk_level(self, test_phone):
        """Create task with specified risk level."""
        task_id = create_task(
            phone=test_phone,
            raw_request="Delete unused files",
            risk_level=RiskLevel.HIGH
        )
        task = get_task(task_id)
        assert task["risk_level"] == RiskLevel.HIGH.value

    def test_create_task_with_type(self, test_phone):
        """Create task with specified type."""
        task_id = create_task(
            phone=test_phone,
            raw_request="Fix null pointer",
            task_type=TaskType.BUG_FIX
        )
        task = get_task(task_id)
        assert task["task_type"] == TaskType.BUG_FIX.value

    def test_create_task_with_repo_scope(self, test_phone):
        """Create task with repo scope."""
        task_id = create_task(
            phone=test_phone,
            raw_request="Review API code",
            repo_scope=["api", "shared"]
        )
        task = get_task(task_id)
        assert "api" in task["repo_scope"]
        assert "shared" in task["repo_scope"]


class TestTaskRetrieval:
    """Test task retrieval operations."""

    def test_get_task_by_id(self, test_phone):
        """Retrieve task by ID."""
        task_id = create_task(phone=test_phone, raw_request="Test query")
        task = get_task(task_id)
        assert task is not None
        assert task["task_id"] == task_id

    def test_get_nonexistent_task(self):
        """Get nonexistent task returns None."""
        task = get_task("tsk_nonexistent")
        assert task is None

    def test_get_active_task(self, test_phone):
        """Get most recent active task for user."""
        task_id = create_task(phone=test_phone, raw_request="Active task test")
        active = get_active_task(test_phone)
        assert active is not None
        assert active["task_id"] == task_id


class TestStateTransitions:
    """Test state transitions based on ALLOWED_TRANSITIONS."""

    def test_intake_to_awaiting_scope(self, test_phone):
        """Transition from intake to awaiting_scope_confirmation."""
        task_id = create_task(phone=test_phone, raw_request="Test transition")
        result = transition(task_id, State.AWAITING_SCOPE_CONFIRMATION, reason="Scope identified")
        assert result == True

        task = get_task(task_id)
        assert task["state"] == State.AWAITING_SCOPE_CONFIRMATION.value

    def test_intake_to_task_registered(self, test_phone):
        """Transition from intake directly to task_registered."""
        task_id = create_task(phone=test_phone, raw_request="Direct register")
        result = transition(task_id, State.TASK_REGISTERED, reason="Auto-registered")
        assert result == True

        task = get_task(task_id)
        assert task["state"] == State.TASK_REGISTERED.value

    def test_task_registered_to_evidence(self, test_phone):
        """Transition from task_registered to evidence_collection."""
        task_id = create_task(phone=test_phone, raw_request="Evidence test")
        transition(task_id, State.TASK_REGISTERED)
        result = transition(task_id, State.EVIDENCE_COLLECTION, reason="Collecting evidence")
        assert result == True

    def test_evidence_to_analysis(self, test_phone):
        """Transition from evidence_collection to analysis."""
        task_id = create_task(phone=test_phone, raw_request="Analysis test")
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        result = transition(task_id, State.ANALYSIS, reason="Analyzing code")
        assert result == True

    def test_analysis_to_plan_built(self, test_phone):
        """Transition from analysis to plan_built."""
        task_id = create_task(phone=test_phone, raw_request="Plan test")
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)
        result = transition(task_id, State.PLAN_BUILT, reason="Plan created")
        assert result == True

    def test_full_lifecycle(self, test_phone):
        """Test complete task lifecycle."""
        task_id = create_task(phone=test_phone, raw_request="Full lifecycle test")

        # Progress through states
        assert transition(task_id, State.TASK_REGISTERED) == True
        assert transition(task_id, State.EVIDENCE_COLLECTION) == True
        assert transition(task_id, State.ANALYSIS) == True
        assert transition(task_id, State.PLAN_BUILT) == True
        assert transition(task_id, State.PLAN_VALIDATED) == True
        assert transition(task_id, State.EXECUTION) == True  # Skip approval if low risk
        assert transition(task_id, State.POST_VERIFICATION) == True
        assert transition(task_id, State.PR_PREPARED) == True
        assert transition(task_id, State.FEEDBACK) == True

        # Close the task
        close_task(task_id, reason="completed successfully")
        task = get_task(task_id)
        assert task["state"] == State.CLOSED.value

    def test_lifecycle_with_approval(self, test_phone):
        """Test lifecycle with approval step."""
        task_id = create_task(phone=test_phone, raw_request="Approval lifecycle test")

        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)
        transition(task_id, State.PLAN_BUILT)
        transition(task_id, State.PLAN_VALIDATED)
        assert transition(task_id, State.AWAITING_APPROVAL) == True
        assert transition(task_id, State.EXECUTION) == True

        task = get_task(task_id)
        assert task["state"] == State.EXECUTION.value


class TestInvalidTransitions:
    """Test invalid state transitions are rejected."""

    def test_cannot_skip_states(self, test_phone):
        """Cannot skip intermediate states."""
        task_id = create_task(phone=test_phone, raw_request="Skip test")
        # Try to skip directly to execution
        result = transition(task_id, State.EXECUTION)
        assert result == False

        task = get_task(task_id)
        assert task["state"] == State.INTAKE.value  # Still in intake

    def test_cannot_transition_closed_task(self, test_phone):
        """Cannot transition a closed task."""
        task_id = create_task(phone=test_phone, raw_request="Closed test")
        close_task(task_id, reason="done")

        result = transition(task_id, State.INTAKE)
        # Should fail - closed has no outgoing transitions
        task = get_task(task_id)
        assert task["state"] == State.CLOSED.value

    def test_closed_has_no_outgoing(self):
        """CLOSED state has no outgoing transitions."""
        assert ALLOWED_TRANSITIONS[State.CLOSED] == set()

    def test_blocked_has_no_outgoing(self):
        """BLOCKED state has no outgoing transitions."""
        assert ALLOWED_TRANSITIONS[State.BLOCKED] == set()


class TestBlockAndResume:
    """Test blocking and resuming tasks."""

    def test_block_task(self, test_phone):
        """Block a task with reason."""
        task_id = create_task(phone=test_phone, raw_request="Block test")
        transition(task_id, State.TASK_REGISTERED)

        result = block(
            task_id,
            reason="Missing repository access",
            resume_from=State.TASK_REGISTERED,
            required_action="Grant access to repo"
        )
        assert result == True

        task = get_task(task_id)
        assert task["state"] == State.BLOCKED.value
        assert "Missing repository" in task["block_info"]["reason"]

    def test_resume_blocked_task(self, test_phone):
        """Resume a blocked task."""
        task_id = create_task(phone=test_phone, raw_request="Resume test")
        transition(task_id, State.TASK_REGISTERED)
        block(task_id, reason="Need info", resume_from=State.TASK_REGISTERED)

        result = resume(task_id, reason="Info provided")
        assert result == True

        task = get_task(task_id)
        assert task["state"] == State.TASK_REGISTERED.value
        assert task["block_info"] is None

    def test_cannot_resume_non_blocked(self, test_phone):
        """Cannot resume a non-blocked task."""
        task_id = create_task(phone=test_phone, raw_request="No block")
        result = resume(task_id)
        assert result == False

    def test_block_from_any_active_state(self, test_phone):
        """Can block from any active state."""
        task_id = create_task(phone=test_phone, raw_request="Block from evidence")
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)

        result = block(task_id, reason="File not found", resume_from=State.EVIDENCE_COLLECTION)
        assert result == True


class TestTaskData:
    """Test task data operations."""

    def test_update_task_data(self, test_phone):
        """Update task data with patch."""
        task_id = create_task(phone=test_phone, raw_request="Data test")

        update_task_data(task_id, {"files_analyzed": ["main.py", "utils.py"]})
        task = get_task(task_id)
        assert "main.py" in task["data"]["files_analyzed"]

    def test_data_merge(self, test_phone):
        """Data updates merge with existing."""
        task_id = create_task(phone=test_phone, raw_request="Merge test")

        update_task_data(task_id, {"key1": "value1"})
        update_task_data(task_id, {"key2": "value2"})

        task = get_task(task_id)
        assert task["data"]["key1"] == "value1"
        assert task["data"]["key2"] == "value2"


class TestTraceLogging:
    """Test trace/audit logging."""

    def test_creation_logged(self, test_phone):
        """Task creation is logged in trace."""
        task_id = create_task(phone=test_phone, raw_request="Trace test")
        trace = get_trace(task_id)
        assert len(trace) >= 1
        assert trace[0]["action"] == "created"

    def test_transitions_logged(self, test_phone):
        """State transitions are logged."""
        task_id = create_task(phone=test_phone, raw_request="Transition log test")
        transition(task_id, State.AWAITING_SCOPE_CONFIRMATION, reason="Testing")

        trace = get_trace(task_id)
        assert len(trace) >= 2
        trans_entry = next((t for t in trace if t["action"] == "transition"), None)
        assert trans_entry is not None
        assert trans_entry["to_state"] == State.AWAITING_SCOPE_CONFIRMATION.value

    def test_block_logged(self, test_phone):
        """Block events are logged."""
        task_id = create_task(phone=test_phone, raw_request="Block log test")
        transition(task_id, State.TASK_REGISTERED)
        block(task_id, reason="Test block", resume_from=State.TASK_REGISTERED)

        trace = get_trace(task_id)
        block_entry = next((t for t in trace if t["action"] == "blocked"), None)
        assert block_entry is not None

    def test_resume_logged(self, test_phone):
        """Resume events are logged."""
        task_id = create_task(phone=test_phone, raw_request="Resume log test")
        transition(task_id, State.TASK_REGISTERED)
        block(task_id, reason="Blocked", resume_from=State.TASK_REGISTERED)
        resume(task_id, reason="Unblocked")

        trace = get_trace(task_id)
        resume_entry = next((t for t in trace if t["action"] == "resumed"), None)
        assert resume_entry is not None


class TestCanTransitionFunction:
    """Test transition validation function."""

    def test_valid_transitions_from_intake(self):
        """Test valid transitions from INTAKE."""
        assert can_transition(State.INTAKE, State.AWAITING_SCOPE_CONFIRMATION) == True
        assert can_transition(State.INTAKE, State.TASK_REGISTERED) == True
        assert can_transition(State.INTAKE, State.BLOCKED) == True

    def test_invalid_transitions_from_intake(self):
        """Test invalid transitions from INTAKE."""
        assert can_transition(State.INTAKE, State.EXECUTION) == False
        assert can_transition(State.INTAKE, State.ANALYSIS) == False

    def test_self_loop_scope_confirmation(self):
        """Scope confirmation can self-loop."""
        assert can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.AWAITING_SCOPE_CONFIRMATION
        ) == True

    def test_back_transitions_allowed(self):
        """Some back-transitions are allowed."""
        # Analysis can go back to evidence collection
        assert can_transition(State.ANALYSIS, State.EVIDENCE_COLLECTION) == True
        # Plan built can go back to evidence
        assert can_transition(State.PLAN_BUILT, State.EVIDENCE_COLLECTION) == True


class TestStateCategories:
    """Test state category functions."""

    def test_terminal_states(self):
        """Test terminal state detection."""
        assert is_terminal_state(State.CLOSED) == True
        assert is_terminal_state(State.BLOCKED) == True
        assert is_terminal_state(State.INTAKE) == False
        assert is_terminal_state(State.EXECUTION) == False

    def test_active_states(self):
        """Test active state detection."""
        assert is_active_state(State.INTAKE) == True
        assert is_active_state(State.EXECUTION) == True
        assert is_active_state(State.CLOSED) == False
        assert is_active_state(State.BLOCKED) == False


class TestConcurrentTasks:
    """Test concurrent task handling."""

    def test_multiple_active_tasks(self, test_phone):
        """User can have multiple tasks."""
        task1_id = create_task(phone=test_phone, raw_request="Task 1")
        task2_id = create_task(phone=test_phone, raw_request="Task 2")

        task1 = get_task(task1_id)
        task2 = get_task(task2_id)

        assert task1 is not None
        assert task2 is not None
        assert task1_id != task2_id

    def test_get_active_returns_most_recent(self, test_phone):
        """get_active_task returns most recent non-closed task."""
        create_task(phone=test_phone, raw_request="Old task")
        latest_id = create_task(phone=test_phone, raw_request="New task")

        active = get_active_task(test_phone)
        assert active["task_id"] == latest_id

    def test_closed_not_returned_as_active(self, test_phone):
        """Closed tasks are not returned by get_active_task."""
        old_id = create_task(phone=test_phone, raw_request="Will close")
        new_id = create_task(phone=test_phone, raw_request="Will stay open")
        close_task(new_id, reason="Closing newer")

        active = get_active_task(test_phone)
        # Should return old_id since new_id is closed
        assert active is not None
        assert active["state"] != State.CLOSED.value
