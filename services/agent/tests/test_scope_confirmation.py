"""
Tests for workflow/scope_confirmation_models.py and workflow/scope_confirmation.py

Coverage:
- ScopeConfirmationResult properties (is_confirmed / is_blocked / is_waiting)
- builder helpers (waiting / blocked / confirmed)
- process_scope_confirmation() — all 6 code paths
- get_post_scope_confirmation_state()
"""
from __future__ import annotations

from workflow.intake_models import (
    AdmissionStatus,
    IntakeResult,
    ProjectCandidate,
    WorkspaceCandidate,
    build_scope_resolution,
)
from workflow.scope_confirmation import (
    get_post_scope_confirmation_state,
    process_scope_confirmation,
)
from workflow.scope_confirmation_models import (
    ScopeConfirmationInput,
    ScopeConfirmationResult,
    build_confirmed_scope,
    build_scope_confirmation_blocked,
    build_scope_confirmation_confirmed,
    build_scope_confirmation_waiting,
)
from workflow.states import RiskLevel, RuntimeBlockReason, State, TaskType

# ─────────────────────────────────────────────
# Helpers / fixtures
# ─────────────────────────────────────────────

def _ws(ws_id="ws1", name="WS One") -> WorkspaceCandidate:
    return WorkspaceCandidate(workspace_id=ws_id, name=name, is_active=True)


def _proj(pid="proj_api", ws_id="ws1", repos=("repo/api",)) -> ProjectCandidate:
    return ProjectCandidate(
        project_id=pid,
        workspace_id=ws_id,
        name=pid.replace("_", " ").title(),
        repo_candidates=repos,
    )


def _intake(
    admission_status: AdmissionStatus = AdmissionStatus.ACCEPTED,
    project_id: str | None = "proj_api",
    confidence: float = 0.85,
    ws_candidates: tuple = (),
    proj_candidates: tuple = (),
) -> IntakeResult:
    scope = build_scope_resolution(
        project_id=project_id,
        confidence=confidence,
        reason="test",
    )
    return IntakeResult(
        admission_status=admission_status,
        normalized_request="fix the pricing bug",
        task_type_candidate=TaskType.BUG_FIX,
        task_type_confidence=0.9,
        risk_candidate=RiskLevel.MEDIUM,
        risk_score=4,
        risk_reasons=("touches payments",),
        sensitive_areas=(),
        scope=scope,
        needs_clarification=False,
        block_reason=None,
        workspace_candidates=ws_candidates,
        project_candidates=proj_candidates,
    )


def _input(
    ir: IntakeResult,
    selected_ws: str | None = None,
    selected_proj: str | None = None,
) -> ScopeConfirmationInput:
    return ScopeConfirmationInput(
        intake_result=ir,
        selected_workspace_id=selected_ws,
        selected_project_id=selected_proj,
        actor_id="905348707240",
    )


# ─────────────────────────────────────────────
# 1. Model properties
# ─────────────────────────────────────────────

class TestScopeConfirmationResultProperties:
    def _make(self, state: State) -> ScopeConfirmationResult:
        ir = _intake()
        scope = build_confirmed_scope(workspace_id="ws1", project_id="proj_api")
        return ScopeConfirmationResult(
            current_state=state,
            confirmed_scope=scope,
            needs_user_action=(state == State.AWAITING_SCOPE_CONFIRMATION),
        )

    def test_is_confirmed_when_task_registered(self):
        r = self._make(State.TASK_REGISTERED)
        assert r.is_confirmed is True
        assert r.is_blocked is False
        assert r.is_waiting is False

    def test_is_blocked_when_blocked(self):
        r = self._make(State.BLOCKED)
        assert r.is_confirmed is False
        assert r.is_blocked is True
        assert r.is_waiting is False

    def test_is_waiting_when_awaiting_scope(self):
        r = self._make(State.AWAITING_SCOPE_CONFIRMATION)
        assert r.is_confirmed is False
        assert r.is_blocked is False
        assert r.is_waiting is True

    def test_is_confirmed_requires_project_id(self):
        # project_id=None → is_confirmed should be False
        scope = build_confirmed_scope(workspace_id="ws1", project_id=None)
        r = ScopeConfirmationResult(
            current_state=State.TASK_REGISTERED,
            confirmed_scope=scope,
            needs_user_action=False,
        )
        assert r.is_confirmed is False


# ─────────────────────────────────────────────
# 2. Builder helpers
# ─────────────────────────────────────────────

