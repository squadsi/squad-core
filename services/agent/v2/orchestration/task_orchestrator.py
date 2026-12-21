"""
v2/orchestration/task_orchestrator.py — The Central Coordinator

One orchestrator that handles the complete task lifecycle.
No nested async functions. No scattered handlers.

Flow:
    receive_task() → analyze() → request_approval() → [wait for user] → execute() → complete()

Design principles:
1. Orchestrator is stateless — reads from state machine
2. Each phase is a separate method — testable in isolation
3. No inline business logic — delegate to specialized services
4. Clear error handling — fail loud, not silent
"""

from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Optional

from ..core.approval import ApprovalManager, get_approval_manager
from ..core.state_machine import State, StateMachine, Task, TransitionError, get_state_machine


class TaskResult(str, Enum):
    """Result of a task operation."""
    SUCCESS = "success"
    PENDING_APPROVAL = "pending_approval"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class OrchestratorResult:
    """Result of an orchestrator operation."""
    result: TaskResult
    task: Optional[Task]
    message: str
    data: dict = None

    def is_success(self) -> bool:
        return self.result == TaskResult.SUCCESS

    def is_pending(self) -> bool:
        return self.result == TaskResult.PENDING_APPROVAL


# Type aliases for callbacks
AnalyzerFunc = Callable[[Task], Awaitable[str]]
ExecutorFunc = Callable[[Task], Awaitable[str]]
NotifyFunc = Callable[[str, str], Awaitable[None]]  # (user, message)


