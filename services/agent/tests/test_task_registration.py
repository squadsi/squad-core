"""
Tests for workflow/task_registration_models.py and workflow/task_registration.py

Coverage:
- TaskRegistrationResult properties (is_registered / task_id)
- _validate_registration_readiness() — all rejection reasons
- _build_task_seed() — correct field mapping from input → seed
- register_task() — success path + all failure paths
- _generate_task_id() — format, uniqueness
- Full integration: IntakeInput + IntakeResult + ScopeConfirmationResult → RegisteredTask
"""
from __future__ import annotations

from workflow.intake_models import (
    ActorContext,
    AdmissionStatus,
    IntakeInput,
    IntakeResult,
    ProjectCandidate,
    WorkspaceCandidate,
    build_scope_resolution,
)
from workflow.scope_confirmation_models import (
    build_scope_confirmation_blocked,
    build_scope_confirmation_confirmed,
    build_scope_confirmation_waiting,
)
from workflow.states import RiskLevel, RuntimeBlockReason, State, TaskType
from workflow.task_registration import (
    _generate_task_id,
    _validate_registration_readiness,
    register_task,
)
from workflow.task_registration_models import (
    RegisteredTask,
    TaskRegistrationInput,
    TaskRegistrationResult,
)

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _intake_input(
    company_id="company1",
    workspace_id="ws1",
    raw_request="fix pricing bug",
    actor_id="905348707240",
    channel="whatsapp",
    parent_task_id=None,
) -> IntakeInput:
    return IntakeInput(
        company_id=company_id,
        workspace_id=workspace_id,
        raw_request=raw_request,
        actor=ActorContext(actor_id=actor_id, user_role="developer"),
        channel=channel,
        parent_task_id=parent_task_id,
    )


def _intake_result(
    admission_status: AdmissionStatus = AdmissionStatus.ACCEPTED,
    project_id: str | None = "proj_api",
    confidence: float = 0.88,
    normalized: str = "fix the pricing bug in the API",
    task_type: TaskType = TaskType.BUG_FIX,
    risk_level: RiskLevel = RiskLevel.MEDIUM,
    risk_score: int = 4,
) -> IntakeResult:
    return IntakeResult(
        admission_status=admission_status,
        normalized_request=normalized,
        task_type_candidate=task_type,
        task_type_confidence=0.9,
        risk_candidate=risk_level,
        risk_score=risk_score,
        risk_reasons=("payment-related",),
        sensitive_areas=(),
        scope=build_scope_resolution(
            project_id=project_id,
            confidence=confidence,
            reason="confirmed",
        ),
        needs_clarification=False,
        block_reason=None,
        workspace_candidates=(WorkspaceCandidate(workspace_id="ws1", name="WS One", is_active=True),),
        project_candidates=(ProjectCandidate(
            project_id="proj_api", workspace_id="ws1", name="API Project",
            repo_candidates=("acme-org/api",),
        ),),
    )


def _sc_confirmed(
    workspace_id="ws1",
    project_id="proj_api",
    repos=("acme-org/api",),
    confidence=0.92,
) -> object:
    ir = _intake_result()
    return build_scope_confirmation_confirmed(
        workspace_id=workspace_id,
        project_id=project_id,
        repo_candidates=repos,
        confidence=confidence,
        reason="picker_confirmed",
        intake_result=ir,
    )


def _make_input(
    intake_input=None,
    intake_result=None,
    scope_result=None,
) -> TaskRegistrationInput:
    return TaskRegistrationInput(
        intake_input=intake_input or _intake_input(),
        intake_result=intake_result or _intake_result(),
        scope_confirmation_result=scope_result or _sc_confirmed(),
    )


# ─────────────────────────────────────────────
# 1. TaskRegistrationResult properties
# ─────────────────────────────────────────────

