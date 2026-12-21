"""
test_states.py — Comprehensive tests for workflow/states.py

Coverage:
  1. All 14 State enum values exist
  2. All state transitions (ALLOWED_TRANSITIONS) are correct
  3. Terminal states (CLOSED, BLOCKED) have no outgoing transitions
  4. can_transition() works for valid and invalid transitions
  5. is_terminal_state(), is_active_state(), is_retryable_state()
  6. Risk level inference from task type and sensitive area
  7. State categorization sets (TERMINAL_STATES, ACTIVE_STATES, RETRYABLE_STATES)
"""
from __future__ import annotations

import pytest

from workflow.states import (
    ACTIVE_STATES,
    ALLOWED_TRANSITIONS,
    CRITICAL_RISK_TASK_TYPES,
    CRITICAL_SENSITIVE_AREAS,
    HIGH_RISK_SENSITIVE_AREAS,
    HIGH_RISK_TASK_TYPES,
    LOW_RISK_TASK_TYPES,
    MEDIUM_RISK_TASK_TYPES,
    RETRYABLE_STATES,
    TERMINAL_STATES,
    AdmissionStatus,
    IntakeBlockReason,
    RiskLevel,
    RuntimeBlockReason,
    SensitiveArea,
    State,
    TaskType,
    can_transition,
    default_risk_for_task_type,
    escalate_risk_by_sensitive_area,
    get_allowed_transitions,
    infer_preliminary_risk,
    is_active_state,
    is_retryable_state,
    is_terminal_state,
)

# ─────────────────────────────────────────────
# 1. State Enum — All 14 states exist
# ─────────────────────────────────────────────

class TestStateEnum:
    ALL_STATES = [
        "intake",
        "awaiting_scope_confirmation",
        "task_registered",
        "evidence_collection",
        "analysis",
        "plan_built",
        "plan_validated",
        "awaiting_approval",
        "execution",
        "post_verification",
        "pr_prepared",
        "feedback",
        "closed",
        "blocked",
    ]

    def test_all_14_states_exist(self):
        assert len(State) == 14, f"Expected 14 states, got {len(State)}"

    @pytest.mark.parametrize("state_value", ALL_STATES)
    def test_state_value_exists(self, state_value):
        assert State(state_value) is not None

    def test_state_values_match_names(self):
        for state in State:
            assert state.value == state.name.lower()

    def test_state_is_str_enum(self):
        assert isinstance(State.INTAKE, str)
        assert State.INTAKE == "intake"


# ─────────────────────────────────────────────
# 2. RiskLevel Enum
# ─────────────────────────────────────────────

class TestRiskLevelEnum:
    def test_all_risk_levels_exist(self):
        assert len(RiskLevel) == 4

    def test_risk_level_values(self):
        assert RiskLevel.LOW.value == "low"
        assert RiskLevel.MEDIUM.value == "medium"
        assert RiskLevel.HIGH.value == "high"
        assert RiskLevel.CRITICAL.value == "critical"


# ─────────────────────────────────────────────
# 3. TaskType Enum
# ─────────────────────────────────────────────

class TestTaskTypeEnum:
    def test_all_task_types_exist(self):
        assert len(TaskType) == 12

    def test_common_task_types(self):
        assert TaskType.BUG_FIX.value == "bug_fix"
        assert TaskType.FEATURE_REQUEST.value == "feature_request"
        assert TaskType.UI_TEXT_EDIT.value == "ui_text_edit"
        assert TaskType.UNSUPPORTED.value == "unsupported"


# ─────────────────────────────────────────────
# 4. SensitiveArea Enum
# ─────────────────────────────────────────────

class TestSensitiveAreaEnum:
    def test_all_sensitive_areas_exist(self):
        assert len(SensitiveArea) == 10

    def test_sensitive_area_values(self):
        assert SensitiveArea.NONE.value == "none"
        assert SensitiveArea.PRICING.value == "pricing"
        assert SensitiveArea.AUTH.value == "auth"
        assert SensitiveArea.SECURITY.value == "security"


