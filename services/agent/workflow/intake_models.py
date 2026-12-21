from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from workflow.states import (
    AdmissionStatus,
    IntakeBlockReason,
    RiskLevel,
    SensitiveArea,
    TaskType,
)

# ----------------------------
# Thresholds / constants
# ----------------------------

MIN_REQUEST_LENGTH = 5
MIN_SCOPE_CONFIDENCE_FOR_ACCEPT = 0.75
MIN_SCOPE_CONFIDENCE_FOR_UNCERTAIN_ACCEPT = 0.50
DEFAULT_SCOPE_CONFIDENCE_EXPLICIT = 0.95
DEFAULT_SCOPE_CONFIDENCE_SINGLE_PROJECT = 0.90


# ----------------------------
# Input models
# ----------------------------

@dataclass(frozen=True)
class ActorContext:
    actor_id: str
    user_role: str
    is_authenticated: bool = True
    contact_phone: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkspaceCandidate:
    workspace_id: str
    name: str
    is_active: bool
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectCandidate:
    project_id: str
    workspace_id: str
    name: str
    repo_candidates: tuple[str, ...] = field(default_factory=tuple)
    keywords: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IntakeInput:
    company_id: str
    workspace_id: str
    raw_request: str
    actor: ActorContext

    user_project_ids: tuple[str, ...] = field(default_factory=tuple)
    all_projects: tuple[ProjectCandidate, ...] = field(default_factory=tuple)
    all_workspaces: tuple[WorkspaceCandidate, ...] = field(default_factory=tuple)

    explicit_project_id: str | None = None
    parent_task_id: str | None = None
    channel: str = "chat"
    metadata: dict[str, Any] = field(default_factory=dict)


# ----------------------------
# Scope / classification models
# ----------------------------

@dataclass(frozen=True)
class ScopeResolution:
    project_id: str | None
    confidence: float
    repo_candidates: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    workspace_candidates: tuple[str, ...] = field(default_factory=tuple)
    project_candidates: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class IntentClassification:
    task_type_candidate: TaskType
    task_type_confidence: float
    sensitive_areas: tuple[SensitiveArea, ...] = field(default_factory=tuple)
    reasoning: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RiskSummary:
    risk_candidate: RiskLevel
    risk_score: int
    risk_reasons: tuple[str, ...] = field(default_factory=tuple)
    matched_high_patterns: tuple[str, ...] = field(default_factory=tuple)
    matched_critical_patterns: tuple[str, ...] = field(default_factory=tuple)


# ----------------------------
# Output model
# ----------------------------

@dataclass(frozen=True)
class IntakeResult:
    admission_status: AdmissionStatus
    normalized_request: str | None

    task_type_candidate: TaskType
    task_type_confidence: float
    sensitive_areas: tuple[SensitiveArea, ...]

    risk_candidate: RiskLevel
    risk_score: int
    risk_reasons: tuple[str, ...]

    scope: ScopeResolution

    needs_clarification: bool
    block_reason: IntakeBlockReason | None

    workspace_candidates: tuple[WorkspaceCandidate, ...] = field(default_factory=tuple)
    project_candidates: tuple[ProjectCandidate, ...] = field(default_factory=tuple)

    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_accepted(self) -> bool:
        return self.admission_status in {
            AdmissionStatus.ACCEPTED,
            AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
        }

    @property
    def is_blocked(self) -> bool:
        return self.admission_status == AdmissionStatus.BLOCKED

    @property
    def has_scope(self) -> bool:
        return self.scope.project_id is not None


# ----------------------------
# Helper factories
# ----------------------------

def build_scope_resolution(
    project_id: str | None,
    confidence: float,
    repo_candidates: tuple[str, ...] = (),
    reason: str = "",
    workspace_candidates: tuple[str, ...] = (),
    project_candidates: tuple[str, ...] = (),
) -> ScopeResolution:
    return ScopeResolution(
        project_id=project_id,
        confidence=confidence,
        repo_candidates=repo_candidates,
        reason=reason,
        workspace_candidates=workspace_candidates,
        project_candidates=project_candidates,
    )


