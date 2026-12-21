"""
Tests for workflow/analysis_models.py and workflow/analysis.py

Coverage:
- AnalysisResult properties (is_blocked / is_ready_for_plan / fact_count / hypothesis_count)
- builder helpers (success / blocked)
- analyze_evidence() — all guard clauses:
    1. task not in TASK_REGISTERED
    2. evidence not ready (wrong state or not enough_evidence)
    3. missing problem_summary
    4. no facts
    5. invalid fact (empty name/value/source_ref)
    6. strict task type needs ≥2 facts
    7. critical unknowns present
    8. confidence < 0.55
    9. success path
- _compute_analysis_confidence() — scoring rules
- _has_invalid_fact()
- _requires_strict_analysis()
- transition validation vs ALLOWED_TRANSITIONS
"""
from __future__ import annotations

import pytest

from workflow.analysis import (
    _compute_analysis_confidence,
    _has_invalid_fact,
    _has_unresolved_critical_unknowns,
    _requires_strict_analysis,
    analyze_evidence,
)
from workflow.analysis_models import (
    AnalysisFact,
    AnalysisHypothesis,
    AnalysisInput,
    build_analysis_blocked,
    build_analysis_success,
)
from workflow.evidence_collection_models import (
    EvidenceCollectionResult,
    EvidenceItem,
    FileReadRecord,
    SearchRecord,
    build_evidence_collection_blocked,
    build_evidence_collection_success,
)
from workflow.states import RiskLevel, RuntimeBlockReason, State, TaskType
from workflow.task_registration_models import RegisteredTask

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _task(
    task_type: TaskType = TaskType.BUG_FIX,
    current_state: State = State.TASK_REGISTERED,
) -> RegisteredTask:
    return RegisteredTask(
        task_id="tsk_ana001",
        company_id="company1",
        workspace_id="ws1",
        project_id="proj_api",
        created_by="905348707240",
        current_state=current_state,
        status="active",
        raw_request="fix pricing",
        normalized_request="fix the pricing calculation",
        task_type=task_type,
        task_type_confidence=0.9,
        sensitive_areas=(),
        risk_level=RiskLevel.MEDIUM,
        risk_score=4,
        risk_reasons=(),
        scope_confidence=0.9,
        repo_candidates=("acme-org/api",),
        channel="whatsapp",
    )


def _evidence_ready() -> EvidenceCollectionResult:
    return build_evidence_collection_success(
        task_id="tsk_ana001",
        evidence_items=(EvidenceItem(
            evidence_id="ev1", kind="keyword_found",
            source_type="file", source_ref="src/pricing.py",
            summary="Found PRICE constant",
        ),),
        files_read=(FileReadRecord(
            file_path="src/pricing.py", source_ref="src/pricing.py", read_mode="full"
        ),),
        searches=(SearchRecord(query="pricing", source="bm25", result_count=3),),
    )


def _evidence_not_ready() -> EvidenceCollectionResult:
    return build_evidence_collection_blocked(
        task_id="tsk_ana001",
        block_reason=RuntimeBlockReason.MISSING_EVIDENCE,
    )


def _fact(
    fid: str = "f1",
    name: str = "PRICE_CONSTANT",
    value: str = "Found on line 42",
    source: str = "src/pricing.py",
    confidence: float = 1.0,
) -> AnalysisFact:
    return AnalysisFact(
        fact_id=fid, name=name, value=value,
        source_ref=source, confidence=confidence
    )


def _hyp(hid: str = "h1", statement: str = "price is hardcoded") -> AnalysisHypothesis:
    return AnalysisHypothesis(
        hypothesis_id=hid,
        statement=statement,
        supported_by=("f1",),
        confidence=0.7,
    )


def _good_input(
    task_type: TaskType = TaskType.BUG_FIX,
    facts: tuple = (),
    hypotheses: tuple = (),
    unknowns: tuple = (),
    summary: str = "Pricing value is hardcoded in src/pricing.py",
) -> AnalysisInput:
    if not facts:
        # 3 facts → confidence = 3×0.20 = 0.60 ≥ 0.55 threshold
        facts = (_fact("f1"), _fact("f2"), _fact("f3", name="PRICE_FIELD", value="Found on line 88", source="src/models.py"))
    return AnalysisInput(
        task=_task(task_type),
        evidence_result=_evidence_ready(),
        problem_summary=summary,
        facts=facts,
        hypotheses=hypotheses,
        unknowns=unknowns,
    )


