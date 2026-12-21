from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from workflow.states import RuntimeBlockReason, State
from workflow.task_registration_models import RegisteredTask


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    kind: str
    source_type: str
    source_ref: str
    summary: str
    confidence: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FileReadRecord:
    file_path: str
    source_ref: str
    read_mode: str
    truncated: bool = False
    start_line: int | None = None
    end_line: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchRecord:
    query: str
    source: str
    result_count: int
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidenceCollectionInput:
    task: RegisteredTask
    evidence_items: tuple[EvidenceItem, ...] = field(default_factory=tuple)
    files_read: tuple[FileReadRecord, ...] = field(default_factory=tuple)
    searches: tuple[SearchRecord, ...] = field(default_factory=tuple)
    unknowns: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidenceCollectionResult:
    current_state: State
    task_id: str
    enough_evidence: bool

    evidence_items: tuple[EvidenceItem, ...] = field(default_factory=tuple)
    files_read: tuple[FileReadRecord, ...] = field(default_factory=tuple)
    searches: tuple[SearchRecord, ...] = field(default_factory=tuple)
    unknowns: tuple[str, ...] = field(default_factory=tuple)

    block_reason: RuntimeBlockReason | None = None
    next_state: State = State.BLOCKED
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def evidence_count(self) -> int:
        return len(self.evidence_items)

    @property
    def is_blocked(self) -> bool:
        return self.current_state == State.BLOCKED

    @property
    def is_ready_for_analysis(self) -> bool:
        return self.current_state == State.ANALYSIS and self.enough_evidence


def build_evidence_collection_success(
    *,
    task_id: str,
    evidence_items: tuple[EvidenceItem, ...],
    files_read: tuple[FileReadRecord, ...],
    searches: tuple[SearchRecord, ...],
    unknowns: tuple[str, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> EvidenceCollectionResult:
    return EvidenceCollectionResult(
        current_state=State.ANALYSIS,
        task_id=task_id,
        enough_evidence=True,
        evidence_items=evidence_items,
        files_read=files_read,
        searches=searches,
        unknowns=unknowns,
        block_reason=None,
        next_state=State.ANALYSIS,
        metadata=metadata or {},
    )


def build_evidence_collection_blocked(
    *,
    task_id: str,
    block_reason: RuntimeBlockReason,
    evidence_items: tuple[EvidenceItem, ...] = (),
    files_read: tuple[FileReadRecord, ...] = (),
    searches: tuple[SearchRecord, ...] = (),
    unknowns: tuple[str, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> EvidenceCollectionResult:
    return EvidenceCollectionResult(
        current_state=State.BLOCKED,
        task_id=task_id,
        enough_evidence=False,
        evidence_items=evidence_items,
        files_read=files_read,
        searches=searches,
        unknowns=unknowns,
        block_reason=block_reason,
        next_state=State.BLOCKED,
        metadata=metadata or {},
    )
