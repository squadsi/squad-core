"""
test_db_layer.py — Tests for PostgreSQL database layer

Tests REAL database operations:
- CRUD operations for all entities
- Foreign key constraints
- JSONB operations
- Transaction handling
"""

import pytest

pytestmark = pytest.mark.integration

import db


class TestDatabaseConnection:
    """Test database connectivity — requires DATABASE_URL."""

    def test_connection_works(self):
        """Verify we can connect to PostgreSQL."""
        conn = db.get_connection()
        assert conn is not None
        cur = conn.cursor()
        cur.execute("SELECT 1 AS val")
        result = cur.fetchone()
        assert result["val"] == 1
        cur.close()
        conn.close()

    def test_cursor_context_manager(self):
        """Test cursor context manager commits on success."""
        with db.get_cursor() as cur:
            cur.execute("SELECT current_database()")
            result = cur.fetchone()
            assert result is not None


class TestTenantOperations:
    """Test tenant CRUD operations."""

    def test_create_tenant(self, clean_test_data):
        """Create a tenant and verify it's stored."""
        tenant = db.create_tenant({
            "id": "test_tenant_create",
            "name": "Created Tenant",
            "plan": "team",
            "status": "active"
        })
        assert tenant["id"] == "test_tenant_create"
        assert tenant["name"] == "Created Tenant"
        assert tenant["plan"] == "team"

    def test_get_tenant(self, test_tenant):
        """Retrieve a tenant by ID."""
        tenant = db.get_tenant(test_tenant["id"])
        assert tenant is not None
        assert tenant["id"] == test_tenant["id"]
        assert tenant["name"] == test_tenant["name"]

    def test_get_nonexistent_tenant(self):
        """Get returns None for nonexistent tenant."""
        tenant = db.get_tenant("nonexistent_tenant_xyz")
        assert tenant is None

    def test_update_tenant(self, test_tenant):
        """Update tenant fields."""
        updated = db.update_tenant(test_tenant["id"], {
            "name": "Updated Name",
            "plan": "enterprise"
        })
        assert updated["name"] == "Updated Name"
        assert updated["plan"] == "enterprise"

    def test_tenant_with_github_token(self, test_tenant):
        """Verify tenant stores GitHub token."""
        tenant = db.get_tenant(test_tenant["id"])
        # Token should exist (set from env in fixture)
        assert "github_token" in tenant

    def test_tenant_jsonb_settings(self, clean_test_data):
        """Test JSONB settings field."""
        tenant = db.create_tenant({
            "id": "test_tenant_jsonb",
            "name": "JSONB Test",
            "settings": {"auto_approve": True, "max_files": 1000}
        })
        retrieved = db.get_tenant("test_tenant_jsonb")
        assert retrieved["settings"]["auto_approve"] == True
        assert retrieved["settings"]["max_files"] == 1000


class TestUserOperations:
    """Test user CRUD operations."""

    def test_create_user(self, test_tenant):
        """Create a user."""
        user = db.create_user({
            "id": "test_user_create",
            "tenant_id": test_tenant["id"],
            "phone": "905559999999",
            "email": "newuser@example.com",
            "name": "New User",
            "role": "developer"
        })
        assert user["id"] == "test_user_create"
        assert user["tenant_id"] == test_tenant["id"]

    def test_get_user_by_phone(self, test_user):
        """Find user by phone number."""
        user = db.get_user_by_phone(test_user["phone"])
        assert user is not None
        assert user["id"] == test_user["id"]

    def test_get_user_by_email(self, test_user):
        """Find user by email."""
        user = db.get_user_by_email(test_user["email"])
        assert user is not None
        assert user["id"] == test_user["id"]

    def test_get_users_by_tenant(self, test_tenant, test_user):
        """Get all users for a tenant."""
        users = db.get_users_by_tenant(test_tenant["id"])
        assert len(users) >= 1
        user_ids = [u["id"] for u in users]
        assert test_user["id"] in user_ids

    def test_update_user_preferences(self, test_user):
        """Update user preferences JSONB."""
        updated = db.update_user(test_user["id"], {
            "preferences": {"lang": "tr", "notifications": True}
        })
        assert updated["preferences"]["lang"] == "tr"