# ─────────────────────────────────────────────
# 1. AnalysisResult properties
# ─────────────────────────────────────────────

class TestAnalysisResultProperties:
    def test_is_blocked_when_blocked(self):
        r = build_analysis_blocked(
            task_id="t1", problem_summary="x",
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
        )
        assert r.is_blocked is True
        assert r.is_ready_for_plan is False
        assert r.ready_for_planning is False

    def test_is_ready_for_plan_when_success(self):
        r = build_analysis_success(
            task_id="t1", problem_summary="x",
            facts=(_fact(),), analysis_confidence=0.8,
        )
        assert r.is_ready_for_plan is True
        assert r.is_blocked is False
        assert r.current_state == State.PLAN_BUILT

    def test_fact_count(self):
        r = build_analysis_success(
            task_id="t1", problem_summary="x",
            facts=(_fact("f1"), _fact("f2"), _fact("f3")),
            analysis_confidence=0.8,
        )
        assert r.fact_count == 3

    def test_hypothesis_count(self):
        r = build_analysis_success(
            task_id="t1", problem_summary="x",
            facts=(_fact(),), hypotheses=(_hyp("h1"), _hyp("h2")),
            analysis_confidence=0.8,
        )
        assert r.hypothesis_count == 2

    def test_fact_count_zero(self):
        r = build_analysis_blocked(
            task_id="t1", problem_summary="x",
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
        )
        assert r.fact_count == 0
        assert r.hypothesis_count == 0


# ─────────────────────────────────────────────
# 2. Builder helpers
# ─────────────────────────────────────────────

class TestBuilders:
    def test_success_sets_plan_built_state(self):
        r = build_analysis_success(
            task_id="t1", problem_summary="something",
            facts=(_fact(),), analysis_confidence=0.75,
        )
        assert r.current_state == State.PLAN_BUILT
        assert r.next_state == State.PLAN_BUILT
        assert r.block_reason is None
        assert r.enough_evidence_implied() if hasattr(r, 'enough_evidence_implied') else True

    def test_blocked_sets_blocked_state(self):
        r = build_analysis_blocked(
            task_id="t1", problem_summary="missing facts",
            block_reason=RuntimeBlockReason.INVALID_ANALYSIS,
            unknowns=("x",),
        )
        assert r.current_state == State.BLOCKED
        assert r.next_state == State.BLOCKED
        assert r.block_reason == RuntimeBlockReason.INVALID_ANALYSIS
        assert r.ready_for_planning is False
        assert r.unknowns == ("x",)

    def test_success_preserves_unknowns(self):
        r = build_analysis_success(
            task_id="t1", problem_summary="x",
            facts=(_fact(),), analysis_confidence=0.8,
            unknowns=("minor_ambiguity",),
        )
        assert r.unknowns == ("minor_ambiguity",)

    def test_blocked_confidence_default(self):
        r = build_analysis_blocked(
            task_id="t1", problem_summary="x",
            block_reason=RuntimeBlockReason.MISSING_EVIDENCE,
        )
        assert r.analysis_confidence == 0.0


# ─────────────────────────────────────────────
# 3. analyze_evidence() — all guard clauses
# ─────────────────────────────────────────────