class TestTaskRegistrationResultProperties:
    def _registered(self) -> RegisteredTask:
        return RegisteredTask(
            task_id="tsk_abc123",
            company_id="c1",
            workspace_id="ws1",
            project_id="proj_api",
            created_by="905348707240",
            current_state=State.TASK_REGISTERED,
            status="active",
            raw_request="fix bug",
            normalized_request="fix the bug",
            task_type=TaskType.BUG_FIX,
            task_type_confidence=0.9,
            sensitive_areas=(),
            risk_level=RiskLevel.MEDIUM,
            risk_score=4,
            risk_reasons=(),
            scope_confidence=0.9,
            repo_candidates=("acme-org/api",),
            channel="whatsapp",
        )

    def test_is_registered_true(self):
        r = TaskRegistrationResult(
            registered_task=self._registered(),
            next_state=State.TASK_REGISTERED,
            success=True,
        )
        assert r.is_registered is True
        assert r.task_id == "tsk_abc123"

    def test_is_registered_false_when_none(self):
        r = TaskRegistrationResult(
            registered_task=None,
            next_state=State.BLOCKED,
            success=False,
            error="scope_not_confirmed",
        )
        assert r.is_registered is False
        assert r.task_id is None

    def test_is_registered_false_when_success_false(self):
        r = TaskRegistrationResult(
            registered_task=self._registered(),
            next_state=State.BLOCKED,
            success=False,
        )
        assert r.is_registered is False


# ─────────────────────────────────────────────
# 2. _generate_task_id
# ─────────────────────────────────────────────

class TestGenerateTaskId:
    def test_starts_with_tsk(self):
        tid = _generate_task_id()
        assert tid.startswith("tsk_")

    def test_hex_suffix(self):
        tid = _generate_task_id()
        suffix = tid[4:]
        assert len(suffix) == 32
        assert all(c in "0123456789abcdef" for c in suffix)

    def test_uniqueness(self):
        ids = {_generate_task_id() for _ in range(100)}
        assert len(ids) == 100


# ─────────────────────────────────────────────
# 3. _validate_registration_readiness
# ─────────────────────────────────────────────

class TestValidateRegistrationReadiness:
    def test_valid_input_returns_none(self):
        data = _make_input()
        assert _validate_registration_readiness(data) is None

    def test_scope_not_confirmed_rejected(self):
        ir = _intake_result()
        waiting = build_scope_confirmation_waiting(intake_result=ir, reason="test")
        data = _make_input(scope_result=waiting)
        err = _validate_registration_readiness(data)
        assert err == "scope_not_confirmed_for_registration"

    def test_scope_blocked_rejected(self):
        ir = _intake_result()
        blocked = build_scope_confirmation_blocked(
            intake_result=ir, reason=RuntimeBlockReason.UNKNOWN_ERROR
        )
        data = _make_input(scope_result=blocked)
        err = _validate_registration_readiness(data)
        assert err == "scope_not_confirmed_for_registration"

    def test_missing_project_id_rejected(self):
        ir = _intake_result()
        sc = build_scope_confirmation_confirmed(
            workspace_id="ws1", project_id=None,  # ← None
            repo_candidates=(), confidence=0.9, reason="test", intake_result=ir,
        )
        data = _make_input(scope_result=sc)
        err = _validate_registration_readiness(data)
        assert err == "missing_confirmed_project_id"

    def test_missing_workspace_id_rejected(self):
        ir = _intake_result()
        sc = build_scope_confirmation_confirmed(
            workspace_id=None, project_id="proj_api",  # ← None
            repo_candidates=(), confidence=0.9, reason="test", intake_result=ir,
        )
        data = _make_input(scope_result=sc)
        err = _validate_registration_readiness(data)
        assert err == "missing_confirmed_workspace_id"

    def test_empty_normalized_request_rejected(self):
        ir = _intake_result(normalized="   ")  # whitespace only
        data = _make_input(intake_result=ir)
        err = _validate_registration_readiness(data)
        assert err == "missing_normalized_request"

    def test_empty_actor_id_rejected(self):
        ii = _intake_input(actor_id="")
        data = _make_input(intake_input=ii)
        err = _validate_registration_readiness(data)
        assert err == "missing_actor_id"


