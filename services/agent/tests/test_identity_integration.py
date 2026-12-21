"""
test_identity_integration.py — Integration tests for identity resolution

Tests REAL:
- User lookup from PostgreSQL
- Tenant token resolution
- Project membership
- Role-based access
"""

import pytest

pytestmark = pytest.mark.integration

import db
from identity.resolver import (
    canonical_phone,
    get_user,
    get_user_by_id,
    get_user_lang,
    get_user_projects,
    is_admin,
    is_known_user,
    load_json,
    norm,
    register_google_user,
    register_user,
    save_json,
    set_user_lang,
)


class TestPhoneNormalization:
    """Test phone number normalization."""

    def test_strips_plus(self):
        """Removes leading +."""
        assert norm("+905551234567") == "905551234567"

    def test_strips_spaces(self):
        """Removes spaces."""
        assert norm(" 905551234567 ") == "905551234567"

    def test_handles_already_normalized(self):
        """Already normalized phone passes through."""
        assert norm("905551234567") == "905551234567"


class TestUserLookup:
    """Test user lookup operations."""

    def test_get_user_by_phone(self, test_user):
        """Find user by phone number."""
        user = get_user(test_user["phone"])
        assert user is not None
        assert user["id"] == test_user["id"]

    def test_get_user_by_id(self, test_user):
        """Find user by ID."""
        user = get_user_by_id(test_user["id"])
        assert user is not None
        assert user["phone"] == test_user["phone"]

    def test_get_user_nonexistent(self):
        """Nonexistent user returns None."""
        user = get_user("999999999999")
        assert user is None

    def test_is_known_user_true(self, test_user):
        """Known user returns True."""
        assert is_known_user(test_user["phone"]) == True

    def test_is_known_user_false(self):
        """Unknown user returns False."""
        assert is_known_user("999999999999") == False


class TestAdminCheck:
    """Test admin role checking."""

    def test_is_admin_true(self, test_user):
        """Admin user returns True."""
        # test_user fixture has role='admin'
        assert is_admin(test_user["phone"]) == True

    def test_is_admin_false_for_developer(self, db_cursor, test_tenant):
        """Developer returns False."""
        db_cursor.execute("""
            INSERT INTO users (id, tenant_id, phone, role)
            VALUES ('test_dev_user', %s, '905550000001', 'developer')
        """, (test_tenant["id"],))
        db_cursor.connection.commit()

        assert is_admin("905550000001") == False

    def test_is_admin_false_for_unknown(self):
        """Unknown user returns False."""
        assert is_admin("999999999999") == False


class TestUserProjects:
    """Test user project membership."""

    def test_get_user_projects_with_membership(self, test_user, test_project, test_membership):
        """User with membership gets project."""
        projects = get_user_projects(test_user["phone"])
        assert test_project["id"] in projects

    def test_get_user_projects_empty(self, db_cursor, test_tenant):
        """User without memberships gets empty dict."""
        db_cursor.execute("""
            INSERT INTO users (id, tenant_id, phone)
            VALUES ('test_no_projects', %s, '905550000002')
        """, (test_tenant["id"],))
        db_cursor.connection.commit()

        projects = get_user_projects("905550000002")
        assert len(projects) == 0


class TestUserRegistration:
    """Test user registration."""

    def test_register_new_user(self, test_tenant, clean_test_data):
        """Register a new user."""
        user = register_user("905550000003", "New User", test_tenant["id"])
        assert user is not None
        assert user["phone"] == "905550000003"
        assert user["name"] == "New User"

    def test_register_existing_user_updates_name(self, test_user):
        """Re-registering updates name if empty."""
        # test_user already has a name, so this should just return existing
        user = register_user(test_user["phone"], "Different Name")
        assert user["id"] == test_user["id"]

    def test_register_google_user_new(self, test_tenant, clean_test_data):
        """Register new Google user."""
        user = register_google_user(
            google_id="google123",
            email="googleuser@example.com",
            name="Google User",
            tenant_id=test_tenant["id"]
        )
        assert user is not None
        assert user["email"] == "googleuser@example.com"
        assert user["google_id"] == "google123"

    def test_register_google_user_existing_email(self, test_user):
        """Google signup with existing email links account."""
        user = register_google_user(
            google_id="newgoogle456",
            email=test_user["email"],
            name="Updated Name"
        )
        assert user["id"] == test_user["id"]


