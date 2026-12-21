from __future__ import annotations

from enum import Enum


class State(str, Enum):
    INTAKE = "intake"
    AWAITING_SCOPE_CONFIRMATION = "awaiting_scope_confirmation"
    TASK_REGISTERED = "task_registered"
    EVIDENCE_COLLECTION = "evidence_collection"
    ANALYSIS = "analysis"
    PLAN_BUILT = "plan_built"
    PLAN_VALIDATED = "plan_validated"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTION = "execution"
    POST_VERIFICATION = "post_verification"
    PR_PREPARED = "pr_prepared"
    FEEDBACK = "feedback"
    CLOSED = "closed"
    BLOCKED = "blocked"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TaskType(str, Enum):
    UI_TEXT_EDIT = "ui_text_edit"
    STYLE_CHANGE = "style_change"
    BUG_FIX = "bug_fix"
    FEATURE_REQUEST = "feature_request"
    I18N_UPDATE = "i18n_update"
    REFACTOR = "refactor"
    CONFIG_CHANGE = "config_change"
    CI_CHANGE = "ci_change"
    DOCUMENTATION = "documentation"
    ANALYSIS_ONLY = "analysis_only"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class SensitiveArea(str, Enum):
    NONE = "none"
    PRICING = "pricing"
    AUTH = "auth"
    BILLING = "billing"
    PERMISSIONS = "permissions"
    CONFIG = "config"
    CI = "ci"
    SHARED_COMPONENT = "shared_component"
    DEPLOYMENT = "deployment"
    SECURITY = "security"


class AdmissionStatus(str, Enum):
    ACCEPTED = "accepted"
    ACCEPTED_WITH_UNCERTAINTY = "accepted_with_uncertainty"
    NEEDS_CLARIFICATION = "needs_clarification"
    BLOCKED = "blocked"


class IntakeBlockReason(str, Enum):
    MISSING_REQUEST = "missing_request"
    ACTOR_NOT_AUTHORIZED = "actor_not_authorized"
    WORKSPACE_INACTIVE = "workspace_inactive"
    PROJECT_NOT_FOUND = "project_not_found"
    SCOPE_AMBIGUITY = "scope_ambiguity"
    UNSUPPORTED_REQUEST = "unsupported_request_type"
    PLAN_LIMIT_EXCEEDED = "plan_limit_exceeded"
    POLICY_RESTRICTED = "policy_restricted"
    MISSING_REPO_CONNECTION = "missing_repo_connection"
    CLARIFICATION_REQUIRED = "clarification_required"


class RuntimeBlockReason(str, Enum):
    MISSING_EVIDENCE = "missing_evidence"
    INVALID_ANALYSIS = "invalid_analysis"
    INVALID_PLAN = "invalid_plan"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    EXECUTION_FAILED = "execution_failed"
    VERIFICATION_FAILED = "verification_failed"
    BLAST_RADIUS_EXCEEDED = "blast_radius_exceeded"
    TRUNCATED_FILE = "truncated_file"
    CROSS_REPO_AMBIGUITY = "cross_repo_ambiguity"
    POLICY_RESTRICTED = "policy_restricted"
    UNKNOWN_ERROR = "unknown_error"


TERMINAL_STATES: set[State] = {
    State.CLOSED,
    State.BLOCKED,
}

ACTIVE_STATES: set[State] = {
    State.INTAKE,
    State.AWAITING_SCOPE_CONFIRMATION,
    State.TASK_REGISTERED,
    State.EVIDENCE_COLLECTION,
    State.ANALYSIS,
    State.PLAN_BUILT,
    State.PLAN_VALIDATED,
    State.AWAITING_APPROVAL,
    State.EXECUTION,
    State.POST_VERIFICATION,
    State.PR_PREPARED,
    State.FEEDBACK,
}

RETRYABLE_STATES: set[State] = {
    State.EVIDENCE_COLLECTION,
    State.ANALYSIS,
    State.PLAN_BUILT,
    State.POST_VERIFICATION,
}