def build_intake_blocked_result(
    *,
    normalized_request: str | None,
    block_reason: IntakeBlockReason,
    scope: ScopeResolution | None = None,
    workspace_candidates: tuple[WorkspaceCandidate, ...] = (),
    project_candidates: tuple[ProjectCandidate, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> IntakeResult:
    return IntakeResult(
        admission_status=AdmissionStatus.BLOCKED,
        normalized_request=normalized_request,
        task_type_candidate=TaskType.UNKNOWN,
        task_type_confidence=0.0,
        sensitive_areas=(),
        risk_candidate=RiskLevel.MEDIUM,
        risk_score=0,
        risk_reasons=(),
        scope=scope or build_scope_resolution(project_id=None, confidence=0.0),
        needs_clarification=block_reason == IntakeBlockReason.CLARIFICATION_REQUIRED,
        block_reason=block_reason,
        workspace_candidates=workspace_candidates,
        project_candidates=project_candidates,
        metadata=metadata or {},
    )


def build_intake_result(
    *,
    normalized_request: str,
    task_type_candidate: TaskType,
    task_type_confidence: float,
    sensitive_areas: tuple[SensitiveArea, ...],
    risk_candidate: RiskLevel,
    risk_score: int,
    risk_reasons: tuple[str, ...],
    scope: ScopeResolution,
    workspace_candidates: tuple[WorkspaceCandidate, ...] = (),
    project_candidates: tuple[ProjectCandidate, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> IntakeResult:
    if task_type_candidate == TaskType.UNSUPPORTED:
        return IntakeResult(
            admission_status=AdmissionStatus.BLOCKED,
            normalized_request=normalized_request,
            task_type_candidate=task_type_candidate,
            task_type_confidence=task_type_confidence,
            sensitive_areas=sensitive_areas,
            risk_candidate=risk_candidate,
            risk_score=risk_score,
            risk_reasons=risk_reasons,
            scope=scope,
            needs_clarification=False,
            block_reason=IntakeBlockReason.UNSUPPORTED_REQUEST,
            workspace_candidates=workspace_candidates,
            project_candidates=project_candidates,
            metadata=metadata or {},
        )

    if scope.project_id is None:
        if scope.project_candidates:
            return IntakeResult(
                admission_status=AdmissionStatus.NEEDS_CLARIFICATION,
                normalized_request=normalized_request,
                task_type_candidate=task_type_candidate,
                task_type_confidence=task_type_confidence,
                sensitive_areas=sensitive_areas,
                risk_candidate=risk_candidate,
                risk_score=risk_score,
                risk_reasons=risk_reasons,
                scope=scope,
                needs_clarification=True,
                block_reason=IntakeBlockReason.CLARIFICATION_REQUIRED,
                workspace_candidates=workspace_candidates,
                project_candidates=project_candidates,
                metadata=metadata or {},
            )

        return IntakeResult(
            admission_status=AdmissionStatus.BLOCKED,
            normalized_request=normalized_request,
            task_type_candidate=task_type_candidate,
            task_type_confidence=task_type_confidence,
            sensitive_areas=sensitive_areas,
            risk_candidate=risk_candidate,
            risk_score=risk_score,
            risk_reasons=risk_reasons,
            scope=scope,
            needs_clarification=False,
            block_reason=IntakeBlockReason.PROJECT_NOT_FOUND,
            workspace_candidates=workspace_candidates,
            project_candidates=project_candidates,
            metadata=metadata or {},
        )

    if scope.confidence < MIN_SCOPE_CONFIDENCE_FOR_UNCERTAIN_ACCEPT:
        return IntakeResult(
            admission_status=AdmissionStatus.NEEDS_CLARIFICATION,
            normalized_request=normalized_request,
            task_type_candidate=task_type_candidate,
            task_type_confidence=task_type_confidence,
            sensitive_areas=sensitive_areas,
            risk_candidate=risk_candidate,
            risk_score=risk_score,
            risk_reasons=risk_reasons,
            scope=scope,
            needs_clarification=True,
            block_reason=IntakeBlockReason.CLARIFICATION_REQUIRED,
            workspace_candidates=workspace_candidates,
            project_candidates=project_candidates,
            metadata=metadata or {},
        )

    if scope.confidence < MIN_SCOPE_CONFIDENCE_FOR_ACCEPT:
        return IntakeResult(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            normalized_request=normalized_request,
            task_type_candidate=task_type_candidate,
            task_type_confidence=task_type_confidence,
            sensitive_areas=sensitive_areas,
            risk_candidate=risk_candidate,
            risk_score=risk_score,
            risk_reasons=risk_reasons,
            scope=scope,
            needs_clarification=False,
            block_reason=None,
            workspace_candidates=workspace_candidates,
            project_candidates=project_candidates,
            metadata=metadata or {},
        )

    return IntakeResult(
        admission_status=AdmissionStatus.ACCEPTED,
        normalized_request=normalized_request,
        task_type_candidate=task_type_candidate,
        task_type_confidence=task_type_confidence,
        sensitive_areas=sensitive_areas,
        risk_candidate=risk_candidate,
        risk_score=risk_score,
        risk_reasons=risk_reasons,
        scope=scope,
        needs_clarification=False,
        block_reason=None,
        workspace_candidates=workspace_candidates,
        project_candidates=project_candidates,
        metadata=metadata or {},
    )
