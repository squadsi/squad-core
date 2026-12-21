"""
Tests for workflow/evidence_collection_models.py and workflow/evidence_collection.py

Coverage:
- EvidenceCollectionResult properties (is_blocked / is_ready_for_analysis / evidence_count)
- builder helpers (success / blocked)
- collect_evidence() — all guard clauses:
    1. task not in TASK_REGISTERED state
    2. no evidence activity at all
    3. truncated file detected
    4. cross-repo ambiguity markers
    5. minimum evidence not met (per task type)
    6. success path (enough evidence)
- _has_minimum_evidence thresholds per TaskType
- transition validation vs ALLOWED_TRANSITIONS
"""
from __future__ import annotations

import pytest

from workflow.evidence_collection import collect_evidence
from workflow.evidence_collection_models import (
    EvidenceCollectionInput,
    EvidenceItem,
    FileReadRecord,
    SearchRecord,
    build_evidence_collection_blocked,
    build_evidence_collection_success,
)
from workflow.states import RiskLevel, RuntimeBlockReason, State, TaskType
from workflow.task_registration_models import RegisteredTask

# ─────────────────────────────────────────────
# Helpers / fixtures
# ─────────────────────────────────────────────

def _task(
    task_type: TaskType = TaskType.BUG_FIX,
    current_state: State = State.TASK_REGISTERED,
    risk_level: RiskLevel = RiskLevel.MEDIUM,
) -> RegisteredTask:
    return RegisteredTask(
        task_id="tsk_test001",
        company_id="company1",
        workspace_id="ws1",
        project_id="proj_api",
        created_by="905348707240",
        current_state=current_state,
        status="active",
        raw_request="fix pricing bug",
        normalized_request="fix the pricing bug in the API",
        task_type=task_type,
        task_type_confidence=0.9,
        sensitive_areas=(),
        risk_level=risk_level,
        risk_score=4,
        risk_reasons=(),
        scope_confidence=0.9,
        repo_candidates=("acme-org/api",),
        channel="whatsapp",
    )


def _evidence(eid: str = "ev1", kind: str = "keyword_found") -> EvidenceItem:
    return EvidenceItem(
        evidence_id=eid,
        kind=kind,
        source_type="file",
        source_ref="src/pricing.py",
        summary="Found PRICE constant on line 42",
        confidence=1.0,
    )


def _file_read(path: str = "src/pricing.py", truncated: bool = False) -> FileReadRecord:
    return FileReadRecord(
        file_path=path,
        source_ref=path,
        read_mode="full",
        truncated=truncated,
    )


def _search(query: str = "pricing", count: int = 3) -> SearchRecord:
    return SearchRecord(query=query, source="bm25", result_count=count)


def _enough_for_bug_fix() -> EvidenceCollectionInput:
    """Minimum valid input for BUG_FIX: 1 search, 2 files, 2 evidence items"""
    return EvidenceCollectionInput(
        task=_task(TaskType.BUG_FIX),
        searches=(_search(),),
        files_read=(_file_read("src/pricing.py"), _file_read("src/orders.py")),
        evidence_items=(_evidence("ev1"), _evidence("ev2")),
    )


# ─────────────────────────────────────────────
# 1. EvidenceCollectionResult properties
# ─────────────────────────────────────────────

class TestEvidenceCollectionResultProperties:
    def test_is_blocked_when_blocked(self):
        r = build_evidence_collection_blocked(
            task_id="tsk_1", block_reason=RuntimeBlockReason.MISSING_EVIDENCE
        )
        assert r.is_blocked is True
        assert r.is_ready_for_analysis is False

    def test_is_ready_for_analysis_when_success(self):
        r = build_evidence_collection_success(
            task_id="tsk_1",
            evidence_items=(_evidence(),),
            files_read=(_file_read(),),
            searches=(_search(),),
        )
        assert r.is_ready_for_analysis is True
        assert r.is_blocked is False

    def test_evidence_count(self):
        r = build_evidence_collection_success(
            task_id="tsk_1",
            evidence_items=(_evidence("e1"), _evidence("e2"), _evidence("e3")),
            files_read=(),
            searches=(),
        )
        assert r.evidence_count == 3

    def test_evidence_count_zero(self):
        r = build_evidence_collection_blocked(
            task_id="tsk_1", block_reason=RuntimeBlockReason.MISSING_EVIDENCE
        )
        assert r.evidence_count == 0

    def test_enough_evidence_false_on_blocked(self):
        r = build_evidence_collection_blocked(
            task_id="tsk_1", block_reason=RuntimeBlockReason.TRUNCATED_FILE
        )
        assert r.enough_evidence is False

    def test_enough_evidence_true_on_success(self):
        r = build_evidence_collection_success(
            task_id="tsk_1",
            evidence_items=(_evidence(),),
            files_read=(_file_read(),),
            searches=(_search(),),
        )
        assert r.enough_evidence is True