ALLOWED_TRANSITIONS: dict[State, set[State]] = {
    State.INTAKE: {
        State.AWAITING_SCOPE_CONFIRMATION,
        State.TASK_REGISTERED,
        State.BLOCKED,
    },
    State.AWAITING_SCOPE_CONFIRMATION: {
        State.AWAITING_SCOPE_CONFIRMATION,   # self-loop: invalid selection → re-show picker
        State.TASK_REGISTERED,
        State.CLOSED,
        State.BLOCKED,
    },
    State.TASK_REGISTERED: {
        State.EVIDENCE_COLLECTION,
        State.BLOCKED,
    },
    State.EVIDENCE_COLLECTION: {
        State.ANALYSIS,
        State.BLOCKED,
    },
    State.ANALYSIS: {
        State.PLAN_BUILT,
        State.EVIDENCE_COLLECTION,
        State.BLOCKED,
    },
    State.PLAN_BUILT: {
        State.PLAN_VALIDATED,
        State.EVIDENCE_COLLECTION,
        State.BLOCKED,
    },
    State.PLAN_VALIDATED: {
        State.AWAITING_APPROVAL,
        State.EXECUTION,
        State.PLAN_BUILT,
        State.BLOCKED,
    },
    State.AWAITING_APPROVAL: {
        State.EXECUTION,
        State.CLOSED,
        State.BLOCKED,
    },
    State.EXECUTION: {
        State.POST_VERIFICATION,
        State.BLOCKED,
    },
    State.POST_VERIFICATION: {
        State.PR_PREPARED,
        State.PLAN_BUILT,
        State.BLOCKED,
    },
    State.PR_PREPARED: {
        State.FEEDBACK,
        State.CLOSED,
        State.BLOCKED,
    },
    State.FEEDBACK: {
        State.CLOSED,
        State.PLAN_BUILT,
        State.EVIDENCE_COLLECTION,
        State.BLOCKED,
    },
    State.CLOSED: set(),
    State.BLOCKED: set(),
}


LOW_RISK_TASK_TYPES: set[TaskType] = {
    TaskType.UI_TEXT_EDIT,
    TaskType.STYLE_CHANGE,
    TaskType.DOCUMENTATION,
}

MEDIUM_RISK_TASK_TYPES: set[TaskType] = {
    TaskType.BUG_FIX,
    TaskType.I18N_UPDATE,
    TaskType.FEATURE_REQUEST,
    TaskType.REFACTOR,
    TaskType.ANALYSIS_ONLY,
}

HIGH_RISK_TASK_TYPES: set[TaskType] = {
    TaskType.CONFIG_CHANGE,
}

CRITICAL_RISK_TASK_TYPES: set[TaskType] = {
    TaskType.CI_CHANGE,
}

HIGH_RISK_SENSITIVE_AREAS: set[SensitiveArea] = {
    SensitiveArea.PRICING,
    SensitiveArea.AUTH,
    SensitiveArea.BILLING,
    SensitiveArea.PERMISSIONS,
    SensitiveArea.CONFIG,
    SensitiveArea.SHARED_COMPONENT,
}

CRITICAL_SENSITIVE_AREAS: set[SensitiveArea] = {
    SensitiveArea.CI,
    SensitiveArea.DEPLOYMENT,
    SensitiveArea.SECURITY,
}


def is_terminal_state(state: State) -> bool:
    return state in TERMINAL_STATES


def is_active_state(state: State) -> bool:
    return state in ACTIVE_STATES


def is_retryable_state(state: State) -> bool:
    return state in RETRYABLE_STATES


def can_transition(from_state: State, to_state: State) -> bool:
    return to_state in ALLOWED_TRANSITIONS.get(from_state, set())


def get_allowed_transitions(state: State) -> set[State]:
    return ALLOWED_TRANSITIONS.get(state, set())


def default_risk_for_task_type(task_type: TaskType) -> RiskLevel:
    if task_type in CRITICAL_RISK_TASK_TYPES:
        return RiskLevel.CRITICAL
    if task_type in HIGH_RISK_TASK_TYPES:
        return RiskLevel.HIGH
    if task_type in MEDIUM_RISK_TASK_TYPES:
        return RiskLevel.MEDIUM
    if task_type in LOW_RISK_TASK_TYPES:
        return RiskLevel.LOW
    return RiskLevel.MEDIUM


def escalate_risk_by_sensitive_area(
    current_risk: RiskLevel,
    sensitive_area: SensitiveArea,
) -> RiskLevel:
    if sensitive_area in CRITICAL_SENSITIVE_AREAS:
        return RiskLevel.CRITICAL

    if sensitive_area in HIGH_RISK_SENSITIVE_AREAS:
        if current_risk == RiskLevel.LOW:
            return RiskLevel.HIGH
        if current_risk == RiskLevel.MEDIUM:
            return RiskLevel.HIGH
        return current_risk

    return current_risk


def infer_preliminary_risk(
    task_type: TaskType,
    sensitive_area: SensitiveArea = SensitiveArea.NONE,
) -> RiskLevel:
    base_risk = default_risk_for_task_type(task_type)
    return escalate_risk_by_sensitive_area(base_risk, sensitive_area)