# ─────────────────────────────────────────────
# 5. Terminal States
# ─────────────────────────────────────────────

class TestTerminalStates:
    def test_terminal_states_set(self):
        assert TERMINAL_STATES == {State.CLOSED, State.BLOCKED}

    def test_is_terminal_state_closed(self):
        assert is_terminal_state(State.CLOSED) is True

    def test_is_terminal_state_blocked(self):
        assert is_terminal_state(State.BLOCKED) is True

    def test_is_terminal_state_active(self):
        assert is_terminal_state(State.INTAKE) is False
        assert is_terminal_state(State.EXECUTION) is False

    def test_terminal_states_have_no_transitions(self):
        assert ALLOWED_TRANSITIONS[State.CLOSED] == set()
        assert ALLOWED_TRANSITIONS[State.BLOCKED] == set()


# ─────────────────────────────────────────────
# 6. Active States
# ─────────────────────────────────────────────

class TestActiveStates:
    def test_active_states_count(self):
        assert len(ACTIVE_STATES) == 12

    def test_is_active_state_intake(self):
        assert is_active_state(State.INTAKE) is True

    def test_is_active_state_feedback(self):
        assert is_active_state(State.FEEDBACK) is True

    def test_is_active_state_closed(self):
        assert is_active_state(State.CLOSED) is False

    def test_active_and_terminal_are_disjoint(self):
        assert ACTIVE_STATES.isdisjoint(TERMINAL_STATES)

    def test_active_and_terminal_cover_all_states(self):
        all_states = set(State)
        assert ACTIVE_STATES | TERMINAL_STATES == all_states


# ─────────────────────────────────────────────
# 7. Retryable States
# ─────────────────────────────────────────────

class TestRetryableStates:
    def test_retryable_states_set(self):
        expected = {
            State.EVIDENCE_COLLECTION,
            State.ANALYSIS,
            State.PLAN_BUILT,
            State.POST_VERIFICATION,
        }
        assert RETRYABLE_STATES == expected

    def test_is_retryable_state(self):
        assert is_retryable_state(State.EVIDENCE_COLLECTION) is True
        assert is_retryable_state(State.ANALYSIS) is True
        assert is_retryable_state(State.INTAKE) is False


# ─────────────────────────────────────────────
# 8. INTAKE State Transitions
# ─────────────────────────────────────────────

class TestIntakeStateTransitions:
    def test_intake_can_go_to_scope_confirmation(self):
        assert can_transition(State.INTAKE, State.AWAITING_SCOPE_CONFIRMATION)

    def test_intake_can_go_to_task_registered(self):
        assert can_transition(State.INTAKE, State.TASK_REGISTERED)

    def test_intake_can_go_to_blocked(self):
        assert can_transition(State.INTAKE, State.BLOCKED)

    def test_intake_cannot_skip_to_execution(self):
        assert not can_transition(State.INTAKE, State.EXECUTION)

    def test_intake_cannot_go_to_closed(self):
        assert not can_transition(State.INTAKE, State.CLOSED)


# ─────────────────────────────────────────────
# 9. AWAITING_SCOPE_CONFIRMATION State Transitions
# ─────────────────────────────────────────────

class TestAwaitingScopeConfirmationTransitions:
    def test_scope_confirmation_can_self_loop(self):
        """Invalid selection → re-show picker"""
        assert can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.AWAITING_SCOPE_CONFIRMATION
        )

    def test_scope_confirmation_can_go_to_task_registered(self):
        assert can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.TASK_REGISTERED
        )

    def test_scope_confirmation_can_go_to_closed(self):
        """User cancels"""
        assert can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.CLOSED
        )

    def test_scope_confirmation_can_go_to_blocked(self):
        assert can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.BLOCKED
        )

    def test_scope_confirmation_cannot_skip_to_execution(self):
        assert not can_transition(
            State.AWAITING_SCOPE_CONFIRMATION,
            State.EXECUTION
        )


# ─────────────────────────────────────────────
# 10. FEEDBACK State Transitions
# ─────────────────────────────────────────────

