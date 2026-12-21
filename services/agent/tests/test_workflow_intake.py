"""Tests for workflow/intake_processor.py — process_intake() end-to-end."""

import pytest

from workflow.intake_models import (
    ActorContext,
    IntakeInput,
    ProjectCandidate,
    WorkspaceCandidate,
)
from workflow.intake_processor import process_intake
from workflow.states import AdmissionStatus, IntakeBlockReason, RiskLevel, SensitiveArea, TaskType

# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def actor():
    return ActorContext(actor_id="905348707240", user_role="admin")


@pytest.fixture
def workspace():
    return WorkspaceCandidate(workspace_id="acme_media", name="Acme Media", is_active=True)


@pytest.fixture
def projects():
    return (
        ProjectCandidate(
            project_id="backend",
            workspace_id="acme_media",
            name="Backend API",
            repo_candidates=("acme-org/api",),
            keywords=("api", "backend", "server", "database"),
        ),
        ProjectCandidate(
            project_id="frontend",
            workspace_id="acme_media",
            name="Frontend App",
            repo_candidates=("acme-org/acme-org",),
            keywords=("frontend", "ui", "react", "component"),
        ),
        ProjectCandidate(
            project_id="website",
            workspace_id="acme_media",
            name="Website",
            repo_candidates=("acme-org/website",),
            keywords=("website", "landing", "homepage", "pricing"),
        ),
    )


def make_input(raw_request, actor, workspace, projects, explicit_project_id=None, channel="whatsapp"):
    return IntakeInput(
        company_id="tp",
        workspace_id=workspace.workspace_id,
        raw_request=raw_request,
        actor=actor,
        user_project_ids=tuple(p.project_id for p in projects),
        all_projects=projects,
        all_workspaces=(workspace,),
        explicit_project_id=explicit_project_id,
        channel=channel,
    )


# ── Context validation ────────────────────────────────────────────────────────

class TestContextValidation:
    def test_unauthenticated_actor_is_blocked(self, workspace, projects):
        actor = ActorContext(actor_id="unknown", user_role="viewer", is_authenticated=False)
        data = make_input("fix the login bug", actor, workspace, projects)
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.ACTOR_NOT_AUTHORIZED

    def test_inactive_workspace_is_blocked(self, actor, projects):
        ws = WorkspaceCandidate(workspace_id="acme_media", name="Acme Media", is_active=False)
        data = make_input("fix the login bug", actor, ws, projects)
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.WORKSPACE_INACTIVE

    def test_no_projects_is_blocked(self, actor, workspace):
        data = IntakeInput(
            company_id="tp",
            workspace_id=workspace.workspace_id,
            raw_request="fix something",
            actor=actor,
            user_project_ids=(),
            all_projects=(),
            all_workspaces=(workspace,),
        )
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.PROJECT_NOT_FOUND

    def test_explicit_unknown_project_is_blocked(self, actor, workspace, projects):
        data = make_input("fix bug", actor, workspace, projects, explicit_project_id="nonexistent")
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.PROJECT_NOT_FOUND


# ── Request validation ────────────────────────────────────────────────────────

class TestRequestValidation:
    def test_empty_request_is_blocked(self, actor, workspace, projects):
        data = make_input("", actor, workspace, projects)
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.MISSING_REQUEST

    def test_noise_only_is_blocked(self, actor, workspace, projects):
        for noise in ["hi", "hello", "test", "!!!"]:
            data = make_input(noise, actor, workspace, projects)
            r = process_intake(data)
            assert r.admission_status == AdmissionStatus.BLOCKED, f"Expected blocked for: {noise!r}"
            assert r.block_reason == IntakeBlockReason.MISSING_REQUEST

    def test_very_short_request_is_blocked(self, actor, workspace, projects):
        data = make_input("go", actor, workspace, projects)
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED


# ── Normalization ─────────────────────────────────────────────────────────────

class TestNormalization:
    def test_strips_please_prefix(self, actor, workspace, projects):
        data = make_input("please fix the login bug in the backend", actor, workspace, projects)
        r = process_intake(data)
        assert r.normalized_request
        assert not r.normalized_request.lower().startswith("please")

    def test_arabic_filler_preserved(self, actor, workspace, projects):
        """Arabic fillers no longer stripped (EN-only normalization)."""
        data = make_input("ممكن تصلح مشكلة في الـ backend", actor, workspace, projects)
        r = process_intake(data)
        assert r.normalized_request
        assert "backend" in r.normalized_request.lower()

    def test_preserves_core_content(self, actor, workspace, projects):
        data = make_input("fix the pricing label on the website", actor, workspace, projects)
        r = process_intake(data)
        assert "pricing" in r.normalized_request.lower()
        assert "website" in r.normalized_request.lower()


# ── Task type detection ────────────────────────────────────────────────────────

