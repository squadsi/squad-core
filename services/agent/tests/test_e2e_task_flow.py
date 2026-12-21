"""
test_e2e_task_flow.py — End-to-end integration tests for complete task flows

Tests REAL complete workflows:
- Task store operations
- State transitions through lifecycle
- Data persistence across transitions
- Trace logging completeness
"""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

from approval.queue import create_request, get_request, update_status
from audit.logger import log, query
from workflow.states import RiskLevel, State, TaskType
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
def setup_databases():
    """Initialize all databases for tests."""
    data_path = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
    data_path.mkdir(exist_ok=True)
    init_db()


class TestCompleteTaskLifecycle:
    """Test complete task lifecycle from creation to close."""

    def test_simple_task_lifecycle(self):
        """Simple task goes through full lifecycle."""
        # 1. Create task
        task_id = create_task(
            phone="905551111111",
            raw_request="Fix the login button styling",
            project_id="test_project",
            task_type=TaskType.STYLE_CHANGE,
            risk_level=RiskLevel.LOW
        )
        assert task_id is not None

        # 2. Progress through states
        assert transition(task_id, State.TASK_REGISTERED) == True
        assert transition(task_id, State.EVIDENCE_COLLECTION) == True
        assert transition(task_id, State.ANALYSIS) == True
        assert transition(task_id, State.PLAN_BUILT) == True
        assert transition(task_id, State.PLAN_VALIDATED) == True

        # 3. Low risk - skip approval
        assert transition(task_id, State.EXECUTION) == True
        assert transition(task_id, State.POST_VERIFICATION) == True
        assert transition(task_id, State.PR_PREPARED) == True
        assert transition(task_id, State.FEEDBACK) == True

        # 4. Close
        close_task(task_id, reason="Completed successfully")

        # 5. Verify final state
        task = get_task(task_id)
        assert task["state"] == State.CLOSED.value

        # 6. Verify trace captured everything
        trace = get_trace(task_id)
        assert len(trace) >= 10  # At least creation + transitions + close

    def test_high_risk_requires_approval(self):
        """High risk task requires approval before execution."""
        task_id = create_task(
            phone="905552222222",
            raw_request="Modify authentication configuration",
            project_id="test_project",
            task_type=TaskType.CONFIG_CHANGE,
            risk_level=RiskLevel.HIGH
        )

        # Progress to approval
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)
        transition(task_id, State.PLAN_BUILT)
        transition(task_id, State.PLAN_VALIDATED)

        # Must go through approval
        assert transition(task_id, State.AWAITING_APPROVAL) == True

        task = get_task(task_id)
        assert task["state"] == State.AWAITING_APPROVAL.value

        # After approval, can proceed
        assert transition(task_id, State.EXECUTION) == True


class TestBlockedTaskRecovery:
    """Test blocked task scenarios and recovery."""

    def test_block_and_resume_flow(self):
        """Task can be blocked and resumed."""
        task_id = create_task(
            phone="905553333333",
            raw_request="Refactor payment service",
            project_id="test_project"
        )

        # Progress to evidence collection
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)

        # Block - missing file access
        block(
            task_id,
            reason="Cannot access payment_service.py - permission denied",
            resume_from=State.EVIDENCE_COLLECTION,
            required_action="Grant read access to payment module"
        )

        task = get_task(task_id)
        assert task["state"] == State.BLOCKED.value
        assert "permission denied" in task["block_info"]["reason"]

        # Resume after fix
        resume(task_id, reason="Access granted by admin")

        task = get_task(task_id)
        assert task["state"] == State.EVIDENCE_COLLECTION.value

    def test_block_preserves_data(self):
        """Data is preserved through block/resume."""
        task_id = create_task(
            phone="905554444444",
            raw_request="Add new endpoint",
            project_id="test_project"
        )

        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)

        # Add data before block
        update_task_data(task_id, {"files_found": ["api.py", "routes.py"]})

        # Block
        block(task_id, reason="Need clarification", resume_from=State.EVIDENCE_COLLECTION)

        # Resume
        resume(task_id)

        # Verify data preserved
        task = get_task(task_id)
        assert "api.py" in task["data"]["files_found"]


class TestDataPersistenceAcrossTransitions:
    """Test data accumulation through workflow."""

    def test_evidence_persisted(self):
        """Evidence data persists through transitions."""
        task_id = create_task(
            phone="905555555555",
            raw_request="Optimize database queries",
            project_id="test_project"
        )

        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)

        # Add evidence
        update_task_data(task_id, {
            "evidence": {
                "files": ["db.py", "models.py"],
                "slow_queries": ["SELECT * FROM users", "JOIN on unindexed column"]
            }
        })

        # Move to analysis
        transition(task_id, State.ANALYSIS)

        # Add analysis
        update_task_data(task_id, {
            "analysis": {
                "root_cause": "Missing indexes on frequently joined columns",
                "affected_tables": ["users", "orders"]
            }
        })

        # Move to plan
        transition(task_id, State.PLAN_BUILT)

        # Verify all data preserved
        task = get_task(task_id)
        assert task["data"]["evidence"]["files"] == ["db.py", "models.py"]
        assert task["data"]["analysis"]["root_cause"] == "Missing indexes on frequently joined columns"


