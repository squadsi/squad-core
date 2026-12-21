"""
workflow — Squad State Machine

Usage:
    from workflow.machine import get_machine, WorkflowMachine
    from workflow.states import State, RiskLevel, TaskType
    from workflow.risk import classify, approval_required
"""
from .analysis import analyze_evidence
from .analysis_models import (
    AnalysisFact,
    AnalysisHypothesis,
    AnalysisInput,
    AnalysisResult,
)
from .evidence_collection import collect_evidence
from .evidence_collection_models import (
    EvidenceCollectionInput,
    EvidenceCollectionResult,
    EvidenceItem,
    FileReadRecord,
    SearchRecord,
)
from .intake_models import ActorContext, IntakeInput, IntakeResult, ProjectCandidate, WorkspaceCandidate
from .intake_processor import get_post_intake_state, get_post_intake_state_from_parts, process_intake
from .machine import WorkflowMachine, get_machine
from .risk import approval_required, assess_risk
from .scope_confirmation import get_post_scope_confirmation_state, process_scope_confirmation
from .scope_confirmation_models import (
    ConfirmedScope,
    ScopeConfirmationInput,
    ScopeConfirmationResult,
)
from .states import AdmissionStatus, RiskLevel, SensitiveArea, State, TaskType
from .task_registrar import (
    RegistrationError,
    RegistrationInfraError,
    format_registration_msg,
    init_registrar_db,
)
from .task_registration import register_task
from .task_registration_models import (
    RegisteredTask,
    TaskRegistrationInput,
    TaskRegistrationResult,
    TaskSeed,
)

__all__ = [
    "get_machine", "WorkflowMachine",
    "State", "RiskLevel", "TaskType", "SensitiveArea", "AdmissionStatus",
    "assess_risk", "approval_required",
    "IntakeInput", "IntakeResult", "ActorContext", "WorkspaceCandidate", "ProjectCandidate",
    "process_intake", "get_post_intake_state", "get_post_intake_state_from_parts",
    "process_scope_confirmation", "get_post_scope_confirmation_state",
    "ScopeConfirmationInput", "ScopeConfirmationResult", "ConfirmedScope",
    "register_task", "RegisteredTask", "TaskSeed", "TaskRegistrationInput", "TaskRegistrationResult",
    "RegistrationError", "RegistrationInfraError", "format_registration_msg", "init_registrar_db",
    "collect_evidence", "EvidenceCollectionInput", "EvidenceCollectionResult",
    "EvidenceItem", "FileReadRecord", "SearchRecord",
    "analyze_evidence", "AnalysisInput", "AnalysisResult", "AnalysisFact", "AnalysisHypothesis",
]
