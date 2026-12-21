"""
Tests for workflow/approval_routing.py — V2 roles

Coverage:
- is_technical_role / is_non_technical_role (new 5-role system)
- get_approval_target() — all cases:
    1. super_admin / senior_reviewer → self-approve (APPROVAL_ROLES)
    2. feature_enabler → approves own
    3. owner / tech_support (non-technical) → routed to approver
    4. no approver → fallback_phone
    5. unknown/empty role → treated as non-technical
- format_approval_msg_for_target()
"""
from __future__ import annotations

import pytest

from identity.permissions import NON_TECHNICAL_ROLES, TECHNICAL_ROLES
from workflow.approval_routing import (
    ApprovalTarget,
    format_approval_msg_for_target,
    get_approval_target,
    is_non_technical_role,
    is_technical_role,
)

REPORTER = "905348707240"
APPROVER1 = "971501234567"
APPROVER2 = "971507654321"


# ── Role classification ──────────────────────────────────────────────

class TestRoleClassification:
    @pytest.mark.parametrize("role", ["super_admin", "senior_reviewer", "feature_enabler"])
    def test_technical_roles(self, role):
        assert is_technical_role(role) is True
        assert is_non_technical_role(role) is False

    @pytest.mark.parametrize("role", ["tech_support"])
    def test_non_technical_roles(self, role):
        assert is_non_technical_role(role) is True
        assert is_technical_role(role) is False

    def test_empty_role_is_not_technical(self):
        assert is_technical_role("") is False
        assert is_non_technical_role("") is False

    def test_unknown_role_is_not_technical(self):
        assert is_technical_role("guest") is False

    def test_case_insensitive(self):
        assert is_technical_role("SUPER_ADMIN") is True
        assert is_non_technical_role("TECH_SUPPORT") is True

    def test_whitespace_stripped(self):
        assert is_technical_role("  super_admin  ") is True

    def test_technical_and_non_technical_are_disjoint(self):
        assert TECHNICAL_ROLES.isdisjoint(NON_TECHNICAL_ROLES)


# ── Approval target: technical reporters ─────────────────────────────

class TestApprovalTargetTechnicalReporter:
    @pytest.mark.parametrize("role", ["super_admin", "senior_reviewer"])
    def test_approver_self_approves(self, role):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role=role,
            admin_phones=[APPROVER1, APPROVER2],
        )
        assert target.phone == REPORTER
        assert target.is_reporter is True
        assert target.reason == "approver_self_approves"
        assert target.language == "technical"

    def test_feature_enabler_approves_own(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="feature_enabler",
            admin_phones=[APPROVER1],
        )
        assert target.phone == REPORTER
        assert target.is_reporter is True
        assert target.reason == "feature_enabler_approves_own"
        assert target.language == "technical"

    def test_technical_reporter_no_approvers_still_self(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="super_admin",
            admin_phones=[],
        )
        assert target.phone == REPORTER
        assert target.is_reporter is True


# ── Approval target: non-technical reporters ─────────────────────────

class TestApprovalTargetNonTechnicalReporter:
    @pytest.mark.parametrize("role", ["owner", "tech_support"])
    def test_non_technical_routed_to_approver(self, role):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role=role,
            admin_phones=[APPROVER1, APPROVER2],
        )
        assert target.phone == APPROVER1
        assert target.is_reporter is False
        assert "routed_to_approver" in target.reason

    def test_non_technical_metadata_has_reporter_info(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="tech_support",
            admin_phones=[APPROVER1],
        )
        assert target.metadata.get("reporter_phone") == REPORTER
        assert target.metadata.get("reporter_role") == "tech_support"

    def test_reporter_excluded_from_approver_list(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="tech_support",
            admin_phones=[REPORTER, APPROVER1],
        )
        assert target.phone == APPROVER1

    def test_no_approver_uses_fallback(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="tech_support",
            admin_phones=[], fallback_phone="971509999999",
        )
        assert target.phone == "971509999999"
        assert target.reason == "no_approver_available_fallback"

    def test_no_approver_no_fallback_uses_reporter(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="tech_support",
            admin_phones=[], fallback_phone=None,
        )
        assert target.phone == REPORTER
        assert target.reason == "no_approver_available_fallback"


# ── Unknown/empty role ───────────────────────────────────────────────

class TestUnknownRole:
    def test_empty_role_routes_to_approver(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="",
            admin_phones=[APPROVER1],
        )
        assert target.phone == APPROVER1
        assert target.is_reporter is False

    def test_unknown_role_routes_to_approver(self):
        target = get_approval_target(
            reporter_phone=REPORTER, reporter_role="intern",
            admin_phones=[APPROVER1],
        )
        assert target.phone == APPROVER1
        assert target.is_reporter is False


# ── Format approval message ──────────────────────────────────────────

class TestFormatApprovalMsg:
    def _technical_target(self) -> ApprovalTarget:
        return ApprovalTarget(
            phone=REPORTER, role="feature_enabler",
            is_reporter=True, reason="feature_enabler_approves_own",
            language="technical",
        )

    def _approver_target(self) -> ApprovalTarget:
        return ApprovalTarget(
            phone=APPROVER1, role="super_admin",
            is_reporter=False, reason="non_technical_tech_support_routed_to_approver",
            language="technical",
            metadata={"reporter_phone": REPORTER, "reporter_role": "tech_support"},
        )

    def test_technical_msg_contains_task_id(self):
        msg = format_approval_msg_for_target(
            target=self._technical_target(), task_id="tsk_abc123",
            problem_summary="pricing bug", reporter_phone=REPORTER,
            reporter_role="feature_enabler",
        )
        assert "tsk_abc123" in msg

    def test_technical_msg_contains_summary(self):
        msg = format_approval_msg_for_target(
            target=self._technical_target(), task_id="tsk_abc123",
            problem_summary="pricing bug in checkout", reporter_phone=REPORTER,
            reporter_role="feature_enabler",
        )
        assert "pricing bug in checkout" in msg

    def test_technical_msg_has_approve_reject(self):
        msg = format_approval_msg_for_target(
            target=self._technical_target(), task_id="tsk_abc123",
            problem_summary="x", reporter_phone=REPORTER,
            reporter_role="feature_enabler",
        )
        assert "✅" in msg
        assert "❌" in msg

    def test_approver_msg_contains_reporter_info(self):
        msg = format_approval_msg_for_target(
            target=self._approver_target(), task_id="tsk_abc123",
            problem_summary="login bug", reporter_phone=REPORTER,
            reporter_role="tech_support",
        )
        assert REPORTER in msg
        assert "tech_support" in msg

    def test_plan_summary_included(self):
        msg = format_approval_msg_for_target(
            target=self._technical_target(), task_id="tsk_abc123",
            problem_summary="x", reporter_phone=REPORTER,
            reporter_role="feature_enabler",
            plan_summary="Fix pricing.py line 42",
        )
        assert "pricing.py" in msg

    def test_plan_summary_optional(self):
        msg = format_approval_msg_for_target(
            target=self._technical_target(), task_id="tsk_abc123",
            problem_summary="x", reporter_phone=REPORTER,
            reporter_role="feature_enabler", plan_summary=None,
        )
        assert isinstance(msg, str)
        assert len(msg) > 0