class TestFeedbackStateTransitions:
    def test_feedback_can_go_to_closed(self):
        assert can_transition(State.FEEDBACK, State.CLOSED)

    def test_feedback_can_go_to_plan_built(self):
        """User requests changes"""
        assert can_transition(State.FEEDBACK, State.PLAN_BUILT)

    def test_feedback_can_go_to_evidence_collection(self):
        """Major rework needed"""
        assert can_transition(State.FEEDBACK, State.EVIDENCE_COLLECTION)

    def test_feedback_can_go_to_blocked(self):
        assert can_transition(State.FEEDBACK, State.BLOCKED)

    def test_feedback_cannot_skip_to_execution(self):
        assert not can_transition(State.FEEDBACK, State.EXECUTION)


# ─────────────────────────────────────────────
# 11. Happy Path Transitions
# ─────────────────────────────────────────────

class TestHappyPathTransitions:
    HAPPY_PATH = [
        (State.INTAKE, State.TASK_REGISTERED),
        (State.TASK_REGISTERED, State.EVIDENCE_COLLECTION),
        (State.EVIDENCE_COLLECTION, State.ANALYSIS),
        (State.ANALYSIS, State.PLAN_BUILT),
        (State.PLAN_BUILT, State.PLAN_VALIDATED),
        (State.PLAN_VALIDATED, State.EXECUTION),
        (State.EXECUTION, State.POST_VERIFICATION),
        (State.POST_VERIFICATION, State.PR_PREPARED),
        (State.PR_PREPARED, State.FEEDBACK),
        (State.FEEDBACK, State.CLOSED),
    ]

    @pytest.mark.parametrize("from_state,to_state", HAPPY_PATH)
    def test_happy_path_transition_allowed(self, from_state, to_state):
        assert can_transition(from_state, to_state), \
            f"Expected {from_state} → {to_state} to be allowed"

    def test_full_happy_path(self):
        """Verify the complete happy path is valid"""
        for from_state, to_state in self.HAPPY_PATH:
            assert can_transition(from_state, to_state)


# ─────────────────────────────────────────────
# 12. Approval Path Transitions
# ─────────────────────────────────────────────

class TestApprovalPathTransitions:
    def test_plan_validated_can_go_to_awaiting_approval(self):
        assert can_transition(State.PLAN_VALIDATED, State.AWAITING_APPROVAL)

    def test_awaiting_approval_can_go_to_execution(self):
        assert can_transition(State.AWAITING_APPROVAL, State.EXECUTION)

    def test_awaiting_approval_can_go_to_closed(self):
        """Approval rejected"""
        assert can_transition(State.AWAITING_APPROVAL, State.CLOSED)

    def test_awaiting_approval_can_go_to_blocked(self):
        assert can_transition(State.AWAITING_APPROVAL, State.BLOCKED)


# ─────────────────────────────────────────────
# 13. Invalid Transitions
# ─────────────────────────────────────────────

class TestInvalidTransitions:
    INVALID_TRANSITIONS = [
        (State.INTAKE, State.EXECUTION),
        (State.INTAKE, State.PR_PREPARED),
        (State.TASK_REGISTERED, State.PR_PREPARED),
        (State.EVIDENCE_COLLECTION, State.EXECUTION),
        (State.ANALYSIS, State.EXECUTION),
        (State.CLOSED, State.INTAKE),
        (State.BLOCKED, State.INTAKE),
        (State.CLOSED, State.EXECUTION),
        (State.BLOCKED, State.EXECUTION),
    ]

    @pytest.mark.parametrize("from_state,to_state", INVALID_TRANSITIONS)
    def test_invalid_transition_rejected(self, from_state, to_state):
        assert not can_transition(from_state, to_state), \
            f"Expected {from_state} → {to_state} to be rejected"


# ─────────────────────────────────────────────
# 14. get_allowed_transitions()
# ─────────────────────────────────────────────

