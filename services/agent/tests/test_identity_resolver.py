"""
test_identity_resolver.py — Tests for identity/resolver.py

Coverage:
  1. norm() — phone normalization
  2. canonical_phone() — LID resolution
  3. get_user() — user lookup
  4. get_user_projects() — project membership
  5. is_admin() — admin check
  6. is_known_user() — user existence
  7. get_user_lang() / set_user_lang() — language preferences
  8. register_user() — user registration
  9. Edge cases
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ─────────────────────────────────────────────
# Test data
# ─────────────────────────────────────────────

USER_AHMED = {
    "id": "905348707240",
    "name": "Ahmed",
    "role": "admin",
    "lang": "en",
    "phone": "905348707240",
    "preferences": {},
}

USER_JOHN = {
    "id": "1234567890",
    "name": "John",
    "role": "developer",
    "lang": "es",
    "phone": "1234567890",
    "preferences": {},
}

USER_LID = {
    "id": "8392450031731",
    "name": "Linked Device",
    "role": "viewer",
    "phone": "905348707240",
}


# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def patch_db_and_clear_cache():
    """Patch the db module used by identity.resolver and clear cache between tests."""
    from identity import resolver
    resolver._cache.clear()
    with patch("identity.resolver.db") as mock_db:
        def _get_user_by_phone(phone, tenant_id=""):
            phone = phone.lstrip("+").strip()
            users = {"905348707240": USER_AHMED, "1234567890": USER_JOHN, "8392450031731": USER_LID}
            return dict(users[phone]) if phone in users else None

        def _get_user(uid):
            users = {"905348707240": USER_AHMED, "1234567890": USER_JOHN, "8392450031731": USER_LID}
            return dict(users[uid]) if uid in users else None

        def _lookup_identity(n):
            # LID 8392450031731 maps to phone 905348707240
            if n == "8392450031731":
                return "905348707240"
            return None

        def _get_user_projects(uid):
            projects_map = {
                "905348707240": [
                    {"id": "proj_api", "membership_role": "admin"},
                    {"id": "proj_web", "membership_role": "admin"},
                ],
                "1234567890": [
                    {"id": "proj_api", "membership_role": "developer"},
                    {"id": "proj_web", "membership_role": "reviewer"},
                ],
            }
            return projects_map.get(uid, [])

        mock_db.get_user_by_phone.side_effect = _get_user_by_phone
        mock_db.get_user.side_effect = _get_user
        mock_db.lookup_identity.side_effect = _lookup_identity
        mock_db.get_user_projects.side_effect = _get_user_projects
        mock_db.update_user = MagicMock()
        mock_db.create_user = MagicMock(side_effect=lambda data: data)
        mock_db.get_user_by_email = MagicMock(return_value=None)

        yield mock_db


# ─────────────────────────────────────────────
# 1. norm() — Phone Normalization
# ─────────────────────────────────────────────

class TestNorm:
    def test_strips_leading_plus(self):
        from identity.resolver import norm
        assert norm("+905348707240") == "905348707240"

    def test_strips_spaces(self):
        from identity.resolver import norm
        assert norm(" 905348707240 ") == "905348707240"

    def test_handles_no_prefix(self):
        from identity.resolver import norm
        assert norm("905348707240") == "905348707240"

    def test_strips_multiple_plus(self):
        from identity.resolver import norm
        assert norm("++905348707240") == "905348707240"

    def test_empty_string(self):
        from identity.resolver import norm
        assert norm("") == ""


# ─────────────────────────────────────────────
# 2. canonical_phone() — LID Resolution
# ─────────────────────────────────────────────

class TestCanonicalPhone:
    def test_returns_same_for_direct_user(self):
        from identity.resolver import canonical_phone
        assert canonical_phone("1234567890") == "1234567890"

    def test_resolves_linked_device(self):
        from identity.resolver import canonical_phone
        result = canonical_phone("8392450031731")
        assert result == "905348707240"

    def test_normalizes_input(self):
        from identity.resolver import canonical_phone
        result = canonical_phone("+1234567890")
        assert result == "1234567890"

    def test_unknown_user_returns_normalized(self):
        from identity.resolver import canonical_phone
        result = canonical_phone("+9999999999")
        assert result == "9999999999"


# ─────────────────────────────────────────────
# 3. get_user() — User Lookup
# ─────────────────────────────────────────────

class TestGetUser:
    def test_returns_user_dict(self):
        from identity.resolver import get_user
        user = get_user("905348707240")
        assert user is not None
        assert user["name"] == "Ahmed"
        assert user["role"] == "admin"

    def test_normalizes_phone(self):
        from identity.resolver import get_user
        user = get_user("+905348707240")
        assert user is not None
        assert user["name"] == "Ahmed"

    def test_unknown_user_returns_none(self):
        from identity.resolver import get_user
        user = get_user("9999999999")
        assert user is None

    def test_resolves_linked_device(self):
        from identity.resolver import get_user
        user = get_user("8392450031731")
        assert user is not None


# ─────────────────────────────────────────────
# 4. get_user_projects() — Project Membership
# ─────────────────────────────────────────────

class TestGetUserProjects:
    def test_returns_project_roles(self):
        from identity.resolver import get_user_projects
        projects = get_user_projects("1234567890")
        assert projects == {
            "proj_api": "developer",
            "proj_web": "reviewer"
        }

    def test_admin_gets_all_projects(self):
        from identity.resolver import get_user_projects
        projects = get_user_projects("905348707240")
        assert "proj_api" in projects
        assert "proj_web" in projects
        assert projects["proj_api"] == "admin"

    def test_unknown_user_returns_empty(self):
        from identity.resolver import get_user_projects
        projects = get_user_projects("9999999999")
        assert projects == {}

    def test_normalizes_phone(self):
        from identity.resolver import get_user_projects
        projects = get_user_projects("+1234567890")
        assert "proj_api" in projects


# ─────────────────────────────────────────────
# 5. is_admin() — Admin Check
# ─────────────────────────────────────────────

class TestIsAdmin:
    def test_admin_role_is_admin(self):
        from identity.resolver import is_admin
        assert is_admin("905348707240") is True

    def test_developer_is_not_admin(self):
        from identity.resolver import is_admin
        assert is_admin("1234567890") is False

    def test_unknown_user_is_not_admin(self):
        from identity.resolver import is_admin
        assert is_admin("9999999999") is False


# ─────────────────────────────────────────────
# 6. is_known_user() — User Existence
# ─────────────────────────────────────────────

class TestIsKnownUser:
    def test_known_user_returns_true(self):
        from identity.resolver import is_known_user
        assert is_known_user("905348707240") is True

    def test_unknown_user_returns_false(self):
        from identity.resolver import is_known_user
        assert is_known_user("9999999999") is False

    def test_normalizes_phone(self):
        from identity.resolver import is_known_user
        assert is_known_user("+905348707240") is True


# ─────────────────────────────────────────────
# 7. get_user_lang() / set_user_lang()
# ─────────────────────────────────────────────

class TestUserLanguage:
    def test_get_user_lang_returns_lang(self):
        from identity.resolver import get_user_lang
        assert get_user_lang("905348707240") == "en"
        assert get_user_lang("1234567890") == "es"

    def test_get_user_lang_defaults_to_en(self):
        from identity.resolver import get_user_lang
        assert get_user_lang("9999999999") == "en"

    def test_set_user_lang_calls_update(self, patch_db_and_clear_cache):
        from identity.resolver import set_user_lang
        set_user_lang("905348707240", "ar")
        patch_db_and_clear_cache.update_user.assert_called()
        call_args = patch_db_and_clear_cache.update_user.call_args
        assert call_args[0][0] == "905348707240"
        assert call_args[0][1]["preferences"]["lang"] == "ar"

    def test_set_user_lang_unknown_user_no_error(self):
        from identity.resolver import set_user_lang
        set_user_lang("9999999999", "fr")


# ─────────────────────────────────────────────
# 8. register_user()
# ─────────────────────────────────────────────

class TestRegisterUser:
    def test_returns_existing_user(self, patch_db_and_clear_cache):
        from identity.resolver import register_user
        result = register_user("905348707240", "Ahmed")
        assert result["name"] == "Ahmed"
        # Should not call create_user for existing user
        patch_db_and_clear_cache.create_user.assert_not_called()

    def test_creates_new_user(self, patch_db_and_clear_cache):
        from identity.resolver import register_user
        register_user("5555555555", "New User", tenant_id="t1")
        patch_db_and_clear_cache.create_user.assert_called_once()
        call_data = patch_db_and_clear_cache.create_user.call_args[0][0]
        assert call_data["phone"] == "5555555555"
        assert call_data["name"] == "New User"
        assert call_data["tenant_id"] == "t1"


# ─────────────────────────────────────────────
# 9. Edge Cases
# ─────────────────────────────────────────────

class TestEdgeCases:
    def test_empty_phone(self):
        from identity.resolver import get_user, is_known_user
        assert get_user("") is None
        assert is_known_user("") is False

    def test_phone_with_special_chars(self):
        from identity.resolver import norm
        assert norm("+1 (234) 567-8900") == "1 (234) 567-8900".lstrip("+").strip()

    def test_cache_invalidation(self):
        from identity.resolver import _cache, invalidate_cache
        _cache["user:123"] = ({"name": "test"}, 0)
        _cache["user:456"] = ({"name": "test2"}, 0)
        invalidate_cache("user:123")
        assert "user:123" not in _cache
        assert "user:456" in _cache

    def test_cache_clear_all(self):
        from identity.resolver import _cache, invalidate_cache
        _cache["a"] = (1, 0)
        _cache["b"] = (2, 0)
        invalidate_cache()
        assert len(_cache) == 0
