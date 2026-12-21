from __future__ import annotations

from workflow.analysis_models import (
    AnalysisFact,
    AnalysisHypothesis,
    AnalysisInput,
    AnalysisResult,
    build_analysis_blocked,
    build_analysis_success,
)
from workflow.states import RuntimeBlockReason, State, TaskType


def analyze_evidence(data: AnalysisInput) -> AnalysisResult:
    """
    Stateless analysis decision layer.

    This function does NOT generate plans or edits.
    It evaluates interpreted evidence and determines whether the task
    is ready to move into PLAN_BUILT or must be blocked.

    Outer orchestration is responsible for:
    - LLM-based fact extraction
    - hypothesis generation
    - problem_summary synthesis

    This layer only decides: is the analysis valid and complete enough?
    """
    task = data.task
    evidence_result = data.evidence_result

    if task.current_state != State.TASK_REGISTERED:
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary="Task is not in TASK_REGISTERED state.",
            block_reason=RuntimeBlockReason.UNKNOWN_ERROR,
            metadata={"reason": "task_not_in_task_registered_state"},
        )

    if evidence_result.current_state != State.ANALYSIS or not evidence_result.enough_evidence:
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary="Evidence is not ready for analysis.",
            block_reason=RuntimeBlockReason.MISSING_EVIDENCE,
            metadata={"reason": "evidence_not_ready_for_analysis"},
        )

    if not data.problem_summary or not data.problem_summary.strip():
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary="Problem summary is missing.",
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            facts=data.facts,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            metadata={"reason": "missing_problem_summary"},
        )

    if not data.facts:
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary=data.problem_summary,
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            metadata={"reason": "no_analysis_facts"},
        )

    if _has_invalid_fact(data.facts):
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary=data.problem_summary,
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            facts=data.facts,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            metadata={"reason": "invalid_fact_detected"},
        )

    if _requires_strict_analysis(task.task_type) and not _has_minimum_facts_for_strict_task(data.facts):
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary=data.problem_summary,
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            facts=data.facts,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            metadata={
                "reason": "strict_task_requires_more_facts",
                "task_type": task.task_type.value,
            },
        )

    if _has_unresolved_critical_unknowns(data.unknowns):
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary=data.problem_summary,
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            facts=data.facts,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            metadata={"reason": "critical_unknowns_present"},
        )

    confidence = _compute_analysis_confidence(
        facts=data.facts,
        hypotheses=data.hypotheses,
        unknowns=data.unknowns,
    )

    if confidence < 0.55:
        return build_analysis_blocked(
            task_id=task.task_id,
            problem_summary=data.problem_summary,
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            facts=data.facts,
            hypotheses=data.hypotheses,
            unknowns=data.unknowns,
            analysis_confidence=confidence,
            metadata={"reason": "analysis_confidence_too_low"},
        )

    return build_analysis_success(
        task_id=task.task_id,
        problem_summary=data.problem_summary.strip(),
        facts=data.facts,
        hypotheses=data.hypotheses,
        unknowns=data.unknowns,
        analysis_confidence=confidence,
        metadata={
            "task_type": task.task_type.value,
            "fact_count": len(data.facts),
            "hypothesis_count": len(data.hypotheses),
            "unknown_count": len(data.unknowns),
        },
    )


def _has_invalid_fact(facts: tuple[AnalysisFact, ...]) -> bool:
    for fact in facts:
        if not fact.name.strip():
            return True
        if not fact.value.strip():
            return True
        if not fact.source_ref.strip():
            return True
    return False


def _requires_strict_analysis(task_type: TaskType) -> bool:
    return task_type in {
        TaskType.CONFIG_CHANGE,
        TaskType.CI_CHANGE,
        TaskType.BUG_FIX,
        TaskType.FEATURE_REQUEST,
        TaskType.REFACTOR,
    }


def _has_minimum_facts_for_strict_task(facts: tuple[AnalysisFact, ...]) -> bool:
    return len(facts) >= 2


def _has_unresolved_critical_unknowns(unknowns: tuple[str, ...]) -> bool:
    critical_unknown_markers = {
        "unknown_source_of_truth",
        "missing_primary_binding",
        "missing_primary_config_source",
        "unknown_auth_boundary",
        "unknown_pricing_source",
    }
    return any(item in critical_unknown_markers for item in unknowns)


def _compute_analysis_confidence(
    *,
    facts: tuple[AnalysisFact, ...],
    hypotheses: tuple[AnalysisHypothesis, ...],
    unknowns: tuple[str, ...],
) -> float:
    """
    Confidence model:
    - more facts → more confidence (cap 0.70)
    - hypotheses add small signal (cap 0.15)
    - unknowns reduce confidence (cap -0.40)
    - too many hypotheses vs facts → penalty -0.10
    - no facts → zero
    """
    score = 0.0

    score += min(0.70, 0.20 * len(facts))
    score += min(0.15, 0.05 * len(hypotheses))
    score -= min(0.40, 0.10 * len(unknowns))

    if len(hypotheses) > len(facts):
        score -= 0.10

    if not facts:
        score = 0.0

    return max(0.0, min(1.0, round(score, 2)))