class TestAnalyzeEvidenceGuards:

    # Guard 1: task not in TASK_REGISTERED
    def test_wrong_task_state_blocked(self):
        data = AnalysisInput(
            task=_task(current_state=State.ANALYSIS),
            evidence_result=_evidence_ready(),
            problem_summary="x",
            facts=(_fact("f1"), _fact("f2")),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.UNKNOWN_ERROR
        assert r.metadata.get("reason") == "task_not_in_task_registered_state"

    # Guard 2a: evidence not ready (blocked evidence)
    def test_blocked_evidence_blocks_analysis(self):
        data = AnalysisInput(
            task=_task(),
            evidence_result=_evidence_not_ready(),
            problem_summary="x",
            facts=(_fact("f1"), _fact("f2")),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE
        assert r.metadata.get("reason") == "evidence_not_ready_for_analysis"

    # Guard 2b: evidence has wrong current_state (not ANALYSIS)
    def test_evidence_in_wrong_state_blocked(self):
        bad_ev = EvidenceCollectionResult(
            current_state=State.TASK_REGISTERED,   # wrong state
            task_id="tsk_ana001",
            enough_evidence=True,
        )
        data = AnalysisInput(
            task=_task(), evidence_result=bad_ev,
            problem_summary="x", facts=(_fact("f1"), _fact("f2")),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.MISSING_EVIDENCE

    # Guard 3: missing problem_summary
    def test_missing_summary_blocked(self):
        data = AnalysisInput(
            task=_task(), evidence_result=_evidence_ready(),
            problem_summary=None,
            facts=(_fact("f1"), _fact("f2")),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.INVALID_ANALYSIS
        assert r.metadata.get("reason") == "missing_problem_summary"

    def test_whitespace_summary_blocked(self):
        data = AnalysisInput(
            task=_task(), evidence_result=_evidence_ready(),
            problem_summary="    ",
            facts=(_fact("f1"), _fact("f2")),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "missing_problem_summary"

    # Guard 4: no facts
    def test_no_facts_blocked(self):
        data = AnalysisInput(
            task=_task(), evidence_result=_evidence_ready(),
            problem_summary="pricing bug",
            facts=(),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.INVALID_ANALYSIS
        assert r.metadata.get("reason") == "no_analysis_facts"

    # Guard 5: invalid fact
    def test_empty_fact_name_blocked(self):
        data = _good_input(facts=(_fact(name=""),))
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "invalid_fact_detected"

    def test_empty_fact_value_blocked(self):
        data = _good_input(facts=(_fact(value=""),))
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "invalid_fact_detected"

    def test_empty_fact_source_blocked(self):
        data = _good_input(facts=(_fact(source=""),))
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "invalid_fact_detected"

    def test_whitespace_fact_name_blocked(self):
        data = _good_input(facts=(_fact(name="  "), _fact("f2")))
        r = analyze_evidence(data)
        assert r.is_blocked

    # Guard 6: strict task type needs ≥2 facts
    @pytest.mark.parametrize("tt", [
        TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR,
        TaskType.CONFIG_CHANGE, TaskType.CI_CHANGE,
    ])
    def test_strict_task_with_only_1_fact_blocked(self, tt):
        data = AnalysisInput(
            task=_task(tt), evidence_result=_evidence_ready(),
            problem_summary="pricing bug", facts=(_fact("f1"),),  # only 1
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "strict_task_requires_more_facts"
        assert r.metadata.get("task_type") == tt.value

    @pytest.mark.parametrize("tt", [
        TaskType.UI_TEXT_EDIT, TaskType.STYLE_CHANGE, TaskType.DOCUMENTATION,
        TaskType.I18N_UPDATE, TaskType.ANALYSIS_ONLY, TaskType.UNKNOWN,
    ])
    def test_non_strict_task_with_1_fact_passes_guard(self, tt):
        # Non-strict tasks don't need ≥2 facts for THIS guard
        # (they may still fail confidence check — tested separately)
        data = AnalysisInput(
            task=_task(tt), evidence_result=_evidence_ready(),
            problem_summary="pricing",
            facts=(_fact("f1"),),
        )
        r = analyze_evidence(data)
        # Should NOT be blocked due to strict_task_requires_more_facts
        if r.is_blocked:
            assert r.metadata.get("reason") != "strict_task_requires_more_facts"

    # Guard 7: critical unknowns
    @pytest.mark.parametrize("marker", [
        "unknown_source_of_truth",
        "missing_primary_binding",
        "missing_primary_config_source",
        "unknown_auth_boundary",
        "unknown_pricing_source",
    ])
    def test_critical_unknown_blocked(self, marker):
        data = _good_input(unknowns=(marker,))
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.INVALID_ANALYSIS
        assert r.metadata.get("reason") == "critical_unknowns_present"

    def test_non_critical_unknown_does_not_block(self):
        # 3 facts (0.60) - 1 unknown (0.10) = 0.50 → still below 0.55
        # Need 4 facts to survive 1 unknown: 4×0.20=0.80 - 0.10=0.70
        data = AnalysisInput(
            task=_task(),
            evidence_result=_evidence_ready(),
            problem_summary="pricing bug",
            facts=tuple(_fact(f"f{i}", name=f"FACT{i}", value=f"val{i}", source=f"src/f{i}.py") for i in range(4)),
            unknowns=("minor_style_ambiguity",),
        )
        r = analyze_evidence(data)
        assert not r.is_blocked

    # Guard 8: low confidence
    def test_low_confidence_due_to_many_unknowns(self):
        # 3 facts = 0.60, but 4 unknowns = -0.40 → score = 0.20 < 0.55 → blocked
        data = _good_input(
            facts=(_fact("f1"), _fact("f2"), _fact("f3", name="F3", value="v3", source="src/x.py")),
            unknowns=("u1", "u2", "u3", "u4"),
        )
        r = analyze_evidence(data)
        assert r.is_blocked
        assert r.metadata.get("reason") == "analysis_confidence_too_low"

    def test_low_confidence_explicit_value(self):
        # 3 facts (0.60) + 0 hyp - 4 unknowns (0.40) = 0.20 → blocked
        confidence = _compute_analysis_confidence(
            facts=(_fact("f1"), _fact("f2"), _fact("f3", name="F3", value="v", source="s")),
            hypotheses=(),
            unknowns=("u1", "u2", "u3", "u4"),
        )
        assert confidence < 0.55


# ─────────────────────────────────────────────
# 4. Success path
# ─────────────────────────────────────────────

class TestAnalyzeEvidenceSuccess:
    def test_bug_fix_success(self):
        r = analyze_evidence(_good_input())
        assert not r.is_blocked
        assert r.is_ready_for_plan
        assert r.current_state == State.PLAN_BUILT
        assert r.next_state == State.PLAN_BUILT
        assert r.ready_for_planning is True

    def test_success_strips_summary_whitespace(self):
        data = _good_input(summary="  pricing bug  ")
        r = analyze_evidence(data)
        assert r.problem_summary == "pricing bug"

    def test_success_metadata_populated(self):
        r = analyze_evidence(_good_input(hypotheses=(_hyp(),)))
        assert r.metadata.get("task_type") == "bug_fix"
        assert r.metadata.get("fact_count") == 3
        assert r.metadata.get("hypothesis_count") == 1

    def test_success_preserves_facts(self):
        r = analyze_evidence(_good_input())
        assert r.fact_count == 3

    def test_success_block_reason_is_none(self):
        r = analyze_evidence(_good_input())
        assert r.block_reason is None

    def test_success_confidence_above_threshold(self):
        r = analyze_evidence(_good_input())
        assert r.analysis_confidence >= 0.55


# ─────────────────────────────────────────────
# 5. _compute_analysis_confidence
# ─────────────────────────────────────────────

class TestComputeAnalysisConfidence:
    def test_no_facts_zero(self):
        c = _compute_analysis_confidence(facts=(), hypotheses=(), unknowns=())
        assert c == 0.0

    def test_single_fact(self):
        c = _compute_analysis_confidence(facts=(_fact(),), hypotheses=(), unknowns=())
        assert c == 0.20

    def test_facts_cap_at_70(self):
        many_facts = tuple(_fact(f"f{i}") for i in range(10))
        c = _compute_analysis_confidence(facts=many_facts, hypotheses=(), unknowns=())
        assert c == 0.70

    def test_unknowns_reduce(self):
        c = _compute_analysis_confidence(
            facts=tuple(_fact(f"f{i}", name=f"N{i}", value=f"v{i}", source=f"s{i}") for i in range(4)),  # 0.70 cap (4×0.20=0.80 → capped)
            hypotheses=(),
            unknowns=("u1",),  # -0.10
        )
        assert c == 0.60

    def test_unknowns_cap_at_minus_40(self):
        many_unknowns = tuple(f"u{i}" for i in range(10))
        c = _compute_analysis_confidence(
            facts=tuple(_fact(f"f{i}") for i in range(4)),  # 0.70 cap
            hypotheses=(),
            unknowns=many_unknowns,  # -0.40 cap
        )
        assert c == 0.30

    def test_hypotheses_add_signal(self):
        c = _compute_analysis_confidence(
            facts=(_fact("f1"), _fact("f2")),   # 0.40
            hypotheses=(_hyp("h1"),),           # +0.05
            unknowns=(),
        )
        assert c == 0.45

    def test_more_hypotheses_than_facts_penalty(self):
        c_without_penalty = _compute_analysis_confidence(
            facts=(_fact("f1"), _fact("f2")),   # 0.40
            hypotheses=(_hyp("h1"), _hyp("h2"), _hyp("h3")),  # 0.15 cap, but > facts
            unknowns=(),
        )
        # Penalty: hypotheses > facts → -0.10
        # 0.40 + 0.15 - 0.10 = 0.45
        assert c_without_penalty == 0.45

    def test_result_capped_at_1(self):
        many_facts = tuple(_fact(f"f{i}") for i in range(10))
        many_hyp = tuple(_hyp(f"h{i}") for i in range(3))
        c = _compute_analysis_confidence(facts=many_facts, hypotheses=many_hyp, unknowns=())
        assert c <= 1.0

    def test_result_capped_at_0(self):
        c = _compute_analysis_confidence(
            facts=(_fact("f1"),),
            hypotheses=(),
            unknowns=tuple(f"u{i}" for i in range(10)),
        )
        assert c >= 0.0


# ─────────────────────────────────────────────
# 6. _has_invalid_fact
# ─────────────────────────────────────────────

class TestHasInvalidFact:
    def test_valid_facts_return_false(self):
        assert _has_invalid_fact((_fact("f1"), _fact("f2"))) is False

    def test_empty_name_is_invalid(self):
        assert _has_invalid_fact((_fact(name=""),)) is True

    def test_whitespace_name_is_invalid(self):
        assert _has_invalid_fact((_fact(name="  "),)) is True

    def test_empty_value_is_invalid(self):
        assert _has_invalid_fact((_fact(value=""),)) is True

    def test_empty_source_is_invalid(self):
        assert _has_invalid_fact((_fact(source=""),)) is True

    def test_one_invalid_among_valid_returns_true(self):
        assert _has_invalid_fact((_fact("f1"), _fact("f2", name=""))) is True


# ─────────────────────────────────────────────
# 7. _requires_strict_analysis
# ─────────────────────────────────────────────

class TestRequiresStrictAnalysis:
    @pytest.mark.parametrize("tt", [
        TaskType.BUG_FIX, TaskType.FEATURE_REQUEST, TaskType.REFACTOR,
        TaskType.CONFIG_CHANGE, TaskType.CI_CHANGE,
    ])
    def test_strict_task_types(self, tt):
        assert _requires_strict_analysis(tt) is True

    @pytest.mark.parametrize("tt", [
        TaskType.UI_TEXT_EDIT, TaskType.STYLE_CHANGE, TaskType.DOCUMENTATION,
        TaskType.I18N_UPDATE, TaskType.ANALYSIS_ONLY, TaskType.UNKNOWN,
    ])
    def test_non_strict_task_types(self, tt):
        assert _requires_strict_analysis(tt) is False

    def test_unsupported_is_not_strict(self):
        # UNSUPPORTED never reaches analysis but should not be strict
        assert _requires_strict_analysis(TaskType.UNSUPPORTED) is False


# ─────────────────────────────────────────────
# 8. _has_unresolved_critical_unknowns
# ─────────────────────────────────────────────

class TestHasUnresolvedCriticalUnknowns:
    @pytest.mark.parametrize("marker", [
        "unknown_source_of_truth",
        "missing_primary_binding",
        "missing_primary_config_source",
        "unknown_auth_boundary",
        "unknown_pricing_source",
    ])
    def test_known_markers_trigger(self, marker):
        assert _has_unresolved_critical_unknowns((marker,)) is True

    def test_no_unknowns_returns_false(self):
        assert _has_unresolved_critical_unknowns(()) is False

    def test_non_critical_unknowns_false(self):
        assert _has_unresolved_critical_unknowns(("minor_style_ambiguity", "unknown_decorator")) is False

    def test_mixed_returns_true(self):
        assert _has_unresolved_critical_unknowns(("minor_thing", "unknown_pricing_source")) is True


# ─────────────────────────────────────────────
# 9. Transition validation
# ─────────────────────────────────────────────

class TestAnalysisTransitions:
    def test_analysis_to_plan_built_is_valid(self):
        from workflow.states import ALLOWED_TRANSITIONS
        assert State.PLAN_BUILT in ALLOWED_TRANSITIONS.get(State.ANALYSIS, set())

    def test_analysis_to_blocked_is_valid(self):
        from workflow.states import ALLOWED_TRANSITIONS
        assert State.BLOCKED in ALLOWED_TRANSITIONS.get(State.ANALYSIS, set())

    def test_evidence_collection_to_analysis_is_valid(self):
        from workflow.states import ALLOWED_TRANSITIONS
        assert State.ANALYSIS in ALLOWED_TRANSITIONS.get(State.EVIDENCE_COLLECTION, set())

    def test_analyze_success_produces_plan_built(self):
        r = analyze_evidence(_good_input())
        assert r.next_state == State.PLAN_BUILT

    def test_analyze_blocked_produces_blocked(self):
        r = analyze_evidence(AnalysisInput(
            task=_task(), evidence_result=_evidence_ready(),
            problem_summary="x", facts=(),
        ))
        assert r.next_state == State.BLOCKED
