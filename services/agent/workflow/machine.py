"""
machine.py — Squad Workflow State Machine

Thin orchestration layer. Does NOT replace existing agent logic.
Wraps around existing functions and tracks state transitions.

Usage in main.py:
  from workflow.machine import WorkflowMachine
  wf = WorkflowMachine(phone, channel, chat_id, wa_send)
  task = await wf.start(text, project_id, repos)
  # ... existing logic runs ...
  await wf.advance(State.ANALYSIS, reason="Evidence collected")
"""
from __future__ import annotations

from typing import Callable, Optional

from .risk import approval_required, assess_risk, risk_badge
from .states import State, TaskType
from .task_store import (
    block,
    close_task,
    create_task,
    format_block_msg,
    get_active_task,
    get_task,
    get_trace,
    init_db,
    resume,
    transition,
    update_task_data,
)

# Ensure DB is initialized on import
_db_ready = False


def _ensure_db():
    global _db_ready
    if not _db_ready:
        init_db()
        _db_ready = True


class WorkflowMachine:
    """
    Per-request state machine instance.
    Holds context (phone, channel, send fn) for messaging.
    """

    def __init__(self,
                 phone: str,
                 wa_send: Optional[Callable] = None,
                 channel: str = "web",
                 chat_id: str = ""):
        _ensure_db()
        self.phone = phone
        self.wa_send = wa_send
        self.channel = channel
        self.chat_id = chat_id or phone

    # ── Task lifecycle ────────────────────────────────────────────────

    def get_active(self) -> Optional[dict]:
        return get_active_task(self.phone)

    def start(
        self,
        raw_request: str,
        project_id: str = "",
        repos: list[str] = None,
    ) -> dict:
        """
        Register a new task. Classifies risk automatically.
        Returns the new task dict.
        """
        # task_type must be passed in or detected externally; default UNKNOWN
        _task_type = TaskType.UNKNOWN
        _assessment = assess_risk(raw_request, _task_type)
        task_id = create_task(
            phone=self.phone,
            raw_request=raw_request,
            project_id=project_id,
            repo_scope=repos or [],
            risk_level=_assessment.level,
            task_type=_task_type,
        )
        transition(task_id, State.TASK_REGISTERED,
                   reason="Task classified and registered",
                   artifacts={
                       "risk": _assessment.level.value,
                       "score": _assessment.score,
                       "matched_high": list(_assessment.matched_high_patterns),
                       "matched_critical": list(_assessment.matched_critical_patterns),
                   })
        return get_task(task_id)

    def advance(self, task_id: str, to_state: State,
                reason: str = "", artifacts: dict = None) -> bool:
        return transition(task_id, to_state, reason=reason, artifacts=artifacts)

    def block_task(self, task_id: str, reason: str,
                   resume_from: State, required_action: str = "",
                   artifacts: dict = None) -> bool:
        return block(task_id, reason, resume_from, required_action, artifacts)

    def resume_task(self, task_id: str, reason: str = "Resumed by user") -> bool:
        return resume(task_id, reason, actor="user")

    def close(self, task_id: str, reason: str = "completed"):
        close_task(task_id, reason)

    def patch(self, task_id: str, data: dict):
        update_task_data(task_id, data)

    # ── State queries ─────────────────────────────────────────────────

    def current_state(self, task_id: str) -> Optional[State]:
        task = get_task(task_id)
        if not task:
            return None
        return State(task["state"])

    def is_blocked(self, task_id: str) -> bool:
        return self.current_state(task_id) == State.BLOCKED

    def needs_approval(self, task_id: str) -> bool:
        task = get_task(task_id)
        if not task:
            return False
        # Use stored risk_level first (respects what was saved at registration)
        stored_risk = task.get("risk_level", "")
        if stored_risk in ("high", "critical"):
            return True
        if stored_risk in ("low", "medium"):
            return False
        # Fallback: re-assess from raw_request
        _assessment = assess_risk(task.get("raw_request", ""), TaskType(task["task_type"]))
        return approval_required(_assessment)

    def get_block_info(self, task_id: str) -> Optional[dict]:
        task = get_task(task_id)
        if not task:
            return None
        return task.get("block_info")

    def get_task(self, task_id: str) -> dict | None:
        return get_task(task_id)

    def get_trace(self, task_id: str) -> list[dict]:
        return get_trace(task_id)

    # ── Risk helpers ──────────────────────────────────────────────────

    def risk_badge(self, task_id: str) -> str:
        task = get_task(task_id)
        if not task:
            return ""
        ttype = TaskType(task["task_type"])
        _assessment = assess_risk(task.get("raw_request", ""), ttype)
        return risk_badge(_assessment, ttype)

    # ── Messaging helpers ─────────────────────────────────────────────

    async def send(self, text: str):
        if self.wa_send:
            await self.wa_send(self.phone, text,
                               channel=self.channel,
                               chat_id=self.chat_id)

    async def send_block(self, task_id: str):
        task = get_task(task_id)
        if task:
            await self.send(format_block_msg(task))

    async def send_state(self, task_id: str):
        task = get_task(task_id)
        if not task:
            return
        state = task["state"]
        risk = self.risk_badge(task_id)
        await self.send(
            f"📊 *Task Status*\n\n"
            f"ID: `{task_id}`\n"
            f"State: `{state}`\n"
            f"Risk: {risk}"
        )


# ── Convenience: get or create machine for a phone ───────────────────

def get_machine(phone: str, wa_send=None, channel="web", chat_id="") -> WorkflowMachine:
    _ensure_db()
    return WorkflowMachine(phone, wa_send=wa_send, channel=channel, chat_id=chat_id)
