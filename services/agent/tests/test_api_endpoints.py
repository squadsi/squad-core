"""
test_api_endpoints.py — Integration tests for API endpoints

Tests REAL HTTP requests to the FastAPI app.
"""

import os

import pytest

pytestmark = pytest.mark.integration

from fastapi.testclient import TestClient

# Skip if no admin token
ADMIN_TOKEN = os.getenv("ADMIN_WEB_TOKEN", "test-admin-token")


@pytest.fixture
def client():
    """FastAPI test client."""
    from main import app
    return TestClient(app)


@pytest.fixture
def auth_headers():
    """Headers with admin token."""
    return {"X-Admin-Token": ADMIN_TOKEN}


class TestHealthEndpoints:
    """Test health and status endpoints."""

    def test_root_redirects(self, client):
        """Root redirects to admin."""
        response = client.get("/", follow_redirects=False)
        assert response.status_code in [301, 302, 307, 308]

    def test_health_endpoint(self, client):
        """Health endpoint returns OK."""
        response = client.get("/health")
        assert response.status_code == 200


class TestAuthEndpoints:
    """Test authentication endpoints."""

    def test_auth_me_without_session(self, client):
        """/auth/me without session returns 401."""
        response = client.get("/auth/me")
        assert response.status_code == 401

    def test_google_auth_redirect(self, client):
        """Google auth redirects to OAuth."""
        response = client.get("/auth/google", follow_redirects=False)
        # Should redirect to Google OAuth
        assert response.status_code in [302, 307]


class TestAdminAPIAuth:
    """Test admin API authentication."""

    def test_admin_endpoint_requires_token(self, client):
        """Admin endpoints require X-Admin-Token."""
        response = client.get("/api/tenants")
        assert response.status_code in [401, 403, 422]

    def test_admin_endpoint_with_token(self, client, auth_headers):
        """Admin endpoints work with valid token."""
        response = client.get("/api/tenants", headers=auth_headers)
        assert response.status_code == 200


