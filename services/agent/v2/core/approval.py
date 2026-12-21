"""
v2/core/approval.py — The Single Approval System

ONE approval system. Not four.

Design principles:
1. All approvals go through here — no bypasses
2. Approval is stateless — reads from state machine, doesn't maintain own state
3. Clear approval criteria — explicit rules, no implicit logic
4. Audit trail — every approval/rejection is logged
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .state_machine import State, StateMachine, Task, get_state_machine


class ApprovalType(str, Enum):
    """Types of approval."""
    AUTO = "auto"           # System auto-approved (low risk)
    USER = "user"           # User must approve
    ADMIN = "admin"         # Admin must approve (high risk)
    MULTI = "multi"         # Multiple approvers needed


class RiskLevel(str, Enum):
    """Risk level of a task."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class ApprovalRequirement:
    """What approval is needed for a task."""
    approval_type: ApprovalType
    risk_level: RiskLevel
    reason: str
    required_approvers: list[str] = None  # for MULTI type


@dataclass
class ApprovalDecision:
    """Result of an approval check."""
    approved: bool
    approver: str
    reason: str
    timestamp: str = ""


class ApprovalPolicy:
    """
    Determines what approval is required for a task.

    Override this to customize approval logic.
    """

    # Keywords that trigger high-risk classification
    HIGH_RISK_KEYWORDS = {
        "delete", "remove", "drop", "truncate", "destroy",
        "password", "secret", "key", "token", "credential",
        "production", "prod", "live", "main", "master",
        "database", "db", "migration", "schema",
        "payment", "billing", "price", "subscription",
        "user", "admin", "permission", "role", "auth",
    }

    # File patterns that are high-risk
    HIGH_RISK_PATTERNS = {
        ".env", "config", "secret", "credential",
        "migration", "schema", "docker", "deploy",
        "ci", "cd", "workflow", "pipeline",
    }

    def assess_risk(self, task: Task) -> RiskLevel:
        """Assess the risk level of a task."""
        request_lower = task.request.lower()

        # Check for high-risk keywords
        for keyword in self.HIGH_RISK_KEYWORDS:
            if keyword in request_lower:
                return RiskLevel.HIGH

        # Cross-project tasks are always at least medium risk
        if task.is_cross_project:
            return RiskLevel.MEDIUM

        # Check analysis result for file patterns
        if task.analysis_result:
            analysis_lower = task.analysis_result.lower()
            for pattern in self.HIGH_RISK_PATTERNS:
                if pattern in analysis_lower:
                    return RiskLevel.HIGH

        return RiskLevel.LOW

    def get_requirement(self, task: Task) -> ApprovalRequirement:
        """Determine what approval is required for a task."""
        risk = self.assess_risk(task)

        # Cross-project tasks ALWAYS require user approval
        if task.is_cross_project:
            return ApprovalRequirement(
                approval_type=ApprovalType.USER,
                risk_level=max(risk, RiskLevel.MEDIUM),
                reason="Cross-project tasks require explicit approval",
            )

        # High/Critical risk requires user approval
        if risk in (RiskLevel.HIGH, RiskLevel.CRITICAL):
            return ApprovalRequirement(
                approval_type=ApprovalType.USER,
                risk_level=risk,
                reason="High-risk task requires approval",
            )

        # Low risk can be auto-approved (in autopilot mode)
        if risk == RiskLevel.LOW:
            return ApprovalRequirement(
                approval_type=ApprovalType.AUTO,
                risk_level=risk,
                reason="Low-risk task, auto-approved",
            )

        # Medium risk — user approval in collaborate mode, auto in autopilot
        return ApprovalRequirement(
            approval_type=ApprovalType.USER,
            risk_level=risk,
            reason="Medium-risk task",
        )


