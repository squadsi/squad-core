from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from workflow.evidence_collection_models import EvidenceCollectionResult
from workflow.states import RuntimeBlockReason, State
from workflow.task_registration_models import RegisteredTask


@dataclass(frozen=True)
class AnalysisFact:
    fact_id: str
    name: str
    value: str
    source_ref: str
    confidence: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AnalysisHypothesis:
    hypothesis_id: str
    statement: str
    supported_by: tuple[str, ...] = field(default_factory=tuple)
    confidence: float = 0.5
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AnalysisInput:
    task: RegisteredTask
    evidence_result: EvidenceCollectionResult
    problem_summary: str | None = None
    facts: tuple[AnalysisFact, ...] = field(default_factory=tuple)
    hypotheses: tuple[AnalysisHypothesis, ...] = field(default_factory=tuple)
    unknowns: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AnalysisResult:
    current_state: State
    task_id: str
    ready_for_planning: bool

    problem_summary: str
    facts: tuple[AnalysisFact, ...] = field(default_factory=tuple)
    hypotheses: tuple[AnalysisHypothesis, ...] = field(default_factory=tuple)
    unknowns: tuple[str, ...] = field(default_factory=tuple)

    analysis_confidence: float = 0.0
    block_reason: RuntimeBlockReason | None = None
    next_state: State = State.BLOCKED
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def fact_count(self) -> int:
        return len(self.facts)

    @property
    def hypothesis_count(self) -> int:
        return len(self.hypotheses)

    @property
    def is_blocked(self) -> bool:
        return self.current_state == State.BLOCKED

    @property
    def is_ready_for_plan(self) -> bool:
        return self.current_state == State.PLAN_BUILT and self.ready_for_planning


def build_analysis_success(
    *,
    task_id: str,
    problem_summary: str,
    facts: tuple[AnalysisFact, ...],
    hypotheses: tuple[AnalysisHypothesis, ...] = (),
    unknowns: tuple[str, ...] = (),
    analysis_confidence: float,
    metadata: dict[str, Any] | None = None,
) -> AnalysisResult:
    return AnalysisResult(
        current_state=State.PLAN_BUILT,
        task_id=task_id,
        ready_for_planning=True,
        problem_summary=problem_summary,
        facts=facts,
        hypotheses=hypotheses,
        unknowns=unknowns,
        analysis_confidence=analysis_confidence,
        block_reason=None,
        next_state=State.PLAN_BUILT,
        metadata=metadata or {},
    )


def build_analysis_blocked(
    *,
    task_id: str,
    problem_summary: str,
    block_reason: RuntimeBlockReason,
    facts: tuple[AnalysisFact, ...] = (),
    hypotheses: tuple[AnalysisHypothesis, ...] = (),
    unknowns: tuple[str, ...] = (),
    analysis_confidence: float = 0.0,
    metadata: dict[str, Any] | None = None,
) -> AnalysisResult:
    return AnalysisResult(
        current_state=State.BLOCKED,
        task_id=task_id,
        ready_for_planning=False,
        problem_summary=problem_summary,
        facts=facts,
        hypotheses=hypotheses,
        unknowns=unknowns,
        analysis_confidence=analysis_confidence,
        block_reason=block_reason,
        next_state=State.BLOCKED,
        metadata=metadata or {},
    )
