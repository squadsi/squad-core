"""
v2/handlers/message.py — thin chat message handler

This handler is THIN. It only:
1. Parses incoming messages
2. Routes to the orchestrator
3. Formats responses

NO business logic here. All logic is in the orchestrator.
"""

from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from ..core.approval import get_approval_manager
from ..core.state_machine import get_state_machine
from ..orchestration.task_orchestrator import (
    TaskOrchestrator,
    TaskResult,
)


@dataclass
class InboundMessage:
    """Parsed inbound chat message."""
    phone: str
    text: str
    channel: str = "web"
    chat_id: str = ""


@dataclass
class HandlerResponse:
    """Response to send back."""
    text: Optional[str]
    should_reply: bool = True


class MessageHandler:
    """
    Handles WhatsApp messages using v2 orchestrator.

    Usage:
        handler = MessageHandler(
            orchestrator=orchestrator,
            project_resolver=my_resolver,
        )

        response = await handler.handle(message)
        if response.should_reply:
            await wa_send(message.phone, response.text)
    """

    def __init__(
        self,
        orchestrator: TaskOrchestrator,
        project_resolver: Callable[[str, str], dict],  # (phone, message) -> project
        send_func: Callable[[str, str, str, str], Awaitable[None]] = None,  # wa_send
    ):
        self.orchestrator = orchestrator
        self.resolve_project = project_resolver
        self.send = send_func

    async def handle(self, message: InboundMessage) -> HandlerResponse:
        """
        Handle an incoming WhatsApp message.

        Returns response to send, or None if no response needed.
        """
        text = message.text.strip()
        phone = message.phone

        # 1. Check for approval response (Y/N)
        approval_result = await self._handle_approval_response(phone, text)
        if approval_result:
            return approval_result

        # 2. Check for cancel command
        if text.lower() in ("cancel", "stop", "no", "n", "x"):
            return await self._handle_cancel(phone)

        # 3. Check for status command
        if text.lower() in ("status", "?"):
            return await self._handle_status(phone)

        # 4. New task
        return await self._handle_new_task(message)

    async def _handle_approval_response(
        self,
        phone: str,
        text: str,
    ) -> Optional[HandlerResponse]:
        """Handle Y/N approval responses."""
        text_lower = text.lower()

        # Check if this is an approval response
        is_yes = text_lower in ("y", "yes", "ok", "approve", "") or text.startswith("")
        is_no = text_lower in ("n", "no", "reject", "") or text.startswith("")

        if not is_yes and not is_no:
            return None

        # Check for pending approval
        pending = get_approval_manager().get_pending_for_user(phone)
        if not pending:
            return None  # No pending approval, not an approval response

        task = pending[0]

        result = await self.orchestrator.handle_approval(
            task_id=task.id,
            approved=is_yes,
            approver=phone,
            reason=f"User responded: {text}",
        )

        if result.result == TaskResult.REJECTED:
            return HandlerResponse(text="Cancelled.")

        if result.result == TaskResult.SUCCESS:
            return HandlerResponse(
                text=f"Done!\n\n{result.data.get('execution_result', '')[:500] if result.data else ''}",
            )

        if result.result == TaskResult.FAILED:
            return HandlerResponse(text=f"Failed: {result.message}")

        return HandlerResponse(text=result.message)

    async def _handle_cancel(self, phone: str) -> HandlerResponse:
        """Cancel current task."""
        # Find active task for user
        sm = get_state_machine()
        tasks = sm.get_tasks_by_owner(phone)
        active = [t for t in tasks if t.state.value not in ("completed", "failed", "cancelled", "rejected")]

        if not active:
            return HandlerResponse(text="Nothing to cancel.")

        task = active[0]
        await self.orchestrator.cancel_task(task.id, canceller=phone, reason="User cancelled")
        return HandlerResponse(text="Cancelled.")

    async def _handle_status(self, phone: str) -> HandlerResponse:
        """Get status of current task."""
        sm = get_state_machine()
        tasks = sm.get_tasks_by_owner(phone)
        active = [t for t in tasks if t.state.value not in ("completed", "failed", "cancelled", "rejected")]

        if not active:
            return HandlerResponse(text="No active tasks.")

        task = active[0]
        status = self.orchestrator.get_task_status(task.id)

        return HandlerResponse(
            text=f"*Task:* {status['request']}\n"
                 f"*State:* {status['state']}\n"
                 f"*Project:* {status['project']}"
        )

    async def _handle_new_task(self, message: InboundMessage) -> HandlerResponse:
        """Handle a new task request."""
        # Resolve project for this user/message
        project = self.resolve_project(message.phone, message.text)

        if not project:
            return HandlerResponse(text="Could not determine which project this is for.")

        result = await self.orchestrator.start_task(
            owner=message.phone,
            project_id=project.get("id", ""),
            request=message.text,
            project_name=project.get("name", ""),
            workspace_id=project.get("workspace_id", ""),
            is_cross_project=project.get("is_cross_project", False),
        )

        if result.result == TaskResult.PENDING_APPROVAL:
            # Approval message already sent by orchestrator
            return HandlerResponse(text=None, should_reply=False)

        if result.result == TaskResult.SUCCESS:
            return HandlerResponse(
                text=f"Done!\n\n{result.data.get('execution_result', '')[:500] if result.data else ''}",
            )

        if result.result == TaskResult.FAILED:
            return HandlerResponse(text=f"Failed: {result.message}")

        return HandlerResponse(text=result.message)


def create_v2_handler(
    analyzer_func: Callable,
    executor_func: Callable,
    notify_func: Callable,
    project_resolver: Callable,
) -> MessageHandler:
    """
    Factory function to create a v2 message handler.

    Args:
        analyzer_func: async (task) -> analysis_result
        executor_func: async (task) -> execution_result
        notify_func: async (phone, message) -> None
        project_resolver: (phone, message) -> project_dict
    """
    orchestrator = TaskOrchestrator(
        analyzer=analyzer_func,
        executor=executor_func,
        notify=notify_func,
    )

    return MessageHandler(
        orchestrator=orchestrator,
        project_resolver=project_resolver,
    )
