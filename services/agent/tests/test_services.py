"""Tests for api/services/ — Business logic layer."""
from unittest.mock import MagicMock, patch

import pytest


class TestWorkspaceService:
    @patch("api.services.workspace_service.load_json")
    def test_list_workspaces_all(self, mock_load):
        mock_load.side_effect = lambda name: {
            "workspaces": {"ws1": {"name": "A"}, "ws2": {"name": "B"}},
            "projects": {},
        }[name]
        from api.services.workspace_service import list_workspaces
        result = list_workspaces(None)
        assert len(result) == 2

    @patch("api.services.workspace_service.load_json")
    def test_list_workspaces_filtered(self, mock_load):
        mock_load.side_effect = lambda name: {
            "workspaces": {
                "ws1": {"name": "A", "tenant_id": "t1"},
                "ws2": {"name": "B", "tenant_id": "t2"},
            },
            "projects": {},
        }[name]
        from api.services.workspace_service import list_workspaces
        result = list_workspaces("t1")
        assert len(result) == 1
        assert result[0]["name"] == "A"

    @patch("api.services.workspace_service.load_json")
    def test_get_workspace(self, mock_load):
        mock_load.return_value = {"ws1": {"name": "Test"}}
        from api.services.workspace_service import get_workspace
        ws = get_workspace("ws1")
        assert ws["name"] == "Test"
        assert ws["id"] == "ws1"

    @patch("api.services.workspace_service.load_json")
    def test_get_workspace_not_found(self, mock_load):
        mock_load.return_value = {}
        from api.services.workspace_service import get_workspace
        assert get_workspace("nope") is None


class TestProjectService:
    @patch("api.services.project_service.save_json")
    @patch("api.services.project_service.load_json")
    def test_create_project(self, mock_load, mock_save):
        mock_load.return_value = {}
        from api.services.project_service import create_project
        p = create_project("My Project", "ws1", "t1")
        assert p["name"] == "My Project"
        assert p["workspace_id"] == "ws1"
        assert p["id"].startswith("proj_")
        mock_save.assert_called_once()

    @patch("api.services.project_service.save_json")
    @patch("api.services.project_service.load_json")
    def test_create_duplicate_name_raises(self, mock_load, mock_save):
        mock_load.return_value = {
            "proj_existing": {"name": "My Project", "workspace_id": "ws1", "tenant_id": "t1"},
        }
        from api.services.project_service import create_project
        with pytest.raises(ValueError, match="already exists"):
            create_project("My Project", "ws1", "t1")

    @patch("api.services.project_service.save_json")
    @patch("api.services.project_service.load_json")
    def test_add_repo(self, mock_load, mock_save):
        mock_load.return_value = {"proj1": {"repos": {}}}
        from api.services.project_service import add_repo
        result = add_repo("proj1", "v1API", "Example-Academy/v1API")
        assert result["repo_name"] == "v1API"

    @patch("api.services.project_service.load_json")
    def test_add_repo_not_found(self, mock_load):
        mock_load.return_value = {}
        from api.services.project_service import add_repo
        with pytest.raises(ValueError, match="not found"):
            add_repo("nope", "repo", "org/repo")

    @patch("api.services.project_service.load_json")
    def test_check_repo_duplicate(self, mock_load):
        mock_load.return_value = {
            "proj1": {"tenant_id": "t1", "name": "P1", "repos": {"r1": "org/repo"}},
        }
        from api.services.project_service import check_repo_duplicate
        msg = check_repo_duplicate("org/repo", "proj2", "t1")
        assert msg is not None
        assert "already exists" in msg

    @patch("api.services.project_service.load_json")
    def test_check_repo_no_duplicate(self, mock_load):
        mock_load.return_value = {"proj1": {"tenant_id": "t1", "repos": {"r1": "org/other"}}}
        from api.services.project_service import check_repo_duplicate
        assert check_repo_duplicate("org/repo", "proj2", "t1") is None


class TestInputValidation:
    def test_repo_url_normalized(self):
        from api.admin import RepoQuickAdd
        r = RepoQuickAdd(repo_name="Panel", full_repo="https://github.com/Example-Academy/Panel.git")
        assert r.full_repo == "Example-Academy/Panel"

    def test_repo_ssh_normalized(self):
        from api.admin import RepoQuickAdd
        r = RepoQuickAdd(repo_name="Panel", full_repo="git@github.com:Example-Academy/Panel.git")
        assert r.full_repo == "Example-Academy/Panel"

    def test_repo_invalid_rejected(self):
        from api.admin import RepoQuickAdd
        with pytest.raises(Exception):
            RepoQuickAdd(repo_name="x", full_repo="not-a-repo")

    def test_user_invalid_role_rejected(self):
        from api.admin import UserCreate
        with pytest.raises(Exception):
            UserCreate(phone="123", name="Test", role="hacker")

    def test_user_valid_role_accepted(self):
        from api.admin import UserCreate
        u = UserCreate(phone="123", name="Test", role="feature_enabler")
        assert u.role == "feature_enabler"