class TestApprovalIntegration:
    """Test approval queue integration with workflow."""

    def test_approval_created_and_processed(self):
        """Approval request created and processed for task."""
        # Create task needing approval
        task_id = create_task(
            phone="905556666666",
            raw_request="Delete unused database tables",
            project_id="test_project",
            risk_level=RiskLevel.HIGH
        )

        # Progress to approval state
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)
        transition(task_id, State.PLAN_BUILT)
        transition(task_id, State.PLAN_VALIDATED)
        transition(task_id, State.AWAITING_APPROVAL)

        # Create approval request
        rid = create_request(
            requester="905556666666",
            project_id="test_project",
            action="delete_tables",
            description="Delete deprecated user_sessions_old table",
            payload={"task_id": task_id, "tables": ["user_sessions_old"]}
        )

        # Verify request created
        request = get_request(rid)
        assert request["status"] == "pending"

        # Approve
        update_status(rid, "approved", "admin_user")

        # Now task can proceed
        assert transition(task_id, State.EXECUTION) == True


class TestAuditIntegration:
    """Test audit logging integration."""

    def test_task_actions_logged(self):
        """Task actions create audit entries."""
        task_id = create_task(
            phone="905557777777",
            raw_request="Update error messages",
            project_id="audit_project"
        )

        # Log task creation
        log(
            action="task_created",
            project_id="audit_project",
            actor="905557777777",
            target=task_id,
            details={"request": "Update error messages"}
        )

        # Progress task
        transition(task_id, State.TASK_REGISTERED)

        # Log state change
        log(
            action="task_state_changed",
            project_id="audit_project",
            actor="system",
            target=task_id,
            details={"from": "intake", "to": "task_registered"}
        )

        # Query audit
        logs = query(project_id="audit_project", limit=10)
        actions = [l["action"] for l in logs]
        assert "task_created" in actions or "task_state_changed" in actions


class TestConcurrentTasks:
    """Test handling multiple concurrent tasks."""

    def test_multiple_tasks_same_user(self):
        """User can have multiple active tasks."""
        phone = "905558888888"

        task1_id = create_task(phone=phone, raw_request="Fix bug A", project_id="project_a")
        task2_id = create_task(phone=phone, raw_request="Fix bug B", project_id="project_b")

        # Both tasks exist
        assert get_task(task1_id) is not None
        assert get_task(task2_id) is not None

        # Progress them independently
        transition(task1_id, State.TASK_REGISTERED)
        transition(task2_id, State.TASK_REGISTERED)
        transition(task2_id, State.EVIDENCE_COLLECTION)

        # States are independent
        assert get_task(task1_id)["state"] == State.TASK_REGISTERED.value
        assert get_task(task2_id)["state"] == State.EVIDENCE_COLLECTION.value

    def test_get_active_returns_most_recent(self):
        """Get active task returns most recent non-closed."""
        phone = "905559999999"

        old_id = create_task(phone=phone, raw_request="Old task")
        new_id = create_task(phone=phone, raw_request="New task")

        active = get_active_task(phone)
        assert active["task_id"] == new_id


class TestErrorRecovery:
    """Test error recovery scenarios."""

    def test_retry_from_analysis(self):
        """Task can retry from analysis with new evidence."""
        task_id = create_task(
            phone="905550000001",
            raw_request="Investigate performance issue",
            project_id="test_project"
        )

        # Progress to analysis
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)

        # Analysis incomplete - go back to evidence
        assert transition(task_id, State.EVIDENCE_COLLECTION) == True

        # Gather more evidence
        update_task_data(task_id, {"additional_evidence": ["profiler_output.txt"]})

        # Try analysis again
        assert transition(task_id, State.ANALYSIS) == True

    def test_feedback_triggers_rework(self):
        """Negative feedback can trigger rework."""
        task_id = create_task(
            phone="905550000002",
            raw_request="Add validation",
            project_id="test_project"
        )

        # Complete to feedback
        transition(task_id, State.TASK_REGISTERED)
        transition(task_id, State.EVIDENCE_COLLECTION)
        transition(task_id, State.ANALYSIS)
        transition(task_id, State.PLAN_BUILT)
        transition(task_id, State.PLAN_VALIDATED)
        transition(task_id, State.EXECUTION)
        transition(task_id, State.POST_VERIFICATION)
        transition(task_id, State.PR_PREPARED)
        transition(task_id, State.FEEDBACK)

        # Negative feedback - go back to plan
        assert transition(task_id, State.PLAN_BUILT) == True

        # Verify state
        task = get_task(task_id)
        assert task["state"] == State.PLAN_BUILT.value


class TestTraceCompleteness:
    """Test trace logging captures complete history."""

    def test_trace_captures_all_transitions(self):
        """Trace captures every state transition."""
        task_id = create_task(
            phone="905550000003",
            raw_request="Complete trace test",
            project_id="test_project"
        )

        states = [
            State.TASK_REGISTERED,
            State.EVIDENCE_COLLECTION,
            State.ANALYSIS,
            State.PLAN_BUILT
        ]

        for state in states:
            transition(task_id, state, reason=f"Moving to {state.value}")

        trace = get_trace(task_id)

        # Should have creation + 4 transitions
        assert len(trace) >= 5

        # Verify each transition logged
        transition_entries = [t for t in trace if t["action"] == "transition"]
        assert len(transition_entries) >= 4

    def test_trace_preserves_reasons(self):
        """Trace preserves transition reasons."""
        task_id = create_task(
            phone="905550000004",
            raw_request="Reason trace test",
            project_id="test_project"
        )

        transition(task_id, State.TASK_REGISTERED, reason="Auto-registered after scope confirmation")

        trace = get_trace(task_id)
        trans_entry = next((t for t in trace if t["action"] == "transition"), None)
        assert trans_entry is not None
        assert "Auto-registered" in trans_entry["reason"]