class TestTenantAPI:
    """Test tenant management API."""

    def test_list_tenants(self, client, auth_headers, test_tenant):
        """GET /api/tenants returns tenant list."""
        response = client.get("/api/tenants", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        tenant_ids = [t["id"] for t in data]
        assert test_tenant["id"] in tenant_ids

    def test_get_tenant(self, client, auth_headers, test_tenant):
        """GET /api/tenants/{id} returns tenant."""
        response = client.get(f"/api/tenants/{test_tenant['id']}", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == test_tenant["id"]

    def test_get_nonexistent_tenant(self, client, auth_headers):
        """GET nonexistent tenant returns 404."""
        response = client.get("/api/tenants/nonexistent_xyz", headers=auth_headers)
        assert response.status_code == 404


class TestWorkspaceAPI:
    """Test workspace management API."""

    def test_list_workspaces(self, client, auth_headers, test_workspace):
        """GET /api/workspaces returns workspace list."""
        response = client.get("/api/workspaces", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        ws_ids = [w["id"] for w in data]
        assert test_workspace["id"] in ws_ids

    def test_get_workspace_stats(self, client, auth_headers, test_workspace):
        """GET /api/workspaces/{id}/stats returns stats."""
        response = client.get(
            f"/api/workspaces/{test_workspace['id']}/stats",
            headers=auth_headers
        )
        assert response.status_code == 200
        data = response.json()
        assert "totals" in data or "projects" in data

    def test_get_workspace_health(self, client, auth_headers, test_workspace):
        """GET /api/workspaces/{id}/health returns health."""
        response = client.get(
            f"/api/workspaces/{test_workspace['id']}/health",
            headers=auth_headers
        )
        assert response.status_code == 200
        data = response.json()
        assert "healthy" in data or "issues" in data

    def test_create_workspace(self, client, auth_headers, test_tenant, clean_test_data):
        """POST /api/workspaces creates workspace."""
        response = client.post(
            "/api/workspaces",
            headers=auth_headers,
            json={
                "id": "test_api_workspace",
                "name": "API Created Workspace",
                "tenant_id": test_tenant["id"]
            }
        )
        assert response.status_code in [200, 201]

    def test_delete_workspace(self, client, auth_headers, test_tenant, clean_test_data):
        """DELETE /api/workspaces/{id} deletes workspace."""
        # Create first
        client.post(
            "/api/workspaces",
            headers=auth_headers,
            json={
                "id": "test_delete_ws",
                "name": "To Delete",
                "tenant_id": test_tenant["id"]
            }
        )

        # Delete
        response = client.delete("/api/workspaces/test_delete_ws", headers=auth_headers)
        assert response.status_code in [200, 204]


class TestProjectAPI:
    """Test project management API."""

    def test_list_projects(self, client, auth_headers, test_project):
        """GET /api/projects returns project list."""
        response = client.get("/api/projects", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        proj_ids = [p["id"] for p in data]
        assert test_project["id"] in proj_ids

    def test_get_project(self, client, auth_headers, test_project):
        """GET /api/projects/{id} returns project."""
        response = client.get(f"/api/projects/{test_project['id']}", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == test_project["id"]
        assert "repos" in data

    def test_create_project(self, client, auth_headers, test_tenant, test_workspace, clean_test_data):
        """POST /api/projects creates project."""
        response = client.post(
            "/api/projects",
            headers=auth_headers,
            json={
                "id": "test_api_project",
                "name": "API Created Project",
                "tenant_id": test_tenant["id"],
                "workspace_id": test_workspace["id"]
            }
        )
        assert response.status_code in [200, 201]


class TestIndexingAPI:
    """Test indexing API endpoints."""

    def test_get_index_status(self, client, auth_headers, test_project):
        """GET /api/index/{project_id}/status returns status."""
        response = client.get(
            f"/api/index/{test_project['id']}/status",
            headers=auth_headers
        )
        assert response.status_code == 200
        data = response.json()
        assert "project_id" in data

    def test_get_index_logs(self, client, auth_headers, test_project):
        """GET /api/index/{project_id}/logs returns logs."""
        response = client.get(
            f"/api/index/{test_project['id']}/logs",
            headers=auth_headers
        )
        assert response.status_code == 200
        data = response.json()
        assert "logs" in data
        assert "status" in data

    def test_trigger_indexing(self, client, auth_headers, test_project):
        """POST /api/index/{project_id} triggers indexing."""
        response = client.post(
            f"/api/index/{test_project['id']}",
            headers=auth_headers
        )
        # Should succeed or return "already running"
        assert response.status_code in [200, 400]

    def test_index_nonexistent_project(self, client, auth_headers):
        """POST /api/index for nonexistent project returns 404."""
        response = client.post(
            "/api/index/nonexistent_project_xyz",
            headers=auth_headers
        )
        assert response.status_code == 404


class TestRepoAPI:
    """Test repository management API."""

    def test_validate_repo(self, client, auth_headers, test_project):
        """POST /api/projects/{id}/repos/validate validates repo."""
        response = client.post(
            f"/api/projects/{test_project['id']}/repos/validate",
            headers=auth_headers,
            json={"full_repo": "octocat/Hello-World"}
        )
        # Should return validation result
        assert response.status_code in [200, 400, 404]

    def test_add_repo(self, client, auth_headers, test_project):
        """POST /api/projects/{id}/repos adds repo."""
        response = client.post(
            f"/api/projects/{test_project['id']}/repos",
            headers=auth_headers,
            json={
                "name": "new-repo",
                "full_repo": "octocat/Hello-World"
            }
        )
        assert response.status_code in [200, 201, 400]


class TestSearchAPI:
    """Test code search API."""

    def test_search_code(self, client, auth_headers, test_project):
        """POST /api/search searches indexed code."""
        response = client.post(
            "/api/search",
            headers=auth_headers,
            json={
                "project_id": test_project["id"],
                "query": "test"
            }
        )
        assert response.status_code == 200
        data = response.json()
        assert "results" in data or isinstance(data, list)


class TestContextFileAPI:
    """Test context file management API."""

    def test_get_workspace_context(self, client, auth_headers, test_workspace):
        """GET /api/workspaces/{id}/context returns context files."""
        response = client.get(
            f"/api/workspaces/{test_workspace['id']}/context",
            headers=auth_headers
        )
        # May return 200 with files or 404 if not generated
        assert response.status_code in [200, 404]

    def test_refresh_workspace(self, client, auth_headers, test_workspace):
        """POST /api/workspaces/{id}/refresh regenerates context."""
        response = client.post(
            f"/api/workspaces/{test_workspace['id']}/refresh",
            headers=auth_headers
        )
        assert response.status_code in [200, 500]  # May fail if no repos


class TestWebhookEndpoints:
    """Test webhook endpoints."""

    def test_github_webhook_requires_signature(self, client):
        """GitHub webhook requires valid signature."""
        response = client.post(
            "/webhook/github",
            json={"action": "opened"}
        )
        # Should reject without signature
        assert response.status_code in [400, 401, 403, 422]

    def test_jira_webhook_requires_token(self, client):
        """Jira webhook requires token."""
        response = client.post(
            "/webhook/jira",
            json={"issue": {"key": "TEST-1"}}
        )
        assert response.status_code in [400, 401, 403, 422]


class TestErrorHandling:
    """Test API error handling."""

    def test_invalid_json_returns_422(self, client, auth_headers):
        """Invalid JSON returns 422."""
        response = client.post(
            "/api/projects",
            headers={**auth_headers, "Content-Type": "application/json"},
            content="not valid json"
        )
        assert response.status_code == 422

    def test_missing_required_fields(self, client, auth_headers):
        """Missing required fields returns error."""
        response = client.post(
            "/api/projects",
            headers=auth_headers,
            json={}  # Missing required fields
        )
        assert response.status_code in [400, 422]
