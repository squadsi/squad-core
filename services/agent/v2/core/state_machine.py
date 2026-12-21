"""
v2/core/state_machine.py — The Single Source of Truth

This state machine is THE authority. No bypasses. No exceptions.
Every state transition must go through here.

Design principles:
1. States are explicit — no implicit "pending_*" metadata
2. Transitions are validated — invalid transitions raise errors
3. Guards are enforced — conditions must be met before transition
4. History is preserved — every transition is logged
5. Persistence is immediate — no in-memory-only states
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Optional


class State(str, Enum):
    """
    Task lifecycle states.

    Flow:
        CREATED → ANALYZING → ANALYSIS_COMPLETE → AWAITING_APPROVAL → EXECUTING → COMPLETED
                                                         ↓
                                                     REJECTED

        Any state can → FAILED or CANCELLED
    """
    # Initial
    CREATED = "created"

    # Analysis phase
    ANALYZING = "analyzing"
    ANALYSIS_COMPLETE = "analysis_complete"

    # Approval phase (MANDATORY for all write operations)
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"

    # Execution phase
    EXECUTING = "executing"
    COMPLETED = "completed"

    # Terminal states
    FAILED = "failed"
    CANCELLED = "cancelled"


# Valid state transitions — if not in this map, transition is ILLEGAL
VALID_TRANSITIONS: dict[State, set[State]] = {
    State.CREATED: {State.ANALYZING, State.CANCELLED, State.FAILED},
    State.ANALYZING: {State.ANALYSIS_COMPLETE, State.FAILED, State.CANCELLED},
    State.ANALYSIS_COMPLETE: {State.AWAITING_APPROVAL, State.CANCELLED, State.FAILED},
    State.AWAITING_APPROVAL: {State.APPROVED, State.REJECTED, State.CANCELLED},
    State.APPROVED: {State.EXECUTING, State.CANCELLED, State.FAILED},
    State.REJECTED: set(),  # Terminal
    State.EXECUTING: {State.COMPLETED, State.FAILED, State.CANCELLED},
    State.COMPLETED: set(),  # Terminal
    State.FAILED: set(),  # Terminal
    State.CANCELLED: set(),  # Terminal
}


class TransitionError(Exception):
    """Raised when an invalid state transition is attempted."""
    def __init__(self, task_id: str, from_state: State, to_state: State, reason: str = ""):
        self.task_id = task_id
        self.from_state = from_state
        self.to_state = to_state
        self.reason = reason
        super().__init__(
            f"Invalid transition: {from_state.value} → {to_state.value} "
            f"for task {task_id}. {reason}"
        )


class GuardError(Exception):
    """Raised when a transition guard condition is not met."""
    def __init__(self, task_id: str, guard_name: str, reason: str):
        self.task_id = task_id
        self.guard_name = guard_name
        self.reason = reason
        super().__init__(f"Guard '{guard_name}' failed for task {task_id}: {reason}")


@dataclass
class TransitionRecord:
    """Immutable record of a state transition."""
    from_state: State
    to_state: State
    timestamp: datetime
    actor: str  # who triggered (user phone, system, etc.)
    reason: str
    metadata: dict = field(default_factory=dict)


@dataclass
class Task:
    """
    A task in the system.

    Immutable except through state machine transitions.
    """
    id: str
    owner: str  # phone number or user ID
    project_id: str
    request: str  # original user request
    state: State
    created_at: datetime
    updated_at: datetime

    # Phase outputs (populated as task progresses)
    analysis_result: Optional[str] = None
    approval_decision: Optional[str] = None  # "approved" | "rejected"
    approver: Optional[str] = None
    execution_result: Optional[str] = None
    error: Optional[str] = None

    # Metadata
    project_name: str = ""
    workspace_id: str = ""
    is_cross_project: bool = False
    parent_task_id: Optional[str] = None  # for sub-tasks

    # History
    history: list[TransitionRecord] = field(default_factory=list)


# Type for guard functions
Guard = Callable[[Task], tuple[bool, str]]


def guard_has_analysis(task: Task) -> tuple[bool, str]:
    """Task must have analysis result before approval."""
    if task.analysis_result:
        return True, ""
    return False, "Analysis result is required before requesting approval"


def guard_has_approval(task: Task) -> tuple[bool, str]:
    """Task must be approved before execution."""
    if task.approval_decision == "approved":
        return True, ""
    return False, "Task must be approved before execution"


# Guards that must pass for specific transitions
TRANSITION_GUARDS: dict[tuple[State, State], list[Guard]] = {
    (State.ANALYSIS_COMPLETE, State.AWAITING_APPROVAL): [guard_has_analysis],
    (State.APPROVED, State.EXECUTING): [guard_has_approval],
}


class StateMachine:
    """
    The state machine that controls all task lifecycle.

    Usage:
        sm = StateMachine(storage)
        task = sm.create_task(owner="123", project_id="proj_1", request="fix bug")
        sm.transition(task.id, State.ANALYZING, actor="system")
        sm.transition(task.id, State.ANALYSIS_COMPLETE, actor="system",
                      metadata={"analysis": "..."})
    """

    def __init__(self, storage: "TaskStorage"):
        self.storage = storage

    def create_task(
        self,
        owner: str,
        project_id: str,
        request: str,
        project_name: str = "",
        workspace_id: str = "",
        is_cross_project: bool = False,
        parent_task_id: str = None,
    ) -> Task:
        """Create a new task in CREATED state."""
        now = datetime.now(timezone.utc)
        task = Task(
            id=str(uuid.uuid4()),
            owner=owner,
            project_id=project_id,
            request=request,
            state=State.CREATED,
            created_at=now,
            updated_at=now,
            project_name=project_name,
            workspace_id=workspace_id,
            is_cross_project=is_cross_project,
            parent_task_id=parent_task_id,
            history=[
                TransitionRecord(
                    from_state=State.CREATED,
                    to_state=State.CREATED,
                    timestamp=now,
                    actor="system",
                    reason="Task created",
                )
            ],
        )
        self.storage.save(task)
        return task

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID."""
        return self.storage.get(task_id)

    def get_task_or_raise(self, task_id: str) -> Task:
        """Get task by ID, raise if not found."""
        task = self.storage.get(task_id)
        if not task:
            raise ValueError(f"Task not found: {task_id}")
        return task

    def current_state(self, task_id: str) -> Optional[State]:
        """Get current state of a task."""
        task = self.storage.get(task_id)
        return task.state if task else None

    def can_transition(self, task_id: str, to_state: State) -> tuple[bool, str]:
        """
        Check if transition is valid without performing it.
        Returns (can_transition, reason_if_not).
        """
        task = self.storage.get(task_id)
        if not task:
            return False, "Task not found"

        # Check if transition is valid
        valid_next = VALID_TRANSITIONS.get(task.state, set())
        if to_state not in valid_next:
            return False, f"Cannot transition from {task.state.value} to {to_state.value}"

        # Check guards
        guards = TRANSITION_GUARDS.get((task.state, to_state), [])
        for guard in guards:
            ok, reason = guard(task)
            if not ok:
                return False, reason

        return True, ""

    def transition(
        self,
        task_id: str,
        to_state: State,
        actor: str,
        reason: str = "",
        metadata: dict = None,
    ) -> Task:
        """
        Transition task to new state.

        Raises:
            TransitionError: If transition is invalid
            GuardError: If guard condition not met
        """
        task = self.get_task_or_raise(task_id)
        from_state = task.state

        # Validate transition
        valid_next = VALID_TRANSITIONS.get(from_state, set())
        if to_state not in valid_next:
            raise TransitionError(
                task_id, from_state, to_state,
                f"Valid transitions from {from_state.value}: {[s.value for s in valid_next]}"
            )

        # Check guards
        guards = TRANSITION_GUARDS.get((from_state, to_state), [])
        for guard in guards:
            ok, guard_reason = guard(task)
            if not ok:
                raise GuardError(task_id, guard.__name__, guard_reason)

        # Apply transition
        now = datetime.now(timezone.utc)
        task.state = to_state
        task.updated_at = now

        # Apply metadata updates
        if metadata:
            if "analysis_result" in metadata:
                task.analysis_result = metadata["analysis_result"]
            if "approval_decision" in metadata:
                task.approval_decision = metadata["approval_decision"]
            if "approver" in metadata:
                task.approver = metadata["approver"]
            if "execution_result" in metadata:
                task.execution_result = metadata["execution_result"]
            if "error" in metadata:
                task.error = metadata["error"]

        # Record history
        task.history.append(TransitionRecord(
            from_state=from_state,
            to_state=to_state,
            timestamp=now,
            actor=actor,
            reason=reason,
            metadata=metadata or {},
        ))

        # Persist
        self.storage.save(task)

        return task

    def approve(self, task_id: str, approver: str, reason: str = "") -> Task:
        """Convenience method to approve a task."""
        task = self.get_task_or_raise(task_id)
        if task.state != State.AWAITING_APPROVAL:
            raise TransitionError(
                task_id, task.state, State.APPROVED,
                "Task must be in AWAITING_APPROVAL state to approve"
            )
        return self.transition(
            task_id, State.APPROVED, actor=approver,
            reason=reason or "Approved by user",
            metadata={"approval_decision": "approved", "approver": approver}
        )

    def reject(self, task_id: str, rejector: str, reason: str = "") -> Task:
        """Convenience method to reject a task."""
        task = self.get_task_or_raise(task_id)
        if task.state != State.AWAITING_APPROVAL:
            raise TransitionError(
                task_id, task.state, State.REJECTED,
                "Task must be in AWAITING_APPROVAL state to reject"
            )
        return self.transition(
            task_id, State.REJECTED, actor=rejector,
            reason=reason or "Rejected by user",
            metadata={"approval_decision": "rejected", "approver": rejector}
        )

    def fail(self, task_id: str, error: str, actor: str = "system") -> Task:
        """Mark task as failed."""
        return self.transition(
            task_id, State.FAILED, actor=actor,
            reason=f"Task failed: {error[:200]}",
            metadata={"error": error}
        )

    def cancel(self, task_id: str, actor: str, reason: str = "") -> Task:
        """Cancel a task."""
        return self.transition(
            task_id, State.CANCELLED, actor=actor,
            reason=reason or "Cancelled by user"
        )

    def get_tasks_by_owner(self, owner: str) -> list[Task]:
        """Get all tasks for an owner."""
        return self.storage.get_by_owner(owner)

    def get_pending_approval(self, owner: str) -> list[Task]:
        """Get tasks awaiting approval for an owner."""
        return [
            t for t in self.storage.get_by_owner(owner)
            if t.state == State.AWAITING_APPROVAL
        ]