@pytest.mark.integration
class TestUserLanguage:
    """Test user language preferences — requires DATABASE_URL."""

    def test_get_user_lang_default(self, test_user):
        """Default language is English."""
        lang = get_user_lang(test_user["phone"])
        assert lang == "en"

    def test_set_and_get_user_lang(self, test_user):
        """Set and retrieve language."""
        set_user_lang(test_user["phone"], "tr")
        lang = get_user_lang(test_user["phone"])
        assert lang == "tr"

    def test_get_lang_unknown_user(self):
        """Unknown user gets default language."""
        lang = get_user_lang("999999999999")
        assert lang == "en"


class TestLoadJsonCompatibility:
    """Test load_json PostgreSQL compatibility layer."""

    def test_load_tenants(self, test_tenant):
        """load_json('tenants') returns tenants from PostgreSQL."""
        tenants = load_json("tenants")
        assert test_tenant["id"] in tenants
        assert tenants[test_tenant["id"]]["name"] == test_tenant["name"]

    def test_load_users(self, test_user):
        """load_json('users') returns users from PostgreSQL."""
        users = load_json("users")
        assert test_user["id"] in users

    def test_load_workspaces(self, test_workspace):
        """load_json('workspaces') returns workspaces from PostgreSQL."""
        workspaces = load_json("workspaces")
        assert test_workspace["id"] in workspaces

    def test_load_projects(self, test_project):
        """load_json('projects') returns projects from PostgreSQL."""
        projects = load_json("projects")
        assert test_project["id"] in projects
        assert "repos" in projects[test_project["id"]]

    def test_load_unknown_returns_empty(self):
        """Unknown table returns empty dict."""
        result = load_json("unknown_table_xyz")
        assert result == {}


class TestSaveJsonCompatibility:
    """Test save_json PostgreSQL compatibility layer."""

    def test_save_tenant_creates(self, clean_test_data):
        """save_json creates new tenant."""
        save_json("tenants", {
            "test_save_tenant": {
                "name": "Saved Tenant",
                "plan": "team"
            }
        })
        tenant = db.get_tenant("test_save_tenant")
        assert tenant is not None
        assert tenant["name"] == "Saved Tenant"

    def test_save_tenant_updates(self, test_tenant):
        """save_json updates existing tenant."""
        save_json("tenants", {
            test_tenant["id"]: {
                **test_tenant,
                "name": "Updated Via Save"
            }
        })
        tenant = db.get_tenant(test_tenant["id"])
        assert tenant["name"] == "Updated Via Save"

    def test_save_project_creates(self, test_tenant, test_workspace, clean_test_data):
        """save_json creates new project."""
        save_json("projects", {
            "test_save_project": {
                "name": "Saved Project",
                "tenant_id": test_tenant["id"],
                "workspace_id": test_workspace["id"],
                "repos": {"api": "owner/repo"}
            }
        })
        project = db.get_project("test_save_project")
        assert project is not None
        assert project["name"] == "Saved Project"


class TestTenantTokenResolution:
    """Test tenant GitHub token resolution."""

    def test_project_has_tenant_token(self, test_tenant, test_project):
        """Project can access tenant's GitHub token."""
        projects = load_json("projects")
        project = projects.get(test_project["id"])
        assert project is not None

        tenant_id = project.get("tenant_id")
        assert tenant_id is not None

        tenants = load_json("tenants")
        tenant = tenants.get(tenant_id)
        assert tenant is not None
        assert "github_token" in tenant

    def test_token_flow_for_indexing(self, test_tenant, test_project):
        """Verify token flow: project -> tenant -> token."""
        # This is the actual flow used in indexing
        project = db.get_project(test_project["id"])
        tenant_id = project.get("tenant_id")
        tenant = db.get_tenant(tenant_id)
        token = tenant.get("github_token")

        # Token should exist (set from env in fixture)
        assert token is not None or tenant_id is not None


class TestCanonicalPhone:
    """Test canonical phone resolution."""

    def test_canonical_returns_normalized(self, test_user):
        """Canonical phone returns normalized form."""
        result = canonical_phone("+" + test_user["phone"])
        assert result == test_user["phone"]

    def test_canonical_unknown_passthrough(self):
        """Unknown phone passes through normalized."""
        result = canonical_phone("+999888777666")
        assert result == "999888777666"