class ApprovalManager:
    """
    Manages the approval process for tasks.

    Usage:
        manager = ApprovalManager()

        # Check what approval is needed
        req = manager.get_approval_requirement(task_id)

        # Request approval (moves task to AWAITING_APPROVAL)
        manager.request_approval(task_id, requested_by="system")

        # Approve/Reject
        manager.approve(task_id, approver="user_123", reason="Looks good")
        manager.reject(task_id, rejector="user_123", reason="Too risky")
    """

    def __init__(
        self,
        state_machine: StateMachine = None,
        policy: ApprovalPolicy = None,
    ):
        self.sm = state_machine or get_state_machine()
        self.policy = policy or ApprovalPolicy()

    def get_approval_requirement(self, task_id: str) -> Optional[ApprovalRequirement]:
        """Get the approval requirement for a task."""
        task = self.sm.get_task(task_id)
        if not task:
            return None
        return self.policy.get_requirement(task)

    def needs_approval(self, task_id: str) -> bool:
        """Check if task needs user/admin approval."""
        req = self.get_approval_requirement(task_id)
        if not req:
            return False
        return req.approval_type in (ApprovalType.USER, ApprovalType.ADMIN, ApprovalType.MULTI)

    def can_auto_approve(self, task_id: str) -> bool:
        """Check if task can be auto-approved."""
        req = self.get_approval_requirement(task_id)
        if not req:
            return False
        return req.approval_type == ApprovalType.AUTO

    def request_approval(
        self,
        task_id: str,
        requested_by: str = "system",
    ) -> Task:
        """
        Move task to AWAITING_APPROVAL state.

        The task must be in ANALYSIS_COMPLETE state.
        """
        task = self.sm.get_task_or_raise(task_id)

        if task.state != State.ANALYSIS_COMPLETE:
            raise ValueError(
                f"Task must be in ANALYSIS_COMPLETE state to request approval. "
                f"Current state: {task.state.value}"
            )

        req = self.policy.get_requirement(task)

        return self.sm.transition(
            task_id,
            State.AWAITING_APPROVAL,
            actor=requested_by,
            reason=req.reason,
            metadata={"risk_level": req.risk_level.value}
        )

    def auto_approve_if_allowed(
        self,
        task_id: str,
        user_mode: str = "autopilot",
    ) -> tuple[bool, Optional[Task]]:
        """
        Auto-approve task if allowed by policy and user mode.

        Returns (was_auto_approved, task).
        """
        if user_mode != "autopilot":
            return False, None

        if not self.can_auto_approve(task_id):
            return False, None

        task = self.sm.get_task(task_id)
        if not task or task.state != State.ANALYSIS_COMPLETE:
            return False, None

        # Move to awaiting approval then immediately approve
        self.request_approval(task_id, requested_by="system")
        approved_task = self.sm.approve(task_id, approver="system", reason="Auto-approved (low risk)")

        return True, approved_task

    def approve(
        self,
        task_id: str,
        approver: str,
        reason: str = "",
    ) -> Task:
        """Approve a task."""
        return self.sm.approve(task_id, approver=approver, reason=reason)

    def reject(
        self,
        task_id: str,
        rejector: str,
        reason: str = "",
    ) -> Task:
        """Reject a task."""
        return self.sm.reject(task_id, rejector=rejector, reason=reason)

    def get_pending_for_user(self, user: str) -> list[Task]:
        """Get all tasks pending approval for a user."""
        return self.sm.get_pending_approval(user)

    def format_approval_message(self, task_id: str) -> str:
        """Format a user-friendly approval request message."""
        task = self.sm.get_task(task_id)
        if not task:
            return "Task not found"

        req = self.policy.get_requirement(task)

        risk_emoji = {
            RiskLevel.LOW: "",
            RiskLevel.MEDIUM: "",
            RiskLevel.HIGH: "",
            RiskLevel.CRITICAL: "",
        }

        emoji = risk_emoji.get(req.risk_level, "")

        lines = [
            f"{emoji} *Approval Required*",
            "",
            f"*Task:* {task.request[:200]}",
            f"*Project:* {task.project_name or task.project_id}",
            f"*Risk:* {req.risk_level.value}",
            "",
        ]

        if task.analysis_result:
            # Show truncated analysis
            analysis_preview = task.analysis_result[:500]
            if len(task.analysis_result) > 500:
                analysis_preview += "..."
            lines.append(f"*Analysis:*\n{analysis_preview}")
            lines.append("")

        lines.append("Reply: *Y* to approve | *N* to reject")

        return "\n".join(lines)


# Singleton
_approval_manager: Optional[ApprovalManager] = None


def get_approval_manager() -> ApprovalManager:
    """Get the global approval manager."""
    global _approval_manager
    if _approval_manager is None:
        _approval_manager = ApprovalManager()
    return _approval_manager


def init_approval_manager(
    state_machine: StateMachine = None,
    policy: ApprovalPolicy = None,
) -> ApprovalManager:
    """Initialize the global approval manager."""
    global _approval_manager
    _approval_manager = ApprovalManager(state_machine, policy)
    return _approval_manager