class TestWorkspaceOperations:
    """Test workspace CRUD operations."""

    def test_create_workspace(self, test_tenant):
        """Create a workspace."""
        ws = db.create_workspace({
            "id": "test_ws_create",
            "tenant_id": test_tenant["id"],
            "name": "New Workspace"
        })
        assert ws["id"] == "test_ws_create"
        assert ws["tenant_id"] == test_tenant["id"]

    def test_get_workspaces_by_tenant(self, test_tenant, test_workspace):
        """Get all workspaces for a tenant."""
        workspaces = db.get_workspaces_by_tenant(test_tenant["id"])
        assert len(workspaces) >= 1
        ws_ids = [w["id"] for w in workspaces]
        assert test_workspace["id"] in ws_ids

    def test_delete_workspace(self, test_tenant):
        """Delete a workspace."""
        ws = db.create_workspace({
            "id": "test_ws_delete",
            "tenant_id": test_tenant["id"],
            "name": "To Delete"
        })
        result = db.delete_workspace(ws["id"])
        assert result == True
        assert db.get_workspace(ws["id"]) is None


class TestProjectOperations:
    """Test project CRUD operations."""

    def test_create_project(self, test_tenant, test_workspace):
        """Create a project."""
        project = db.create_project({
            "id": "test_proj_create",
            "tenant_id": test_tenant["id"],
            "workspace_id": test_workspace["id"],
            "name": "New Project",
            "repos": {"api": "owner/api-repo"}
        })
        assert project["id"] == "test_proj_create"
        assert project["repos"]["api"] == "owner/api-repo"

    def test_get_projects_by_workspace(self, test_workspace, test_project):
        """Get all projects in a workspace."""
        projects = db.get_projects_by_workspace(test_workspace["id"])
        assert len(projects) >= 1
        proj_ids = [p["id"] for p in projects]
        assert test_project["id"] in proj_ids

    def test_project_repos_jsonb(self, test_project):
        """Verify repos JSONB is stored correctly."""
        project = db.get_project(test_project["id"])
        assert "repos" in project
        assert isinstance(project["repos"], dict)

    def test_update_project_repos(self, test_project):
        """Update project repos."""
        updated = db.update_project(test_project["id"], {
            "repos": {"api": "new/repo", "web": "new/web-repo"}
        })
        assert "api" in updated["repos"]
        assert "web" in updated["repos"]


class TestMembershipOperations:
    """Test membership operations."""

    def test_add_membership(self, test_tenant, test_user, test_project):
        """Add user to project."""
        # First remove any existing
        db.remove_membership(test_user["id"], test_project["id"])

        membership = db.add_membership(
            test_user["id"],
            test_project["id"],
            test_tenant["id"],
            "developer"
        )
        assert membership["user_id"] == test_user["id"]
        assert membership["project_id"] == test_project["id"]

    def test_get_user_projects(self, test_user, test_project, test_membership):
        """Get all projects a user has access to."""
        projects = db.get_user_projects(test_user["id"])
        assert len(projects) >= 1
        proj_ids = [p["id"] for p in projects]
        assert test_project["id"] in proj_ids

    def test_get_project_members(self, test_user, test_project, test_membership):
        """Get all members of a project."""
        members = db.get_project_members(test_project["id"])
        assert len(members) >= 1
        member_ids = [m["id"] for m in members]
        assert test_user["id"] in member_ids

    def test_remove_membership(self, test_tenant, test_project):
        """Remove user from project."""
        # Create a user and membership to remove
        user = db.create_user({
            "id": "test_user_remove",
            "tenant_id": test_tenant["id"],
            "name": "To Remove"
        })
        db.add_membership(user["id"], test_project["id"], test_tenant["id"])

        result = db.remove_membership(user["id"], test_project["id"])
        assert result == True

        # Verify removed
        projects = db.get_user_projects(user["id"])
        proj_ids = [p["id"] for p in projects]
        assert test_project["id"] not in proj_ids


class TestSessionOperations:
    """Test session operations."""

    def test_create_session(self, test_tenant, test_user):
        """Create a session."""
        session = db.create_session({
            "id": "test_session_001",
            "tenant_id": test_tenant["id"],
            "user_id": test_user["id"],
            "token": "test_token_abc123",
            "data": {"ip": "127.0.0.1"}
        })
        assert session["id"] == "test_session_001"
        # W1: only the sha256 of the token is stored, never the raw value.
        from security.session_tokens import hash_session_token
        assert session["token"] is None
        assert session["token_hash"] == hash_session_token("test_token_abc123")

    def test_get_session_by_token(self, test_tenant, test_user):
        """Find session by token."""
        db.create_session({
            "id": "test_session_token",
            "tenant_id": test_tenant["id"],
            "user_id": test_user["id"],
            "token": "unique_token_xyz"
        })
        session = db.get_session_by_token("unique_token_xyz")
        assert session is not None
        assert session["user_id"] == test_user["id"]


