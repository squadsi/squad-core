from __future__ import annotations

from workflow.evidence_collection_models import (
    EvidenceCollectionInput,
    EvidenceCollectionResult,
    FileReadRecord,
    build_evidence_collection_blocked,
    build_evidence_collection_success,
)
from workflow.states import RuntimeBlockReason, State, TaskType


def collect_evidence(data: EvidenceCollectionInput) -> EvidenceCollectionResult:
    """
    Stateless evidence collection decision layer.

    This function does NOT call tools by itself.
    It evaluates the evidence gathered by outer orchestration
    and decides whether the task is ready to move to ANALYSIS
    or must be blocked.

    Outer layers are responsible for:
    - running search_codebase
    - reading files
    - building EvidenceItem / FileReadRecord / SearchRecord inputs
    """
    task = data.task

    if task.current_state != State.TASK_REGISTERED:
        return build_evidence_collection_blocked(
            task_id=task.task_id,
            block_reason=RuntimeBlockReason.UNKNOWN_ERROR,
            metadata={"reason": "task_not_in_task_registered_state"},
        )

    if not data.searches and not data.files_read and not data.evidence_items:
        return build_evidence_collection_blocked(
            task_id=task.task_id,
            block_reason=RuntimeBlockReason.MISSING_EVIDENCE,
            metadata={"reason": "no_evidence_activity_recorded"},
        )

    if _has_truncated_relevant_file(data.files_read):
        return build_evidence_collection_blocked(
            task_id=task.task_id,
            block_reason=RuntimeBlockReason.TRUNCATED_FILE,
            evidence_items=data.evidence_items,
            files_read=data.files_read,
            searches=data.searches,
            unknowns=data.unknowns,
            metadata={"reason": "truncated_file_detected"},
        )

    if _has_cross_repo_ambiguity(data):
        return build_evidence_collection_blocked(
            task_id=task.task_id,
            block_reason=RuntimeBlockReason.CROSS_REPO_AMBIGUITY,
            evidence_items=data.evidence_items,
            files_read=data.files_read,
            searches=data.searches,
            unknowns=data.unknowns,
            metadata={"reason": "cross_repo_scope_not_resolved"},
        )

    if not _has_minimum_evidence(task.task_type, data):
        return build_evidence_collection_blocked(
            task_id=task.task_id,
            block_reason=RuntimeBlockReason.MISSING_EVIDENCE,
            evidence_items=data.evidence_items,
            files_read=data.files_read,
            searches=data.searches,
            unknowns=data.unknowns,
            metadata={
                "reason": "minimum_evidence_not_met",
                "task_type": task.task_type.value,
            },
        )

    return build_evidence_collection_success(
        task_id=task.task_id,
        evidence_items=data.evidence_items,
        files_read=data.files_read,
        searches=data.searches,
        unknowns=data.unknowns,
        metadata={
            "task_type": task.task_type.value,
            "evidence_count": len(data.evidence_items),
            "files_read_count": len(data.files_read),
            "search_count": len(data.searches),
        },
    )


def _has_truncated_relevant_file(files_read: tuple[FileReadRecord, ...]) -> bool:
    return any(file.truncated for file in files_read)


def _has_cross_repo_ambiguity(data: EvidenceCollectionInput) -> bool:
    """
    Outer orchestration passes ambiguity markers as unknowns.
    These signal unresolved repo boundaries or unknown source-of-truth.
    """
    ambiguity_markers = {
        "cross_repo_ambiguity",
        "repo_boundary_unresolved",
        "unknown_source_of_truth_repo",
    }
    return any(unknown in ambiguity_markers for unknown in data.unknowns)


def _has_minimum_evidence(task_type: TaskType, data: EvidenceCollectionInput) -> bool:
    """
    Minimal readiness thresholds per task type.
    Intentionally conservative — discipline over speed.
    """
    evidence_count = len(data.evidence_items)
    files_read_count = len(data.files_read)
    search_count = len(data.searches)

    if task_type == TaskType.ANALYSIS_ONLY:
        return search_count >= 1 and (files_read_count >= 1 or evidence_count >= 1)

    if task_type in {TaskType.UI_TEXT_EDIT, TaskType.STYLE_CHANGE, TaskType.I18N_UPDATE, TaskType.DOCUMENTATION}:
        return search_count >= 1 and files_read_count >= 1 and evidence_count >= 1

    if task_type in {TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR}:
        return search_count >= 1 and files_read_count >= 2 and evidence_count >= 2

    if task_type in {TaskType.CONFIG_CHANGE, TaskType.CI_CHANGE}:
        return search_count >= 1 and files_read_count >= 2 and evidence_count >= 2

    if task_type == TaskType.UNKNOWN:
        return search_count >= 1 and files_read_count >= 1 and evidence_count >= 1

    if task_type == TaskType.UNSUPPORTED:
        return False

    # default: conservative baseline
    return search_count >= 1 and files_read_count >= 1 and evidence_count >= 1
