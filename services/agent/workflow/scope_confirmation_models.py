from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from workflow.intake_models import IntakeResult, ProjectCandidate, WorkspaceCandidate
from workflow.states import RuntimeBlockReason, State


@dataclass(frozen=True)
class ScopeConfirmationInput:
    intake_result: IntakeResult
    selected_workspace_id: str | None = None
    selected_project_id: str | None = None
    actor_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConfirmedScope:
    workspace_id: str | None
    project_id: str | None
    repo_candidates: tuple[str, ...] = field(default_factory=tuple)
    confidence: float = 0.0
    reason: str = ""


@dataclass(frozen=True)
class ScopeConfirmationResult:
    current_state: State
    confirmed_scope: ConfirmedScope
    needs_user_action: bool
    block_reason: RuntimeBlockReason | None = None
    workspace_candidates: tuple[WorkspaceCandidate, ...] = field(default_factory=tuple)
    project_candidates: tuple[ProjectCandidate, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_confirmed(self) -> bool:
        return self.current_state == State.TASK_REGISTERED and self.confirmed_scope.project_id is not None

    @property
    def is_blocked(self) -> bool:
        return self.current_state == State.BLOCKED

    @property
    def is_waiting(self) -> bool:
        return self.current_state == State.AWAITING_SCOPE_CONFIRMATION


def build_confirmed_scope(
    *,
    workspace_id: str | None,
    project_id: str | None,
    repo_candidates: tuple[str, ...] = (),
    confidence: float = 0.0,
    reason: str = "",
) -> ConfirmedScope:
    return ConfirmedScope(
        workspace_id=workspace_id,
        project_id=project_id,
        repo_candidates=repo_candidates,
        confidence=confidence,
        reason=reason,
    )


def build_scope_confirmation_waiting(
    *,
    intake_result: IntakeResult,
    reason: str,
    metadata: dict[str, Any] | None = None,
) -> ScopeConfirmationResult:
    return ScopeConfirmationResult(
        current_state=State.AWAITING_SCOPE_CONFIRMATION,
        confirmed_scope=build_confirmed_scope(
            workspace_id=(
                intake_result.workspace_candidates[0].workspace_id
                if intake_result.workspace_candidates
                else None
            ),
            project_id=None,
            repo_candidates=(),
            confidence=intake_result.scope.confidence,
            reason=reason,
        ),
        needs_user_action=True,
        block_reason=None,
        workspace_candidates=intake_result.workspace_candidates,
        project_candidates=intake_result.project_candidates,
        metadata=metadata or {},
    )


def build_scope_confirmation_blocked(
    *,
    intake_result: IntakeResult,
    reason: RuntimeBlockReason,
    metadata: dict[str, Any] | None = None,
) -> ScopeConfirmationResult:
    return ScopeConfirmationResult(
        current_state=State.BLOCKED,
        confirmed_scope=build_confirmed_scope(
            workspace_id=(
                intake_result.workspace_candidates[0].workspace_id
                if intake_result.workspace_candidates
                else None
            ),
            project_id=None,
            repo_candidates=(),
            confidence=intake_result.scope.confidence,
            reason=reason.value,
        ),
        needs_user_action=False,
        block_reason=reason,
        workspace_candidates=intake_result.workspace_candidates,
        project_candidates=intake_result.project_candidates,
        metadata=metadata or {},
    )


def build_scope_confirmation_confirmed(
    *,
    workspace_id: str,
    project_id: str,
    repo_candidates: tuple[str, ...],
    confidence: float,
    reason: str,
    intake_result: IntakeResult,
    metadata: dict[str, Any] | None = None,
) -> ScopeConfirmationResult:
    return ScopeConfirmationResult(
        current_state=State.TASK_REGISTERED,
        confirmed_scope=build_confirmed_scope(
            workspace_id=workspace_id,
            project_id=project_id,
            repo_candidates=repo_candidates,
            confidence=confidence,
            reason=reason,
        ),
        needs_user_action=False,
        block_reason=None,
        workspace_candidates=intake_result.workspace_candidates,
        project_candidates=intake_result.project_candidates,
        metadata=metadata or {},
    )