# ─────────────────────────────────────────────
# 2. Builder helpers
# ─────────────────────────────────────────────

class TestBuilders:
    def test_success_sets_analysis_state(self):
        r = build_evidence_collection_success(
            task_id="tsk_abc",
            evidence_items=(_evidence(),),
            files_read=(_file_read(),),
            searches=(_search(),),
        )
        assert r.current_state == State.ANALYSIS
        assert r.next_state == State.ANALYSIS
        assert r.task_id == "tsk_abc"
        assert r.block_reason is None

    def test_blocked_sets_blocked_state(self):
        r = build_evidence_collection_blocked(
            task_id="tsk_abc",
            block_reason=RuntimeBlockReason.TRUNCATED_FILE,
            unknowns=("something missing",),
        )
        assert r.current_state == State.BLOCKED
        assert r.next_state == State.BLOCKED
        assert r.block_reason == RuntimeBlockReason.TRUNCATED_FILE
        assert r.enough_evidence is False
        assert r.unknowns == ("something missing",)

    def test_success_preserves_unknowns(self):
        r = build_evidence_collection_success(
            task_id="tsk_abc",
            evidence_items=(_evidence(),),
            files_read=(_file_read(),),
            searches=(_search(),),
            unknowns=("minor_ambiguity",),
        )
        assert r.unknowns == ("minor_ambiguity",)

    def test_success_metadata(self):
        r = build_evidence_collection_success(
            task_id="tsk_abc",
            evidence_items=(_evidence(),),
            files_read=(_file_read(),),
            searches=(_search(),),
            metadata={"source": "test"},
        )
        assert r.metadata.get("source") == "test"


# ─────────────────────────────────────────────
# 3. collect_evidence — guard clauses
# ─────────────────────────────────────────────