class TestGetAllowedTransitions:
    def test_returns_set(self):
        result = get_allowed_transitions(State.INTAKE)
        assert isinstance(result, set)

    def test_intake_allowed_transitions(self):
        allowed = get_allowed_transitions(State.INTAKE)
        expected = {
            State.AWAITING_SCOPE_CONFIRMATION,
            State.TASK_REGISTERED,
            State.BLOCKED,
        }
        assert allowed == expected

    def test_closed_has_no_transitions(self):
        assert get_allowed_transitions(State.CLOSED) == set()

    def test_blocked_has_no_transitions(self):
        assert get_allowed_transitions(State.BLOCKED) == set()


# ─────────────────────────────────────────────
# 15. Risk Level by Task Type
# ─────────────────────────────────────────────

class TestDefaultRiskForTaskType:
    def test_low_risk_task_types(self):
        for tt in LOW_RISK_TASK_TYPES:
            assert default_risk_for_task_type(tt) == RiskLevel.LOW

    def test_medium_risk_task_types(self):
        for tt in MEDIUM_RISK_TASK_TYPES:
            assert default_risk_for_task_type(tt) == RiskLevel.MEDIUM

    def test_high_risk_task_types(self):
        for tt in HIGH_RISK_TASK_TYPES:
            assert default_risk_for_task_type(tt) == RiskLevel.HIGH

    def test_critical_risk_task_types(self):
        for tt in CRITICAL_RISK_TASK_TYPES:
            assert default_risk_for_task_type(tt) == RiskLevel.CRITICAL

    def test_ui_text_edit_is_low(self):
        assert default_risk_for_task_type(TaskType.UI_TEXT_EDIT) == RiskLevel.LOW

    def test_bug_fix_is_medium(self):
        assert default_risk_for_task_type(TaskType.BUG_FIX) == RiskLevel.MEDIUM

    def test_config_change_is_high(self):
        assert default_risk_for_task_type(TaskType.CONFIG_CHANGE) == RiskLevel.HIGH

    def test_ci_change_is_critical(self):
        assert default_risk_for_task_type(TaskType.CI_CHANGE) == RiskLevel.CRITICAL

    def test_unknown_defaults_to_medium(self):
        assert default_risk_for_task_type(TaskType.UNKNOWN) == RiskLevel.MEDIUM


# ─────────────────────────────────────────────
# 16. Risk Escalation by Sensitive Area
# ─────────────────────────────────────────────

class TestEscalateRiskBySensitiveArea:
    def test_none_sensitive_area_no_escalation(self):
        assert escalate_risk_by_sensitive_area(RiskLevel.LOW, SensitiveArea.NONE) == RiskLevel.LOW
        assert escalate_risk_by_sensitive_area(RiskLevel.MEDIUM, SensitiveArea.NONE) == RiskLevel.MEDIUM

    def test_critical_area_always_critical(self):
        for area in CRITICAL_SENSITIVE_AREAS:
            assert escalate_risk_by_sensitive_area(RiskLevel.LOW, area) == RiskLevel.CRITICAL
            assert escalate_risk_by_sensitive_area(RiskLevel.MEDIUM, area) == RiskLevel.CRITICAL
            assert escalate_risk_by_sensitive_area(RiskLevel.HIGH, area) == RiskLevel.CRITICAL

    def test_high_risk_area_escalates_low_to_high(self):
        for area in HIGH_RISK_SENSITIVE_AREAS:
            assert escalate_risk_by_sensitive_area(RiskLevel.LOW, area) == RiskLevel.HIGH

    def test_high_risk_area_escalates_medium_to_high(self):
        for area in HIGH_RISK_SENSITIVE_AREAS:
            assert escalate_risk_by_sensitive_area(RiskLevel.MEDIUM, area) == RiskLevel.HIGH

    def test_high_risk_area_keeps_high(self):
        for area in HIGH_RISK_SENSITIVE_AREAS:
            assert escalate_risk_by_sensitive_area(RiskLevel.HIGH, area) == RiskLevel.HIGH

    def test_pricing_escalates_to_high(self):
        assert escalate_risk_by_sensitive_area(RiskLevel.LOW, SensitiveArea.PRICING) == RiskLevel.HIGH

    def test_security_escalates_to_critical(self):
        assert escalate_risk_by_sensitive_area(RiskLevel.LOW, SensitiveArea.SECURITY) == RiskLevel.CRITICAL

    def test_deployment_escalates_to_critical(self):
        assert escalate_risk_by_sensitive_area(RiskLevel.MEDIUM, SensitiveArea.DEPLOYMENT) == RiskLevel.CRITICAL


