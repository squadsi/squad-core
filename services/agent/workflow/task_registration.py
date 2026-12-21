from __future__ import annotations

from uuid import uuid4

from workflow.scope_confirmation_models import ScopeConfirmationResult
from workflow.states import State
from workflow.task_registration_models import (
    RegisteredTask,
    TaskRegistrationInput,
    TaskRegistrationResult,
    TaskSeed,
)


def register_task(data: TaskRegistrationInput) -> TaskRegistrationResult:
    """
    Convert a resolved intake/scope result into an official registered task.

    Responsibilities:
    - validate readiness for registration
    - build TaskSeed
    - generate task_id
    - build RegisteredTask
    - return next_state = TASK_REGISTERED

    Intentionally stateless — no DB writes here.
    Persistence happens in the outer service layer (task_repository / task_registrar).
    """
    readiness_error = _validate_registration_readiness(data)
    if readiness_error is not None:
        return TaskRegistrationResult(
            registered_task=None,
            next_state=State.BLOCKED,
            success=False,
            error=readiness_error,
            metadata={"reason": readiness_error},
        )

    task_seed = _build_task_seed(data)
    task_id = _generate_task_id()

    registered_task = RegisteredTask(
        task_id=task_id,
        company_id=task_seed.company_id,
        workspace_id=task_seed.workspace_id,
        project_id=task_seed.project_id,
        created_by=task_seed.created_by,
        current_state=State.TASK_REGISTERED,
        status="active",
        raw_request=task_seed.raw_request,
        normalized_request=task_seed.normalized_request,
        task_type=task_seed.task_type,
        task_type_confidence=task_seed.task_type_confidence,
        sensitive_areas=task_seed.sensitive_areas,
        risk_level=task_seed.risk_level,
        risk_score=task_seed.risk_score,
        risk_reasons=task_seed.risk_reasons,
        scope_confidence=task_seed.scope_confidence,
        repo_candidates=task_seed.repo_candidates,
        channel=task_seed.channel,
        parent_task_id=task_seed.parent_task_id,
        metadata=task_seed.metadata,
    )

    return TaskRegistrationResult(
        registered_task=registered_task,
        next_state=State.TASK_REGISTERED,
        success=True,
        error=None,
        metadata={
            "ready_for_next_state": State.EVIDENCE_COLLECTION.value,
        },
    )


def _validate_registration_readiness(data: TaskRegistrationInput) -> str | None:
    intake_result = data.intake_result
    scope_result = data.scope_confirmation_result

    if scope_result.current_state != State.TASK_REGISTERED:
        return "scope_not_confirmed_for_registration"

    if scope_result.confirmed_scope.project_id is None:
        return "missing_confirmed_project_id"

    if scope_result.confirmed_scope.workspace_id is None:
        return "missing_confirmed_workspace_id"

    if intake_result.normalized_request is None or not intake_result.normalized_request.strip():
        return "missing_normalized_request"

    if not data.intake_input.actor.actor_id:
        return "missing_actor_id"

    return None


def _build_task_seed(data: TaskRegistrationInput) -> TaskSeed:
    intake_input = data.intake_input
    intake_result = data.intake_result
    scope_result: ScopeConfirmationResult = data.scope_confirmation_result

    return TaskSeed(
        company_id=intake_input.company_id,
        workspace_id=scope_result.confirmed_scope.workspace_id,
        project_id=scope_result.confirmed_scope.project_id,
        created_by=intake_input.actor.actor_id,
        raw_request=intake_input.raw_request,
        normalized_request=intake_result.normalized_request,
        task_type=intake_result.task_type_candidate,
        task_type_confidence=intake_result.task_type_confidence,
        sensitive_areas=intake_result.sensitive_areas,
        risk_level=intake_result.risk_candidate,
        risk_score=intake_result.risk_score,
        risk_reasons=intake_result.risk_reasons,
        scope_confidence=scope_result.confirmed_scope.confidence,
        repo_candidates=scope_result.confirmed_scope.repo_candidates,
        channel=intake_input.channel,
        parent_task_id=intake_input.parent_task_id,
        metadata={
            "intake_admission_status": intake_result.admission_status.value,
            "scope_reason": scope_result.confirmed_scope.reason,
            "intake_metadata": intake_result.metadata,
            "scope_confirmation_metadata": scope_result.metadata,
            "registration_metadata": data.metadata,
        },
    )


def _generate_task_id() -> str:
    return f"tsk_{uuid4().hex}"