class TestCollectEvidenceGuards:

    # Guard 1: task not in TASK_REGISTERED state
    def test_wrong_task_state_returns_blocked(self):
        data = EvidenceCollectionInput(task=_task(current_state=State.ANALYSIS))
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.UNKNOWN_ERROR
        assert r.metadata.get("reason") == "task_not_in_task_registered_state"

    def test_execution_state_returns_blocked(self):
        data = EvidenceCollectionInput(task=_task(current_state=State.EXECUTION))
        r = collect_evidence(data)
        assert r.is_blocked

    # Guard 2: no evidence activity
    def test_empty_input_returns_missing_evidence(self):
        data = EvidenceCollectionInput(task=_task())
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE
        assert r.metadata.get("reason") == "no_evidence_activity_recorded"

    # Guard 3: truncated file
    def test_truncated_file_returns_blocked(self):
        data = EvidenceCollectionInput(
            task=_task(),
            searches=(_search(),),
            files_read=(_file_read("src/big.py", truncated=True),),
            evidence_items=(_evidence(),),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.TRUNCATED_FILE
        assert r.metadata.get("reason") == "truncated_file_detected"

    def test_truncated_among_many_files_blocked(self):
        data = EvidenceCollectionInput(
            task=_task(),
            searches=(_search(),),
            files_read=(
                _file_read("src/a.py", truncated=False),
                _file_read("src/b.py", truncated=True),   # ← truncated
                _file_read("src/c.py", truncated=False),
            ),
            evidence_items=(_evidence("e1"), _evidence("e2")),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.TRUNCATED_FILE

    # Guard 4: cross-repo ambiguity markers
    def test_cross_repo_ambiguity_marker_blocked(self):
        data = EvidenceCollectionInput(
            task=_task(),
            searches=(_search(),),
            files_read=(_file_read(), _file_read("src/b.py")),
            evidence_items=(_evidence("e1"), _evidence("e2")),
            unknowns=("cross_repo_ambiguity",),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY
        assert r.metadata.get("reason") == "cross_repo_scope_not_resolved"

    def test_repo_boundary_unresolved_marker_blocked(self):
        data = EvidenceCollectionInput(
            task=_task(),
            searches=(_search(),),
            files_read=(_file_read(), _file_read("src/b.py")),
            evidence_items=(_evidence("e1"), _evidence("e2")),
            unknowns=("repo_boundary_unresolved",),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY

    def test_unknown_source_of_truth_marker_blocked(self):
        data = EvidenceCollectionInput(
            task=_task(),
            searches=(_search(),),
            files_read=(_file_read(), _file_read("src/b.py")),
            evidence_items=(_evidence("e1"), _evidence("e2")),
            unknowns=("unknown_source_of_truth_repo",),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY

    def test_non_ambiguity_unknown_does_not_block(self):
        data = EvidenceCollectionInput(
            task=_task(TaskType.BUG_FIX),
            searches=(_search(),),
            files_read=(_file_read("a.py"), _file_read("b.py")),
            evidence_items=(_evidence("e1"), _evidence("e2")),
            unknowns=("minor_style_ambiguity",),   # not a blocker
        )
        r = collect_evidence(data)
        assert not r.is_blocked
        assert r.unknowns == ("minor_style_ambiguity",)

    # Guard 5: minimum evidence not met
    def test_bug_fix_needs_2_files(self):
        data = EvidenceCollectionInput(
            task=_task(TaskType.BUG_FIX),
            searches=(_search(),),
            files_read=(_file_read(),),             # only 1 file
            evidence_items=(_evidence("e1"), _evidence("e2")),
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE
        assert r.metadata.get("task_type") == "bug_fix"

    def test_bug_fix_needs_2_evidence_items(self):
        data = EvidenceCollectionInput(
            task=_task(TaskType.BUG_FIX),
            searches=(_search(),),
            files_read=(_file_read("a.py"), _file_read("b.py")),
            evidence_items=(_evidence("e1"),),      # only 1 evidence
        )
        r = collect_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE


# ─────────────────────────────────────────────
# 4. Success path
# ─────────────────────────────────────────────

class TestCollectEvidenceSuccess:
    def test_bug_fix_success_path(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert not r.is_blocked
        assert r.is_ready_for_analysis
        assert r.current_state == State.ANALYSIS
        assert r.next_state == State.ANALYSIS
        assert r.enough_evidence is True

    def test_success_metadata_populated(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert r.metadata.get("task_type") == "bug_fix"
        assert r.metadata.get("evidence_count") == 2
        assert r.metadata.get("files_read_count") == 2
        assert r.metadata.get("search_count") == 1

    def test_success_preserves_evidence_items(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert len(r.evidence_items) == 2

    def test_success_preserves_files_read(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert len(r.files_read) == 2

    def test_success_block_reason_is_none(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert r.block_reason is None


# ─────────────────────────────────────────────
# 5. Minimum evidence thresholds per TaskType
# ─────────────────────────────────────────────

class TestMinimumEvidenceThresholds:

    def _input_for(
        self, task_type: TaskType,
        searches: int = 1, files: int = 1, evidence: int = 1
    ) -> EvidenceCollectionInput:
        return EvidenceCollectionInput(
            task=_task(task_type),
            searches=tuple(_search(f"q{i}") for i in range(searches)),
            files_read=tuple(_file_read(f"src/file{i}.py") for i in range(files)),
            evidence_items=tuple(_evidence(f"e{i}") for i in range(evidence)),
        )

    # ANALYSIS_ONLY: 1 search + (1 file OR 1 evidence)
    def test_analysis_only_passes_with_search_and_file(self):
        r = collect_evidence(self._input_for(TaskType.ANALYSIS_ONLY, searches=1, files=1, evidence=0))
        assert not r.is_blocked

    def test_analysis_only_passes_with_search_and_evidence(self):
        r = collect_evidence(self._input_for(TaskType.ANALYSIS_ONLY, searches=1, files=0, evidence=1))
        assert not r.is_blocked

    def test_analysis_only_fails_with_no_file_or_evidence(self):
        r = collect_evidence(self._input_for(TaskType.ANALYSIS_ONLY, searches=1, files=0, evidence=0))
        assert r.is_blocked

    # UI_TEXT_EDIT / STYLE_CHANGE / I18N_UPDATE / DOCUMENTATION: 1+1+1
    @pytest.mark.parametrize("tt", [
        TaskType.UI_TEXT_EDIT, TaskType.STYLE_CHANGE,
        TaskType.I18N_UPDATE, TaskType.DOCUMENTATION,
    ])
    def test_light_tasks_pass_with_1_1_1(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=1, evidence=1))
        assert not r.is_blocked

    @pytest.mark.parametrize("tt", [
        TaskType.UI_TEXT_EDIT, TaskType.STYLE_CHANGE,
        TaskType.I18N_UPDATE, TaskType.DOCUMENTATION,
    ])
    def test_light_tasks_fail_without_file(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=0, evidence=1))
        assert r.is_blocked

    # BUG_FIX / FEATURE_REQUEST / REFACTOR: 1+2+2
    @pytest.mark.parametrize("tt", [
        TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR,
    ])
    def test_heavy_tasks_pass_with_1_2_2(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=2, evidence=2))
        assert not r.is_blocked

    @pytest.mark.parametrize("tt", [
        TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR,
    ])
    def test_heavy_tasks_fail_with_only_1_file(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=1, evidence=2))
        assert r.is_blocked

    @pytest.mark.parametrize("tt", [
        TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR,
    ])
    def test_heavy_tasks_fail_with_only_1_evidence(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=2, evidence=1))
        assert r.is_blocked

    # CONFIG_CHANGE / CI_CHANGE: 1+2+2
    @pytest.mark.parametrize("tt", [TaskType.CONFIG_CHANGE, TaskType.CI_CHANGE])
    def test_config_tasks_pass_with_1_2_2(self, tt):
        r = collect_evidence(self._input_for(tt, searches=1, files=2, evidence=2))
        assert not r.is_blocked

    # UNKNOWN: 1+1+1
    def test_unknown_passes_with_1_1_1(self):
        r = collect_evidence(self._input_for(TaskType.UNKNOWN, searches=1, files=1, evidence=1))
        assert not r.is_blocked

    def test_unknown_fails_with_no_search(self):
        r = collect_evidence(self._input_for(TaskType.UNKNOWN, searches=0, files=1, evidence=1))
        assert r.is_blocked

    # UNSUPPORTED: always blocked regardless of evidence
    def test_unsupported_always_blocked(self):
        # Even with plenty of evidence
        r = collect_evidence(self._input_for(TaskType.UNSUPPORTED, searches=5, files=5, evidence=5))
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE


# ─────────────────────────────────────────────
# 6. Transition validation
# ─────────────────────────────────────────────

class TestEvidenceCollectionTransitions:
    """Verify produced states match ALLOWED_TRANSITIONS in states.py"""

    def test_evidence_collection_to_analysis_is_valid(self):
        from workflow.states import ALLOWED_TRANSITIONS
        valid = ALLOWED_TRANSITIONS.get(State.EVIDENCE_COLLECTION, set())
        assert State.ANALYSIS in valid

    def test_evidence_collection_to_blocked_is_valid(self):
        from workflow.states import ALLOWED_TRANSITIONS
        valid = ALLOWED_TRANSITIONS.get(State.EVIDENCE_COLLECTION, set())
        assert State.BLOCKED in valid

    def test_task_registered_to_evidence_collection_is_valid(self):
        """Entry: TASK_REGISTERED → EVIDENCE_COLLECTION must be allowed"""
        from workflow.states import ALLOWED_TRANSITIONS
        valid = ALLOWED_TRANSITIONS.get(State.TASK_REGISTERED, set())
        assert State.EVIDENCE_COLLECTION in valid

    def test_collect_evidence_success_produces_analysis(self):
        r = collect_evidence(_enough_for_bug_fix())
        assert r.next_state == State.ANALYSIS

    def test_collect_evidence_blocked_produces_blocked(self):
        r = collect_evidence(EvidenceCollectionInput(task=_task()))
        assert r.next_state == State.BLOCKED