# ─────────────────────────────────────────────
# 17. Infer Preliminary Risk
# ─────────────────────────────────────────────

class TestInferPreliminaryRisk:
    def test_ui_text_no_sensitive_area(self):
        risk = infer_preliminary_risk(TaskType.UI_TEXT_EDIT)
        assert risk == RiskLevel.LOW

    def test_ui_text_with_pricing(self):
        risk = infer_preliminary_risk(TaskType.UI_TEXT_EDIT, SensitiveArea.PRICING)
        assert risk == RiskLevel.HIGH

    def test_bug_fix_no_sensitive_area(self):
        risk = infer_preliminary_risk(TaskType.BUG_FIX)
        assert risk == RiskLevel.MEDIUM

    def test_bug_fix_with_auth(self):
        risk = infer_preliminary_risk(TaskType.BUG_FIX, SensitiveArea.AUTH)
        assert risk == RiskLevel.HIGH

    def test_bug_fix_with_security(self):
        risk = infer_preliminary_risk(TaskType.BUG_FIX, SensitiveArea.SECURITY)
        assert risk == RiskLevel.CRITICAL

    def test_ci_change_always_critical(self):
        risk = infer_preliminary_risk(TaskType.CI_CHANGE, SensitiveArea.NONE)
        assert risk == RiskLevel.CRITICAL


# ─────────────────────────────────────────────
# 18. AdmissionStatus Enum
# ─────────────────────────────────────────────

class TestAdmissionStatusEnum:
    def test_all_admission_statuses_exist(self):
        assert len(AdmissionStatus) == 4

    def test_admission_status_values(self):
        assert AdmissionStatus.ACCEPTED.value == "accepted"
        assert AdmissionStatus.NEEDS_CLARIFICATION.value == "needs_clarification"
        assert AdmissionStatus.BLOCKED.value == "blocked"


# ─────────────────────────────────────────────
# 19. IntakeBlockReason Enum
# ─────────────────────────────────────────────

class TestIntakeBlockReasonEnum:
    def test_all_intake_block_reasons_exist(self):
        assert len(IntakeBlockReason) == 10

    def test_intake_block_reason_values(self):
        assert IntakeBlockReason.MISSING_REQUEST.value == "missing_request"
        assert IntakeBlockReason.ACTOR_NOT_AUTHORIZED.value == "actor_not_authorized"
        assert IntakeBlockReason.UNSUPPORTED_REQUEST.value == "unsupported_request_type"


# ─────────────────────────────────────────────
# 20. RuntimeBlockReason Enum
# ─────────────────────────────────────────────

class TestRuntimeBlockReasonEnum:
    def test_all_runtime_block_reasons_exist(self):
        assert len(RuntimeBlockReason) == 13

    def test_runtime_block_reason_values(self):
        assert RuntimeBlockReason.MISSING_EVIDENCE.value == "missing_evidence"
        assert RuntimeBlockReason.APPROVAL_REJECTED.value == "approval_rejected"
        assert RuntimeBlockReason.EXECUTION_FAILED.value == "execution_failed"


# ─────────────────────────────────────────────
# 21. All States Have Transition Rules
# ─────────────────────────────────────────────

class TestAllStatesHaveTransitionRules:
    def test_every_state_in_allowed_transitions(self):
        for state in State:
            assert state in ALLOWED_TRANSITIONS, \
                f"State {state} missing from ALLOWED_TRANSITIONS"

    def test_transition_targets_are_valid_states(self):
        for from_state, targets in ALLOWED_TRANSITIONS.items():
            for to_state in targets:
                assert to_state in State, \
                    f"Invalid transition target {to_state} from {from_state}"