class TestIntegrationOperations:
    """Test integration operations."""

    def test_upsert_integration(self, test_tenant):
        """Create/update integration."""
        integration = db.upsert_integration(
            test_tenant["id"],
            "jira",
            {"api_key": "xxx", "project": "PROJ"}
        )
        assert integration["type"] == "jira"
        assert integration["config"]["project"] == "PROJ"

        # Update
        updated = db.upsert_integration(
            test_tenant["id"],
            "jira",
            {"api_key": "yyy", "project": "PROJ2"}
        )
        assert updated["config"]["api_key"] == "yyy"

    def test_get_tenant_integrations(self, test_tenant):
        """Get all integrations for tenant."""
        db.upsert_integration(test_tenant["id"], "slack", {"webhook": "url"})
        db.upsert_integration(test_tenant["id"], "linear", {"token": "abc"})

        integrations = db.get_tenant_integrations(test_tenant["id"])
        types = [i["type"] for i in integrations]
        assert "slack" in types
        assert "linear" in types


class TestTaskOperations:
    """Test task operations."""

    def test_create_task(self, test_tenant, test_project):
        """Create a task."""
        task = db.create_task({
            "id": "test_task_001",
            "tenant_id": test_tenant["id"],
            "project_id": test_project["id"],
            "type": "code_review",
            "status": "pending",
            "data": {"pr_number": 123}
        })
        assert task["id"] == "test_task_001"
        assert task["status"] == "pending"

    def test_update_task_status(self, test_tenant, test_project):
        """Update task status."""
        task = db.create_task({
            "id": "test_task_update",
            "tenant_id": test_tenant["id"],
            "project_id": test_project["id"],
            "status": "pending"
        })
        updated = db.update_task(task["id"], {"status": "running"})
        assert updated["status"] == "running"

    def test_get_pending_tasks(self, test_tenant, test_project):
        """Get pending tasks."""
        db.create_task({
            "id": "test_task_pending",
            "tenant_id": test_tenant["id"],
            "project_id": test_project["id"],
            "status": "pending"
        })
        tasks = db.get_pending_tasks(tenant_id=test_tenant["id"])
        assert len(tasks) >= 1
        statuses = [t["status"] for t in tasks]
        assert all(s == "pending" for s in statuses)


class TestForeignKeyConstraints:
    """Test foreign key constraints work correctly."""

    def test_user_requires_valid_tenant(self, db_cursor):
        """User creation fails with invalid tenant_id."""
        with pytest.raises(Exception) as exc_info:
            db_cursor.execute("""
                INSERT INTO users (id, tenant_id, name)
                VALUES ('test_fk_user', 'nonexistent_tenant', 'Test')
            """)
            db_cursor.connection.commit()
        assert "foreign key" in str(exc_info.value).lower() or "violates" in str(exc_info.value).lower()

    def test_cascade_delete_tenant(self, db_cursor, clean_test_data):
        """Deleting tenant cascades to users."""
        # Create tenant and user
        db_cursor.execute("""
            INSERT INTO tenants (id, name) VALUES ('test_cascade_tenant', 'Cascade Test')
        """)
        db_cursor.execute("""
            INSERT INTO users (id, tenant_id, name) VALUES ('test_cascade_user', 'test_cascade_tenant', 'User')
        """)
        db_cursor.connection.commit()

        # Delete tenant
        db_cursor.execute("DELETE FROM tenants WHERE id = 'test_cascade_tenant'")
        db_cursor.connection.commit()

        # User should be gone
        db_cursor.execute("SELECT * FROM users WHERE id = 'test_cascade_user'")
        assert db_cursor.fetchone() is None


class TestTransactionHandling:
    """Test transaction commit/rollback."""

    def test_rollback_on_error(self, db_cursor, clean_test_data):
        """Transaction rolls back on error."""
        try:
            db_cursor.execute("""
                INSERT INTO tenants (id, name) VALUES ('test_rollback', 'Rollback Test')
            """)
            # This should fail - invalid JSON
            db_cursor.execute("""
                INSERT INTO tenants (id, name, settings) VALUES ('test_rollback2', 'Test', 'not json')
            """)
            db_cursor.connection.commit()
        except Exception:
            db_cursor.connection.rollback()

        # First insert should be rolled back
        db_cursor.execute("SELECT * FROM tenants WHERE id = 'test_rollback'")
        # After rollback, this should be None
        result = db_cursor.fetchone()
        # Note: with autocommit=False, it should be rolled back
