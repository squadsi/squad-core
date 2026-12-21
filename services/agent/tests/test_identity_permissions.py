"""
Tests for identity/permissions.py — V2 roles

Tests the 5-role permission matrix without needing a database.
Mocks the resolver functions that hit PostgreSQL.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from identity.permissions import (
    APPROVAL_ROLES,
    ASSIGNABLE_ROLES,
    GLOBAL_ROLES,
    NON_TECHNICAL_ROLES,
    NOTIFICATION_MATRIX,
    ROLE_DESCRIPTIONS,
    ROLE_ICONS,
    ROLE_PERMISSIONS,
    TECHNICAL_ROLES,
    VALID_ROLES,
    WORKSPACE_ROLES,
    can,
    format_role_card,
    get_language,
    get_permissions,
    get_role,
    is_global_role,
    is_technical,
    migrate_role,
)

# ── Constants ────────────────────────────────────────────────────────

class TestConstants:
    def test_six_roles_defined(self):
        assert len(VALID_ROLES) == 6

    def test_role_names(self):
        assert set(VALID_ROLES) == {"owner", "super_admin", "senior_reviewer", "reviewer", "feature_enabler", "tech_support"}

    def test_all_roles_have_permissions(self):
        for role in VALID_ROLES:
            assert role in ROLE_PERMISSIONS
            assert isinstance(ROLE_PERMISSIONS[role], list)

    def test_all_roles_have_descriptions(self):
        for role in VALID_ROLES:
            assert role in ROLE_DESCRIPTIONS
            assert isinstance(ROLE_DESCRIPTIONS[role], str)
            assert len(ROLE_DESCRIPTIONS[role]) > 10

    def test_all_roles_have_icons(self):
        for role in VALID_ROLES:
            assert role in ROLE_ICONS

    def test_all_roles_have_notifications(self):
        for role in VALID_ROLES:
            assert role in NOTIFICATION_MATRIX

    def test_assignable_roles_subset(self):
        for r in ASSIGNABLE_ROLES:
            assert r in VALID_ROLES

    def test_approval_roles_are_valid(self):
        for r in APPROVAL_ROLES:
            assert r in VALID_ROLES

    def test_technical_non_technical_disjoint(self):
        assert TECHNICAL_ROLES.isdisjoint(NON_TECHNICAL_ROLES)

    def test_technical_plus_non_technical_equals_all(self):
        # owner: technical-language reader, but not a technical approver role
        assert TECHNICAL_ROLES | NON_TECHNICAL_ROLES | {"owner"} == set(VALID_ROLES)

    def test_global_plus_workspace_plus_project_equals_all(self):
        from identity.permissions import PROJECT_ROLES
        assert GLOBAL_ROLES | WORKSPACE_ROLES | PROJECT_ROLES == set(VALID_ROLES)

    def test_global_workspace_disjoint(self):
        assert GLOBAL_ROLES.isdisjoint(WORKSPACE_ROLES)


# ── Permission matrix ────────────────────────────────────────────────

class TestPermissionMatrix:
    def test_all_roles_can_request_task(self):
        for role in VALID_ROLES:
            assert "request_task" in ROLE_PERMISSIONS[role]

    def test_owner_has_manage_billing(self):
        assert "manage_billing" in ROLE_PERMISSIONS["owner"]

    def test_owner_no_approve(self):
        assert "approve_final" not in ROLE_PERMISSIONS["owner"]

    def test_super_admin_has_approve_final(self):
        assert "approve_final" in ROLE_PERMISSIONS["super_admin"]

    def test_super_admin_has_manage_system(self):
        assert "manage_system" in ROLE_PERMISSIONS["super_admin"]

    def test_super_admin_no_billing(self):
        assert "manage_billing" not in ROLE_PERMISSIONS["super_admin"]

    def test_senior_reviewer_approve_final(self):
        assert "approve_final" in ROLE_PERMISSIONS["senior_reviewer"]

    def test_senior_reviewer_no_push(self):
        assert "push_code" not in ROLE_PERMISSIONS["senior_reviewer"]

    def test_feature_enabler_approve_own(self):
        assert "approve_own" in ROLE_PERMISSIONS["feature_enabler"]

    def test_feature_enabler_push_code(self):
        assert "push_code" in ROLE_PERMISSIONS["feature_enabler"]

    def test_feature_enabler_no_approve_final(self):
        assert "approve_final" not in ROLE_PERMISSIONS["feature_enabler"]

    def test_tech_support_only_request(self):
        assert ROLE_PERMISSIONS["tech_support"] == ["request_task"]

    def test_tech_support_no_view_code(self):
        assert "view_code" not in ROLE_PERMISSIONS["tech_support"]


# ── get_permissions / can / get_role (mocked) ────────────────────────

class TestPermissionFunctions:
    @patch("identity.permissions.get_user_projects")
    def test_get_permissions_known_role(self, mock_gup):
        mock_gup.return_value = {"proj1": "super_admin"}
        perms = get_permissions("123", "proj1")
        assert "approve_final" in perms
        assert "manage_system" in perms

    @patch("identity.permissions.get_user_projects")
    def test_get_permissions_unknown_user(self, mock_gup):
        mock_gup.return_value = {}
        perms = get_permissions("unknown", "proj1")
        assert perms == []

    @patch("identity.permissions.get_user_projects")
    def test_can_true(self, mock_gup):
        mock_gup.return_value = {"proj1": "feature_enabler"}
        assert can("123", "proj1", "push_code") is True

    @patch("identity.permissions.get_user_projects")
    def test_can_false(self, mock_gup):
        mock_gup.return_value = {"proj1": "tech_support"}
        assert can("123", "proj1", "push_code") is False

    @patch("identity.resolver.get_user")
    def test_get_role(self, mock_gu):
        mock_gu.return_value = {"role": "senior_reviewer"}
        assert get_role("123", "proj1") == "senior_reviewer"

    @patch("identity.resolver.get_user")
    def test_get_role_wildcard(self, mock_gu):
        mock_gu.return_value = {"role": "owner"}
        assert get_role("123", "any_project") == "owner"

    @patch("identity.resolver.get_user")
    def test_is_technical(self, mock_gu):
        mock_gu.return_value = {"role": "super_admin"}
        assert is_technical("123", "proj1") is True

    @patch("identity.resolver.get_user")
    def test_is_not_technical(self, mock_gu):
        mock_gu.return_value = {"role": "owner"}
        assert is_technical("123", "proj1") is False

    @patch("identity.resolver.get_user")
    def test_get_language_technical(self, mock_gu):
        mock_gu.return_value = {"role": "feature_enabler"}
        assert get_language("123", "proj1") == "technical"

    @patch("identity.resolver.get_user")
    def test_get_language_business(self, mock_gu):
        mock_gu.return_value = {"role": "tech_support"}
        assert get_language("123", "proj1") == "business"


# ── Scope helpers ────────────────────────────────────────────────────

class TestScopeHelpers:
    def test_owner_is_global(self):
        assert is_global_role("owner") is True

    def test_super_admin_is_global(self):
        assert is_global_role("super_admin") is True

    def test_feature_enabler_not_global(self):
        assert is_global_role("feature_enabler") is False

    def test_tech_support_not_global(self):
        assert is_global_role("tech_support") is False


# ── Migration helper ─────────────────────────────────────────────────

class TestMigration:
    def test_admin_to_super_admin(self):
        assert migrate_role("admin") == "super_admin"

    def test_developer_to_feature_enabler(self):
        assert migrate_role("developer") == "feature_enabler"

    def test_reviewer_is_real_role(self):
        # "reviewer" is now a real role, not migrated to senior_reviewer
        assert migrate_role("reviewer") == "reviewer"

    def test_support_to_tech_support(self):
        assert migrate_role("support") == "tech_support"

    def test_viewer_to_tech_support(self):
        assert migrate_role("viewer") == "tech_support"

    def test_new_roles_unchanged(self):
        for role in VALID_ROLES:
            assert migrate_role(role) == role


# ── Format role card ─────────────────────────────────────────────────

class TestFormatRoleCard:
    @patch("identity.permissions.get_user_projects")
    @patch("identity.resolver.get_user")
    def test_card_contains_role(self, mock_gu, mock_gup):
        mock_gu.return_value = {"role": "super_admin"}
        mock_gup.return_value = {"proj1": "super_admin"}
        card = format_role_card("123", "proj1")
        assert "super_admin" in card
        assert "Global" in card
        assert "Technical" in card

    @patch("identity.permissions.get_user_projects")
    @patch("identity.resolver.get_user")
    def test_card_tech_support(self, mock_gu, mock_gup):
        mock_gu.return_value = {"role": "tech_support"}
        mock_gup.return_value = {"proj1": "tech_support"}
        card = format_role_card("123", "proj1")
        assert "tech_support" in card
        assert "Workspace" in card
        assert "Business" in card