class TaskOrchestrator:
    """
    Orchestrates the complete task lifecycle.

    Usage:
        orchestrator = TaskOrchestrator(
            analyzer=my_analyzer,
            executor=my_executor,
            notify=my_notifier,
        )

        # Start a new task
        result = await orchestrator.start_task(
            owner="123",
            project_id="proj_1",
            request="fix the bug",
        )

        # Handle user approval
        result = await orchestrator.handle_approval(task_id, approved=True, approver="123")

        # Or use the unified handler
        result = await orchestrator.handle_message(owner="123", message="Y")
    """

    def __init__(
        self,
        analyzer: AnalyzerFunc,
        executor: ExecutorFunc,
        notify: NotifyFunc,
        state_machine: StateMachine = None,
        approval_manager: ApprovalManager = None,
        user_mode_getter: Callable[[str], str] = None,
    ):
        self.analyzer = analyzer
        self.executor = executor
        self.notify = notify
        self.sm = state_machine or get_state_machine()
        self.approval = approval_manager or get_approval_manager()
        self.get_user_mode = user_mode_getter or (lambda _: "collaborate")

    async def start_task(
        self,
        owner: str,
        project_id: str,
        request: str,
        project_name: str = "",
        workspace_id: str = "",
        is_cross_project: bool = False,
    ) -> OrchestratorResult:
        """
        Start a new task.

        Creates task, runs analysis, and either:
        - Auto-approves and executes (autopilot + low risk)
        - Requests approval (collaborate or high risk)
        """
        # Create task
        task = self.sm.create_task(
            owner=owner,
            project_id=project_id,
            request=request,
            project_name=project_name,
            workspace_id=workspace_id,
            is_cross_project=is_cross_project,
        )

        # Run analysis
        try:
            result = await self._run_analysis(task.id)
            if not result.is_success():
                return result
        except Exception as e:
            self.sm.fail(task.id, str(e))
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=self.sm.get_task(task.id),
                message=f"Analysis failed: {e}",
            )

        # Check approval
        task = self.sm.get_task(task.id)
        user_mode = self.get_user_mode(owner)

        # Try auto-approve
        was_auto, _ = self.approval.auto_approve_if_allowed(task.id, user_mode)
        if was_auto:
            # Auto-approved, proceed to execution
            return await self._run_execution(task.id)

        # Needs manual approval
        self.approval.request_approval(task.id, requested_by="system")
        task = self.sm.get_task(task.id)

        # Notify user
        approval_msg = self.approval.format_approval_message(task.id)
        await self.notify(owner, approval_msg)

        return OrchestratorResult(
            result=TaskResult.PENDING_APPROVAL,
            task=task,
            message="Awaiting approval",
        )

    async def _run_analysis(self, task_id: str) -> OrchestratorResult:
        """Run the analysis phase."""
        task = self.sm.get_task_or_raise(task_id)

        # Transition to analyzing
        self.sm.transition(task_id, State.ANALYZING, actor="system", reason="Starting analysis")

        # Notify user
        await self.notify(task.owner, f"Analyzing *{task.project_name or task.project_id}*...")

        # Run analyzer
        analysis_result = await self.analyzer(task)

        if not analysis_result or not analysis_result.strip():
            self.sm.fail(task_id, "Analysis returned empty result")
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=self.sm.get_task(task_id),
                message="Analysis failed: empty result",
            )

        # Transition to analysis complete
        self.sm.transition(
            task_id, State.ANALYSIS_COMPLETE,
            actor="system",
            reason="Analysis completed",
            metadata={"analysis_result": analysis_result}
        )

        return OrchestratorResult(
            result=TaskResult.SUCCESS,
            task=self.sm.get_task(task_id),
            message="Analysis complete",
        )

    async def _run_execution(self, task_id: str) -> OrchestratorResult:
        """Run the execution phase."""
        task = self.sm.get_task_or_raise(task_id)

        # Verify state allows execution
        if task.state not in (State.APPROVED, State.AWAITING_APPROVAL):
            # If in AWAITING_APPROVAL, this means auto-approve path
            if task.state == State.AWAITING_APPROVAL:
                # Should not happen, but handle gracefully
                pass
            else:
                return OrchestratorResult(
                    result=TaskResult.FAILED,
                    task=task,
                    message=f"Cannot execute: task is in {task.state.value} state",
                )

        # Transition to executing
        self.sm.transition(task_id, State.EXECUTING, actor="system", reason="Starting execution")

        # Notify user
        await self.notify(task.owner, f"Executing changes for *{task.project_name or task.project_id}*...")

        try:
            # Run executor
            execution_result = await self.executor(task)

            # Transition to completed
            self.sm.transition(
                task_id, State.COMPLETED,
                actor="system",
                reason="Execution completed",
                metadata={"execution_result": execution_result}
            )

            # Notify user
            await self.notify(task.owner, f"Task completed!\n\n{execution_result[:500]}")

            return OrchestratorResult(
                result=TaskResult.SUCCESS,
                task=self.sm.get_task(task_id),
                message="Execution complete",
                data={"execution_result": execution_result},
            )

        except Exception as e:
            self.sm.fail(task_id, str(e))
            await self.notify(task.owner, f"Execution failed: {e}")
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=self.sm.get_task(task_id),
                message=f"Execution failed: {e}",
            )

    async def handle_approval(
        self,
        task_id: str,
        approved: bool,
        approver: str,
        reason: str = "",
    ) -> OrchestratorResult:
        """Handle user approval/rejection of a task."""
        task = self.sm.get_task(task_id)
        if not task:
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=None,
                message="Task not found",
            )

        if task.state != State.AWAITING_APPROVAL:
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=task,
                message=f"Task is not awaiting approval (state: {task.state.value})",
            )

        if approved:
            self.approval.approve(task_id, approver=approver, reason=reason)
            return await self._run_execution(task_id)
        else:
            self.approval.reject(task_id, rejector=approver, reason=reason)
            await self.notify(task.owner, "Task rejected.")
            return OrchestratorResult(
                result=TaskResult.REJECTED,
                task=self.sm.get_task(task_id),
                message="Task rejected",
            )

    async def handle_message(
        self,
        owner: str,
        message: str,
    ) -> Optional[OrchestratorResult]:
        """
        Handle a user message.

        Checks if user has pending approvals and handles Y/N responses.
        Returns None if message is not an approval response.
        """
        message_clean = message.strip().lower()

        # Check for approval responses
        if message_clean not in ("y", "yes", "n", "no", "", ""):
            return None

        # Find pending approval for this user
        pending = self.approval.get_pending_for_user(owner)
        if not pending:
            return None

        # Handle most recent pending task
        task = pending[0]
        approved = message_clean in ("y", "yes", "")

        return await self.handle_approval(
            task.id,
            approved=approved,
            approver=owner,
            reason=f"User responded: {message}",
        )

    async def cancel_task(self, task_id: str, canceller: str, reason: str = "") -> OrchestratorResult:
        """Cancel a task."""
        try:
            task = self.sm.cancel(task_id, actor=canceller, reason=reason)
            return OrchestratorResult(
                result=TaskResult.CANCELLED,
                task=task,
                message="Task cancelled",
            )
        except TransitionError as e:
            return OrchestratorResult(
                result=TaskResult.FAILED,
                task=self.sm.get_task(task_id),
                message=str(e),
            )

    def get_task_status(self, task_id: str) -> Optional[dict]:
        """Get current status of a task."""
        task = self.sm.get_task(task_id)
        if not task:
            return None

        return {
            "id": task.id,
            "state": task.state.value,
            "request": task.request[:100],
            "project": task.project_name or task.project_id,
            "created_at": task.created_at.isoformat(),
            "updated_at": task.updated_at.isoformat(),
            "has_analysis": bool(task.analysis_result),
            "has_execution": bool(task.execution_result),
            "error": task.error,
        }
