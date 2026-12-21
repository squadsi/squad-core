from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from workflow.intake_models import IntakeInput, IntakeResult
from workflow.scope_confirmation_models import ScopeConfirmationResult
from workflow.states import RiskLevel, SensitiveArea, State, TaskType


@dataclass(frozen=True)
class TaskSeed:
    company_id: str
    workspace_id: str
    project_id: str
    created_by: str

    raw_request: str
    normalized_request: str

    task_type: TaskType
    task_type_confidence: float
    sensitive_areas: tuple[SensitiveArea, ...]

    risk_level: RiskLevel
    risk_score: int
    risk_reasons: tuple[str, ...]

    scope_confidence: float
    repo_candidates: tuple[str, ...]

    channel: str = "chat"
    parent_task_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RegisteredTask:
    task_id: str
    company_id: str
    workspace_id: str
    project_id: str
    created_by: str

    current_state: State
    status: str

    raw_request: str
    normalized_request: str

    task_type: TaskType
    task_type_confidence: float
    sensitive_areas: tuple[SensitiveArea, ...]

    risk_level: RiskLevel
    risk_score: int
    risk_reasons: tuple[str, ...]

    scope_confidence: float
    repo_candidates: tuple[str, ...]

    channel: str
    parent_task_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskRegistrationInput:
    intake_input: IntakeInput
    intake_result: IntakeResult
    scope_confirmation_result: ScopeConfirmationResult
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskRegistrationResult:
    registered_task: RegisteredTask | None
    next_state: State
    success: bool
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_registered(self) -> bool:
        return self.success and self.registered_task is not None

    @property
    def task_id(self) -> str | None:
        return self.registered_task.task_id if self.registered_task else None
