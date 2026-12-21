from __future__ import annotations

from workflow.scope_confirmation_models import (
    ScopeConfirmationInput,
    ScopeConfirmationResult,
    build_scope_confirmation_blocked,
    build_scope_confirmation_confirmed,
    build_scope_confirmation_waiting,
)
from workflow.states import AdmissionStatus, RuntimeBlockReason, State


def process_scope_confirmation(data: ScopeConfirmationInput) -> ScopeConfirmationResult:
    """
    Resolve the awaiting_scope_confirmation state.

    Rules:
    - If intake is blocked, remain blocked.
    - If intake was directly accepted with strong resolved scope and no selection is needed,
      move to TASK_REGISTERED.
    - If user selected a valid project, confirm and move to TASK_REGISTERED.
    - If still no valid selection and candidates exist, remain in AWAITING_SCOPE_CONFIRMATION.
    - If no valid candidates exist, block.
    """
    intake = data.intake_result

    if intake.admission_status == AdmissionStatus.BLOCKED:
        return build_scope_confirmation_blocked(
            intake_result=intake,
            reason=RuntimeBlockReason.UNKNOWN_ERROR,
            metadata={"reason": "intake_already_blocked"},
        )

    if intake.scope.project_id and intake.admission_status == AdmissionStatus.ACCEPTED:
        workspace_id = (
            intake.workspace_candidates[0].workspace_id
            if intake.workspace_candidates
            else None
        )
        if workspace_id is None:
            return build_scope_confirmation_blocked(
                intake_result=intake,
                reason=RuntimeBlockReason.CROSS_REPO_AMBIGUITY,
                metadata={"reason": "missing_workspace_candidate"},
            )

        return build_scope_confirmation_confirmed(
            workspace_id=workspace_id,
            project_id=intake.scope.project_id,
            repo_candidates=intake.scope.repo_candidates,
            confidence=intake.scope.confidence,
            reason="direct_intake_acceptance",
            intake_result=intake,
            metadata={"source": "intake_scope"},
        )

    if data.selected_project_id is not None:
        matched_project = _find_project(data.selected_project_id, intake.project_candidates)
        if matched_project is None:
            return build_scope_confirmation_waiting(
                intake_result=intake,
                reason="invalid_project_selection",
                metadata={"selected_project_id": data.selected_project_id},
            )

        workspace_id = data.selected_workspace_id
        if workspace_id is None:
            if intake.workspace_candidates:
                workspace_id = intake.workspace_candidates[0].workspace_id

        if workspace_id is None:
            return build_scope_confirmation_blocked(
                intake_result=intake,
                reason=RuntimeBlockReason.CROSS_REPO_AMBIGUITY,
                metadata={"reason": "missing_workspace_for_selected_project"},
            )

        return build_scope_confirmation_confirmed(
            workspace_id=workspace_id,
            project_id=matched_project.project_id,
            repo_candidates=matched_project.repo_candidates,
            confidence=max(intake.scope.confidence, 0.90),
            reason="user_confirmed_project_selection",
            intake_result=intake,
            metadata={
                "selected_project_id": matched_project.project_id,
                "selected_workspace_id": workspace_id,
                "actor_id": data.actor_id,
            },
        )

    if intake.project_candidates:
        return build_scope_confirmation_waiting(
            intake_result=intake,
            reason="awaiting_user_project_selection",
            metadata={
                "candidate_count": len(intake.project_candidates),
                "admission_status": intake.admission_status.value,
            },
        )

    return build_scope_confirmation_blocked(
        intake_result=intake,
        reason=RuntimeBlockReason.CROSS_REPO_AMBIGUITY,
        metadata={"reason": "no_project_candidates_available"},
    )


def get_post_scope_confirmation_state(result: ScopeConfirmationResult) -> State:
    return result.current_state


def _find_project(project_id: str, project_candidates):
    for project in project_candidates:
        if project.project_id == project_id:
            return project
    return None