class TestTaskTypeDetection:
    def test_ci_pattern_detected(self, actor, workspace, projects):
        data = make_input("update github actions workflow", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.CI_CHANGE

    def test_bug_fix_detected(self, actor, workspace, projects):
        data = make_input("fix the error in the backend API", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.BUG_FIX

    def test_feature_request_detected(self, actor, workspace, projects):
        data = make_input("add a new dashboard feature", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.FEATURE_REQUEST

    def test_style_change_detected(self, actor, workspace, projects):
        data = make_input("change the button color and font", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.STYLE_CHANGE

    def test_analysis_only_when_no_change_intent(self, actor, workspace, projects):
        data = make_input("explain why the API is slow", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.ANALYSIS_ONLY

    def test_unsupported_refund_request(self, actor, workspace, projects):
        data = make_input("refund me for last month", actor, workspace, projects)
        r = process_intake(data)
        assert r.task_type_candidate == TaskType.UNSUPPORTED


# ── Sensitive areas ───────────────────────────────────────────────────────────

class TestSensitiveAreas:
    def test_pricing_area_detected(self, actor, workspace, projects):
        data = make_input("change the subscription price", actor, workspace, projects)
        r = process_intake(data)
        assert SensitiveArea.PRICING in r.sensitive_areas

    def test_auth_area_detected(self, actor, workspace, projects):
        data = make_input("fix the JWT token bug", actor, workspace, projects)
        r = process_intake(data)
        assert SensitiveArea.AUTH in r.sensitive_areas

    def test_billing_area_detected(self, actor, workspace, projects):
        data = make_input("fix the payment invoice page", actor, workspace, projects)
        r = process_intake(data)
        assert SensitiveArea.BILLING in r.sensitive_areas

    def test_no_sensitive_area_for_simple_fix(self, actor, workspace, projects):
        data = make_input("fix the button label typo", actor, workspace, projects)
        r = process_intake(data)
        assert r.sensitive_areas == (SensitiveArea.NONE,)

    def test_multiple_areas_detected(self, actor, workspace, projects):
        data = make_input("fix the JWT auth and update billing payment", actor, workspace, projects)
        r = process_intake(data)
        assert SensitiveArea.AUTH in r.sensitive_areas
        assert SensitiveArea.BILLING in r.sensitive_areas


# ── Scope resolution ──────────────────────────────────────────────────────────

class TestScopeResolution:
    def test_explicit_project_wins(self, actor, workspace, projects):
        data = make_input("fix something", actor, workspace, projects, explicit_project_id="backend")
        r = process_intake(data)
        assert r.scope.project_id == "backend"
        assert r.scope.confidence >= 0.90

    def test_single_project_auto_selected(self, actor, workspace):
        single = (ProjectCandidate("backend", "acme_media", "Backend", repo_candidates=("acme-org/api",)),)
        data = IntakeInput(
            company_id="tp", workspace_id="acme_media",
            raw_request="fix the login error",
            actor=actor,
            user_project_ids=("backend",),
            all_projects=single, all_workspaces=(workspace,),
        )
        r = process_intake(data)
        assert r.scope.project_id == "backend"
        assert r.scope.confidence >= 0.85

    def test_website_keyword_resolves_to_website(self, actor, workspace, projects):
        data = make_input("fix the pricing label on the website homepage", actor, workspace, projects)
        r = process_intake(data)
        assert r.scope.project_id == "website"
        assert r.is_accepted

    def test_ambiguous_request_needs_clarification(self, actor, workspace, projects):
        data = make_input("fix the button color", actor, workspace, projects)
        r = process_intake(data)
        assert r.needs_clarification or r.admission_status == AdmissionStatus.NEEDS_CLARIFICATION

    def test_backend_keyword_resolves_to_backend(self, actor, workspace, projects):
        data = make_input("fix the database query bug in the API backend", actor, workspace, projects)
        r = process_intake(data)
        assert r.scope.project_id == "backend"


# ── Admission outcomes ────────────────────────────────────────────────────────

class TestAdmissionOutcomes:
    def test_accepted_is_accepted(self, actor, workspace, projects):
        data = make_input("fix the login bug in the backend", actor, workspace, projects, explicit_project_id="backend")
        r = process_intake(data)
        assert r.is_accepted

    def test_needs_clarification_not_accepted(self, actor, workspace, projects):
        data = make_input("fix the button color", actor, workspace, projects)
        r = process_intake(data)
        if r.admission_status == AdmissionStatus.NEEDS_CLARIFICATION:
            assert not r.is_accepted or r.admission_status == AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY

    def test_blocked_not_accepted(self, actor, workspace, projects):
        data = make_input("hi", actor, workspace, projects)
        r = process_intake(data)
        assert not r.is_accepted

    def test_risk_candidate_is_set(self, actor, workspace, projects):
        data = make_input("fix the backend API error", actor, workspace, projects, explicit_project_id="backend")
        r = process_intake(data)
        assert r.risk_candidate is not None
        assert isinstance(r.risk_candidate, RiskLevel)

    def test_pricing_task_has_high_risk(self, actor, workspace, projects):
        data = make_input("change the subscription plan price to 25$", actor, workspace, projects)
        r = process_intake(data)
        assert r.risk_candidate in (RiskLevel.HIGH, RiskLevel.CRITICAL)