class TestBuilders:
    def test_build_confirmed_scope_defaults(self):
        s = build_confirmed_scope(workspace_id="ws1", project_id="proj1")
        assert s.workspace_id == "ws1"
        assert s.project_id == "proj1"
        assert s.confidence == 0.0
        assert s.repo_candidates == ()

    def test_build_confirmed_scope_full(self):
        s = build_confirmed_scope(
            workspace_id="ws1", project_id="proj1",
            repo_candidates=("a", "b"), confidence=0.9, reason="direct"
        )
        assert s.repo_candidates == ("a", "b")
        assert s.confidence == 0.9

    def test_build_waiting_uses_first_ws(self):
        ir = _intake(ws_candidates=(_ws("ws1"), _ws("ws2")))
        r = build_scope_confirmation_waiting(intake_result=ir, reason="test")
        assert r.current_state == State.AWAITING_SCOPE_CONFIRMATION
        assert r.confirmed_scope.workspace_id == "ws1"
        assert r.confirmed_scope.project_id is None
        assert r.needs_user_action is True

    def test_build_waiting_no_ws_candidates(self):
        ir = _intake(ws_candidates=())
        r = build_scope_confirmation_waiting(intake_result=ir, reason="no ws")
        assert r.confirmed_scope.workspace_id is None

    def test_build_blocked_sets_state(self):
        ir = _intake()
        r = build_scope_confirmation_blocked(
            intake_result=ir,
            reason=RuntimeBlockReason.CROSS_REPO_AMBIGUITY,
        )
        assert r.current_state == State.BLOCKED
        assert r.is_blocked
        assert r.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY
        assert r.needs_user_action is False

    def test_build_confirmed_sets_state(self):
        ir = _intake()
        r = build_scope_confirmation_confirmed(
            workspace_id="ws1", project_id="proj_api",
            repo_candidates=("repo/api",), confidence=0.95,
            reason="direct", intake_result=ir,
        )
        assert r.current_state == State.TASK_REGISTERED
        assert r.is_confirmed
        assert r.confirmed_scope.project_id == "proj_api"
        assert r.confirmed_scope.workspace_id == "ws1"


# ─────────────────────────────────────────────
# 3. process_scope_confirmation — all paths
# ─────────────────────────────────────────────

class TestProcessScopeConfirmation:

    # Path 1: intake already BLOCKED
    def test_blocked_intake_returns_blocked(self):
        ir = _intake(admission_status=AdmissionStatus.BLOCKED, project_id=None)
        result = process_scope_confirmation(_input(ir))
        assert result.is_blocked
        assert result.block_reason == RuntimeBlockReason.UNKNOWN_ERROR
        assert result.metadata.get("reason") == "intake_already_blocked"

    # Path 2: direct acceptance — project_id set + ACCEPTED + ws candidate present
    def test_direct_accepted_with_ws_returns_confirmed(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED,
            project_id="proj_api",
            confidence=0.88,
            ws_candidates=(_ws("ws1"),),
        )
        result = process_scope_confirmation(_input(ir))
        assert result.is_confirmed
        assert result.current_state == State.TASK_REGISTERED
        assert result.confirmed_scope.project_id == "proj_api"
        assert result.confirmed_scope.workspace_id == "ws1"
        assert result.metadata.get("source") == "intake_scope"

    # Path 2b: direct acceptance — but no ws candidate → blocked
    def test_direct_accepted_no_ws_returns_blocked(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED,
            project_id="proj_api",
            ws_candidates=(),
        )
        result = process_scope_confirmation(_input(ir))
        assert result.is_blocked
        assert result.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY
        assert result.metadata.get("reason") == "missing_workspace_candidate"

    # Path 3: user provides selected_project_id that matches candidate
    def test_user_selection_valid_project(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(_ws("ws1"),),
            proj_candidates=(_proj("proj_api", "ws1"),),
        )
        result = process_scope_confirmation(
            _input(ir, selected_ws="ws1", selected_proj="proj_api")
        )
        assert result.is_confirmed
        assert result.confirmed_scope.project_id == "proj_api"
        assert result.confirmed_scope.workspace_id == "ws1"
        assert result.confirmed_scope.confidence >= 0.90
        assert result.metadata.get("actor_id") == "905348707240"

    # Path 3b: user provides unknown project_id → back to waiting
    def test_user_selection_invalid_project_stays_waiting(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(_ws("ws1"),),
            proj_candidates=(_proj("proj_api", "ws1"),),
        )
        result = process_scope_confirmation(
            _input(ir, selected_ws="ws1", selected_proj="proj_UNKNOWN")
        )
        assert result.is_waiting
        assert result.metadata.get("selected_project_id") == "proj_UNKNOWN"

    # Path 3c: user selects valid project but workspace inferred from candidates
    def test_user_selection_ws_inferred_from_candidates(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(_ws("ws_inferred"),),
            proj_candidates=(_proj("proj_api", "ws_inferred"),),
        )
        # selected_workspace_id=None → should be inferred from ws_candidates
        result = process_scope_confirmation(
            _input(ir, selected_ws=None, selected_proj="proj_api")
        )
        assert result.is_confirmed
        assert result.confirmed_scope.workspace_id == "ws_inferred"

    # Path 3d: user selects valid project, no ws anywhere → blocked
    def test_user_selection_no_ws_anywhere_blocked(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(),
            proj_candidates=(_proj("proj_api", "ws1"),),
        )
        result = process_scope_confirmation(
            _input(ir, selected_ws=None, selected_proj="proj_api")
        )
        assert result.is_blocked
        assert result.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY

    # Path 4: no user selection, but candidates exist → waiting
    def test_no_selection_with_candidates_stays_waiting(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(_ws("ws1"),),
            proj_candidates=(_proj("proj_api", "ws1"), _proj("proj_web", "ws1")),
        )
        result = process_scope_confirmation(_input(ir))
        assert result.is_waiting
        assert result.metadata.get("candidate_count") == 2

    # Path 5: no user selection AND no candidates → blocked
    def test_no_selection_no_candidates_blocked(self):
        ir = _intake(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            ws_candidates=(),
            proj_candidates=(),
        )
        result = process_scope_confirmation(_input(ir))
        assert result.is_blocked
        assert result.block_reason == RuntimeBlockReason.CROSS_REPO_AMBIGUITY
        assert result.metadata.get("reason") == "no_project_candidates_available"