# ─────────────────────────────────────────────
# 4. register_task() — success path
# ─────────────────────────────────────────────

class TestRegisterTaskSuccess:
    def setup_method(self):
        self.data = _make_input()
        self.result = register_task(self.data)

    def test_returns_success(self):
        assert self.result.success is True
        assert self.result.is_registered is True
        assert self.result.error is None

    def test_next_state_is_task_registered(self):
        assert self.result.next_state == State.TASK_REGISTERED

    def test_registered_task_fields(self):
        t = self.result.registered_task
        assert t.task_id.startswith("tsk_")
        assert t.company_id == "company1"
        assert t.workspace_id == "ws1"
        assert t.project_id == "proj_api"
        assert t.created_by == "905348707240"
        assert t.current_state == State.TASK_REGISTERED
        assert t.status == "active"
        assert t.raw_request == "fix pricing bug"
        assert t.normalized_request == "fix the pricing bug in the API"
        assert t.channel == "whatsapp"

    def test_task_type_and_risk_copied(self):
        t = self.result.registered_task
        assert t.task_type == TaskType.BUG_FIX
        assert t.risk_level == RiskLevel.MEDIUM
        assert t.risk_score == 4
        assert t.risk_reasons == ("payment-related",)

    def test_scope_confidence_and_repos(self):
        t = self.result.registered_task
        assert t.scope_confidence == 0.92
        assert t.repo_candidates == ("acme-org/api",)

    def test_metadata_contains_ready_for_next_state(self):
        assert self.result.metadata.get("ready_for_next_state") == State.EVIDENCE_COLLECTION.value

    def test_task_metadata_contains_intake_status(self):
        t = self.result.registered_task
        assert "intake_admission_status" in t.metadata
        assert t.metadata["intake_admission_status"] == AdmissionStatus.ACCEPTED.value

    def test_task_metadata_contains_scope_reason(self):
        t = self.result.registered_task
        assert t.metadata.get("scope_reason") == "picker_confirmed"


# ─────────────────────────────────────────────
# 5. register_task() — failure paths
# ─────────────────────────────────────────────

class TestRegisterTaskFailures:
    def test_returns_blocked_when_scope_not_confirmed(self):
        ir = _intake_result()
        waiting = build_scope_confirmation_waiting(intake_result=ir, reason="test")
        data = _make_input(scope_result=waiting)
        result = register_task(data)
        assert result.success is False
        assert result.next_state == State.BLOCKED
        assert result.registered_task is None
        assert result.error == "scope_not_confirmed_for_registration"

    def test_returns_blocked_when_empty_normalized(self):
        ir = _intake_result(normalized="  ")
        data = _make_input(intake_result=ir)
        result = register_task(data)
        assert result.success is False
        assert result.next_state == State.BLOCKED
        assert result.error == "missing_normalized_request"

    def test_returns_blocked_when_no_actor_id(self):
        ii = _intake_input(actor_id="")
        data = _make_input(intake_input=ii)
        result = register_task(data)
        assert result.success is False
        assert result.next_state == State.BLOCKED

    def test_error_propagates_to_metadata(self):
        ir = _intake_result(normalized="")
        data = _make_input(intake_result=ir)
        result = register_task(data)
        assert result.metadata.get("reason") == result.error


# ─────────────────────────────────────────────
# 6. Integration: parent_task_id and channel
# ─────────────────────────────────────────────