class TaskStorage:
    """
    Abstract storage interface.
    Implement with PostgreSQL, SQLite, or Redis.
    """

    def save(self, task: Task) -> None:
        raise NotImplementedError

    def get(self, task_id: str) -> Optional[Task]:
        raise NotImplementedError

    def get_by_owner(self, owner: str) -> list[Task]:
        raise NotImplementedError

    def delete(self, task_id: str) -> None:
        raise NotImplementedError


class InMemoryStorage(TaskStorage):
    """In-memory storage for testing."""

    def __init__(self):
        self._tasks: dict[str, Task] = {}

    def save(self, task: Task) -> None:
        self._tasks[task.id] = task

    def get(self, task_id: str) -> Optional[Task]:
        return self._tasks.get(task_id)

    def get_by_owner(self, owner: str) -> list[Task]:
        return [t for t in self._tasks.values() if t.owner == owner]

    def delete(self, task_id: str) -> None:
        self._tasks.pop(task_id, None)


# Singleton for easy access (will be initialized with proper storage)
_state_machine: Optional[StateMachine] = None


def get_state_machine() -> StateMachine:
    """Get the global state machine instance."""
    global _state_machine
    if _state_machine is None:
        # Default to in-memory for now, will be replaced with DB storage
        _state_machine = StateMachine(InMemoryStorage())
    return _state_machine


def init_state_machine(storage: TaskStorage) -> StateMachine:
    """Initialize the global state machine with proper storage."""
    global _state_machine
    _state_machine = StateMachine(storage)
    return _state_machine