# ─────────────────────────────────────────────
# 4. get_post_scope_confirmation_state
# ─────────────────────────────────────────────

class TestGetPostScopeConfirmationState:
    def _result(self, state: State) -> ScopeConfirmationResult:
        ir = _intake()
        scope = build_confirmed_scope(workspace_id="ws1", project_id="proj_api")
        return ScopeConfirmationResult(
            current_state=state, confirmed_scope=scope, needs_user_action=False
        )

    def test_returns_task_registered(self):
        r = self._result(State.TASK_REGISTERED)
        assert get_post_scope_confirmation_state(r) == State.TASK_REGISTERED

    def test_returns_blocked(self):
        r = self._result(State.BLOCKED)
        assert get_post_scope_confirmation_state(r) == State.BLOCKED

    def test_returns_awaiting(self):
        r = self._result(State.AWAITING_SCOPE_CONFIRMATION)
        assert get_post_scope_confirmation_state(r) == State.AWAITING_SCOPE_CONFIRMATION


# ─────────────────────────────────────────────
# 5. Transition coverage (state machine rules)
# ─────────────────────────────────────────────

class TestScopeConfirmationTransitions:
    """Verify produced states match ALLOWED_TRANSITIONS in states.py"""

    def test_awaiting_scope_confirmation_to_task_registered(self):
        """AWAITING_SCOPE_CONFIRMATION → TASK_REGISTERED (valid transition)"""
        from workflow.states import ALLOWED_TRANSITIONS
        assert State.TASK_REGISTERED in ALLOWED_TRANSITIONS.get(State.AWAITING_SCOPE_CONFIRMATION, set())

    def test_awaiting_scope_confirmation_to_blocked(self):
        """AWAITING_SCOPE_CONFIRMATION → BLOCKED (valid transition)"""
        from workflow.states import ALLOWED_TRANSITIONS
        assert State.BLOCKED in ALLOWED_TRANSITIONS.get(State.AWAITING_SCOPE_CONFIRMATION, set())

    def test_all_process_results_are_valid_transitions(self):
        """All outputs of process_scope_confirmation must be valid next states from AWAITING_SCOPE_CONFIRMATION"""
        from workflow.states import ALLOWED_TRANSITIONS
        valid = ALLOWED_TRANSITIONS.get(State.AWAITING_SCOPE_CONFIRMATION, set())
        # confirmed → TASK_REGISTERED
        assert State.TASK_REGISTERED in valid
        # still waiting → AWAITING_SCOPE_CONFIRMATION (self-loop allowed)
        assert State.AWAITING_SCOPE_CONFIRMATION in valid
        # blocked → BLOCKED
        assert State.BLOCKED in valid