class TestRegisterTaskEdgeCases:
    def test_parent_task_id_propagated(self):
        ii = _intake_input(parent_task_id="tsk_parent123")
        data = _make_input(intake_input=ii)
        result = register_task(data)
        assert result.is_registered
        assert result.registered_task.parent_task_id == "tsk_parent123"

    def test_default_parent_task_id_is_none(self):
        data = _make_input()
        result = register_task(data)
        assert result.registered_task.parent_task_id is None

    def test_channel_propagated(self):
        ii = _intake_input(channel="telegram")
        data = _make_input(intake_input=ii)
        result = register_task(data)
        assert result.registered_task.channel == "telegram"

    def test_high_risk_task_registered_correctly(self):
        ir = _intake_result(risk_level=RiskLevel.HIGH, risk_score=8)
        data = _make_input(intake_result=ir)
        result = register_task(data)
        assert result.is_registered
        assert result.registered_task.risk_level == RiskLevel.HIGH
        assert result.registered_task.risk_score == 8

    def test_critical_risk_task_registered_correctly(self):
        ir = _intake_result(risk_level=RiskLevel.CRITICAL, risk_score=10)
        data = _make_input(intake_result=ir)
        result = register_task(data)
        assert result.is_registered
        assert result.registered_task.risk_level == RiskLevel.CRITICAL

    def test_multi_repo_candidates(self):
        ir = _intake_result()
        sc = build_scope_confirmation_confirmed(
            workspace_id="ws1",
            project_id="proj_api",
            repo_candidates=("acme-org/api", "acme-org/frontend"),
            confidence=0.88,
            reason="cross_project",
            intake_result=ir,
        )
        data = _make_input(scope_result=sc)
        result = register_task(data)
        assert result.is_registered
        assert len(result.registered_task.repo_candidates) == 2

    def test_task_id_is_unique_per_call(self):
        data = _make_input()
        ids = {register_task(data).task_id for _ in range(20)}
        assert len(ids) == 20


# ─────────────────────────────────────────────
# 7. Full flow: INTAKE → AWAITING_SCOPE → TASK_REGISTERED
# ─────────────────────────────────────────────

class TestFullRegistrationFlow:
    """End-to-end: simulate the full flow from intake through scope confirmation to registration"""

    def test_full_flow_with_user_picker_selection(self):
        from workflow.scope_confirmation import process_scope_confirmation
        from workflow.scope_confirmation_models import ScopeConfirmationInput

        # Step 1: intake with uncertainty
        ir = _intake_result(
            admission_status=AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
            project_id=None,
            confidence=0.6,
        )
        ii = _intake_input()

        # Step 2: scope confirmation (user picks a project)
        sc_input = ScopeConfirmationInput(
            intake_result=ir,
            selected_workspace_id="ws1",
            selected_project_id="proj_api",
            actor_id="905348707240",
        )
        sc_result = process_scope_confirmation(sc_input)
        assert sc_result.is_confirmed, "scope confirmation should succeed"
        assert sc_result.current_state == State.TASK_REGISTERED

        # Step 3: domain registration
        reg_data = TaskRegistrationInput(
            intake_input=ii,
            intake_result=ir,
            scope_confirmation_result=sc_result,
        )
        reg_result = register_task(reg_data)
        assert reg_result.is_registered, f"registration failed: {reg_result.error}"
        assert reg_result.registered_task.project_id == "proj_api"
        assert reg_result.registered_task.workspace_id == "ws1"
        assert reg_result.registered_task.task_id.startswith("tsk_")
        assert reg_result.next_state == State.TASK_REGISTERED

    def test_full_flow_direct_path(self):
        """High-confidence intake → direct scope confirmed → registered"""
        from workflow.scope_confirmation import process_scope_confirmation
        from workflow.scope_confirmation_models import ScopeConfirmationInput

        ir = _intake_result(
            admission_status=AdmissionStatus.ACCEPTED,
            project_id="proj_api",
            confidence=0.95,
        )
        ii = _intake_input()

        sc_input = ScopeConfirmationInput(
            intake_result=ir,
            selected_workspace_id=None,
            selected_project_id=None,
            actor_id="905348707240",
        )
        sc_result = process_scope_confirmation(sc_input)
        assert sc_result.is_confirmed

        reg_data = TaskRegistrationInput(
            intake_input=ii,
            intake_result=ir,
            scope_confirmation_result=sc_result,
        )
        reg_result = register_task(reg_data)
        assert reg_result.is_registered
        assert reg_result.registered_task.scope_confidence == 0.95
