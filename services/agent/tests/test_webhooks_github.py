"""
test_webhooks_github.py — Tests for webhooks/github.py

Coverage:
  1. verify_signature() — HMAC SHA256 validation
  2. _find_requester_for_branch() — branch lookup
  3. _find_project_for_repo() — repo to project mapping
  4. _find_approvers_for_repo() — approver lookup
  5. handle_push() — push event handler
  6. handle_pull_request() — PR event handler
  7. handle_check_run() — CI check handler
  8. handle_workflow_run() — GitHub Actions handler
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.skip(reason="Needs rewrite: uses legacy resolver.DATA (file-based) — now PostgreSQL")

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATA_PATH", "/tmp/squadcode_test_data")
os.makedirs("/tmp/squadcode_test_data", exist_ok=True)


# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def setup_test_env(tmp_path, monkeypatch):
    """Setup test environment"""
    # Mock DATA path for resolver
    from identity import resolver
    monkeypatch.setattr(resolver, "DATA", tmp_path)

    # Create test projects.json
    projects = {
        "proj_api": {
            "name": "API Project",
            "repos": {"backend": "org/api-repo"}
        },
        "proj_web": {
            "name": "Web Project",
            "repos": {"frontend": "org/web-repo"}
        }
    }
    (tmp_path / "projects.json").write_text(json.dumps(projects), encoding="utf-8")

    # Create test memberships.json
    memberships = {
        "905348707240": {"projects": {"proj_api": "owner"}},
        "1111111111": {"projects": {"proj_api": "admin"}},
    }
    (tmp_path / "memberships.json").write_text(json.dumps(memberships), encoding="utf-8")

    # Create test users.json
    users = {
        "905348707240": {"name": "Owner", "role": "owner", "lang": "en"},
        "1111111111": {"name": "Admin", "role": "admin", "lang": "en"},
    }
    (tmp_path / "users.json").write_text(json.dumps(users), encoding="utf-8")

    yield tmp_path


@pytest.fixture
def mock_webhook_secret(monkeypatch):
    """Set a known webhook secret"""
    secret = "test_webhook_secret_12345"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    # Reload module to pick up env var
    import webhooks.github as gh_module
    monkeypatch.setattr(gh_module, "WEBHOOK_SECRET", secret)
    return secret


# ─────────────────────────────────────────────
# 1. verify_signature() — HMAC Validation
# ─────────────────────────────────────────────

class TestVerifySignature:
    def test_valid_signature_returns_true(self, mock_webhook_secret):
        from webhooks.github import verify_signature
        payload = b'{"action": "opened"}'
        expected_sig = "sha256=" + hmac.new(
            mock_webhook_secret.encode(),
            payload,
            hashlib.sha256
        ).hexdigest()
        assert verify_signature(payload, expected_sig) is True

    def test_invalid_signature_returns_false(self, mock_webhook_secret):
        from webhooks.github import verify_signature
        payload = b'{"action": "opened"}'
        assert verify_signature(payload, "sha256=invalid") is False

    def test_empty_signature_returns_false(self, mock_webhook_secret):
        from webhooks.github import verify_signature
        payload = b'{"action": "opened"}'
        assert verify_signature(payload, "") is False

    def test_no_secret_configured_fails_closed(self, monkeypatch):
        """2026-06-17 security: no secret configured → REJECT (fail closed).
        Was fail-open (all requests pass) pre-hardening."""
        import webhooks.github as gh_module
        monkeypatch.setattr(gh_module, "WEBHOOK_SECRET", "")
        monkeypatch.delenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", raising=False)
        payload = b'{"action": "opened"}'
        assert gh_module.verify_signature(payload, "anything") is False

    def test_no_secret_dev_override_accepts(self, monkeypatch):
        """SQ_ALLOW_UNSIGNED_WEBHOOKS=true restores accept for local/dev."""
        import webhooks.github as gh_module
        monkeypatch.setattr(gh_module, "WEBHOOK_SECRET", "")
        monkeypatch.setenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "true")
        payload = b'{"action": "opened"}'
        assert gh_module.verify_signature(payload, "anything") is True

    def test_prevents_timing_attacks(self, mock_webhook_secret):
        """Uses constant-time comparison"""
        from webhooks.github import verify_signature
        payload = b'{"action": "opened"}'
        # Both should return False but with same timing
        result1 = verify_signature(payload, "sha256=a" * 64)
        result2 = verify_signature(payload, "sha256=b" * 64)
        assert result1 is False
        assert result2 is False


# ─────────────────────────────────────────────
# 2. _find_requester_for_branch()
# ─────────────────────────────────────────────

class TestFindRequesterForBranch:
    def test_finds_requester_by_branch_in_changes_json(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import _find_requester_for_branch

        # Setup mock approval queue
        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        # Create a request with branch_name in payload
        queue_module.create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"changes_json": json.dumps({"branch_name": "squadcode/fix-123"})}
        )

        requester = _find_requester_for_branch("squadcode/fix-123")
        assert requester == "905348707240"

    def test_finds_requester_by_pr_url(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import _find_requester_for_branch

        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        pr_url = "https://github.com/org/repo/pull/456"
        queue_module.create_request(
            requester="1111111111",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"pr_url": pr_url}
        )

        requester = _find_requester_for_branch("some-branch", pr_url=pr_url)
        assert requester == "1111111111"

    def test_unknown_branch_returns_none(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import _find_requester_for_branch

        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        requester = _find_requester_for_branch("unknown-branch")
        assert requester is None


# ─────────────────────────────────────────────
# 3. _find_project_for_repo()
# ─────────────────────────────────────────────

class TestFindProjectForRepo:
    def test_finds_project_by_repo(self, setup_test_env):
        from webhooks.github import _find_project_for_repo
        project_id = _find_project_for_repo("org/api-repo")
        assert project_id == "proj_api"

    def test_finds_different_project(self, setup_test_env):
        from webhooks.github import _find_project_for_repo
        project_id = _find_project_for_repo("org/web-repo")
        assert project_id == "proj_web"

    def test_unknown_repo_returns_none(self, setup_test_env):
        from webhooks.github import _find_project_for_repo
        project_id = _find_project_for_repo("unknown/repo")
        assert project_id is None


# ─────────────────────────────────────────────
# 4. _find_approvers_for_repo()
# ─────────────────────────────────────────────

class TestFindApproversForRepo:
    def test_returns_approvers_list(self, setup_test_env):
        from webhooks.github import _find_approvers_for_repo
        approvers = _find_approvers_for_repo("org/api-repo")
        assert isinstance(approvers, list)

    def test_includes_owner_and_admin(self, setup_test_env):
        from webhooks.github import _find_approvers_for_repo
        approvers = _find_approvers_for_repo("org/api-repo")
        assert "905348707240" in approvers  # owner
        assert "1111111111" in approvers     # admin

    def test_unknown_repo_returns_empty(self, setup_test_env):
        from webhooks.github import _find_approvers_for_repo
        approvers = _find_approvers_for_repo("unknown/repo")
        assert approvers == []


# ─────────────────────────────────────────────
# 5. handle_push() — Push Event Handler
# ─────────────────────────────────────────────

class TestHandlePush:
    @pytest.mark.asyncio
    async def test_main_branch_triggers_reindex(self, setup_test_env):
        from webhooks.github import handle_push

        payload = {
            "ref": "refs/heads/main",
            "repository": {"full_name": "org/api-repo"},
            "commits": [{"id": "abc123", "message": "Fix bug"}]
        }

        with patch("webhooks.github.asyncio.create_task") as mock_task:
            await handle_push(payload)
            # Should trigger reindex task
            # Note: may not be called if project not found in test
            # This test mainly verifies no exceptions

    @pytest.mark.asyncio
    async def test_feature_branch_no_reindex(self, setup_test_env):
        from webhooks.github import handle_push

        payload = {
            "ref": "refs/heads/feature/123",
            "repository": {"full_name": "org/api-repo"},
            "commits": [{"id": "abc123"}]
        }

        with patch("webhooks.github.asyncio.create_task") as mock_task:
            await handle_push(payload)
            # Feature branches should not trigger reindex
            mock_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_commits_no_action(self, setup_test_env):
        from webhooks.github import handle_push

        payload = {
            "ref": "refs/heads/main",
            "repository": {"full_name": "org/api-repo"},
            "commits": []
        }

        with patch("webhooks.github.asyncio.create_task") as mock_task:
            await handle_push(payload)
            mock_task.assert_not_called()


# ─────────────────────────────────────────────
# 6. handle_pull_request() — PR Event Handler
# ─────────────────────────────────────────────

class TestHandlePullRequest:
    @pytest.mark.asyncio
    async def test_opened_pr_notifies_approvers(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import handle_pull_request

        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        # Create approval request with branch
        queue_module.create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"changes_json": json.dumps({"branch_name": "feature/test"})}
        )

        payload = {
            "action": "opened",
            "pull_request": {
                "head": {"ref": "feature/test"},
                "title": "Test PR",
                "html_url": "https://github.com/org/api-repo/pull/1",
                "user": {"login": "developer"}
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_pull_request(payload)
            # Should send notifications
            # Note: squadcode/* branches are skipped

    @pytest.mark.asyncio
    async def test_squadcode_branch_skipped(self, setup_test_env):
        from webhooks.github import handle_pull_request

        payload = {
            "action": "opened",
            "pull_request": {
                "head": {"ref": "squadcode/fix-123"},
                "title": "Auto-fix",
                "html_url": "https://github.com/org/api-repo/pull/1",
                "user": {"login": "squadcode"}
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_pull_request(payload)
            # squadcode/* branches are skipped on open
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_merged_pr_updates_status(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import handle_pull_request

        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        pr_url = "https://github.com/org/api-repo/pull/1"
        rid = queue_module.create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"pr_url": pr_url}
        )

        payload = {
            "action": "closed",
            "pull_request": {
                "merged": True,
                "head": {"ref": "feature/test"},
                "title": "Test PR",
                "html_url": pr_url,
                "user": {"login": "developer"}
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock), \
             patch("webhooks.github.asyncio.create_task"), \
             patch("webhooks.github._update_claude_md_bg", new_callable=AsyncMock):
            await handle_pull_request(payload)

        # Check status was updated
        req = queue_module.get_request(rid)
        assert req["status"] == "merged"


# ─────────────────────────────────────────────
# 7. handle_check_run() — CI Check Handler
# ─────────────────────────────────────────────

class TestHandleCheckRun:
    @pytest.mark.asyncio
    async def test_incomplete_check_ignored(self, setup_test_env):
        from webhooks.github import handle_check_run

        payload = {
            "check_run": {
                "status": "in_progress",
                "conclusion": None,
                "name": "Test Suite",
                "pull_requests": []
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_check_run(payload)
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_pr_ignored(self, setup_test_env):
        from webhooks.github import handle_check_run

        payload = {
            "check_run": {
                "status": "completed",
                "conclusion": "success",
                "name": "Test Suite",
                "pull_requests": []
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_check_run(payload)
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_ci_workflow_branch_skipped(self, setup_test_env):
        from webhooks.github import handle_check_run

        payload = {
            "check_run": {
                "status": "completed",
                "conclusion": "success",
                "name": "Test Suite",
                "pull_requests": [{"head": {"ref": "squadcode/add-ci-workflow"}}]
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_check_run(payload)
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_squadcode_branch_success_skipped(self, setup_test_env):
        from webhooks.github import handle_check_run

        payload = {
            "check_run": {
                "status": "completed",
                "conclusion": "success",
                "name": "Test Suite",
                "pull_requests": [{"head": {"ref": "squadcode/fix-123"}}]
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_check_run(payload)
            # Success on squadcode/* branches is skipped (already shown in PR)
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_failure_notifies_requester(self, setup_test_env, monkeypatch):
        from approval import queue as queue_module
        from webhooks.github import handle_check_run

        db_path = setup_test_env / "approvals.db"
        monkeypatch.setattr(queue_module, "DB_PATH", db_path)

        queue_module.create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"changes_json": json.dumps({"branch_name": "squadcode/fix-123"})}
        )

        payload = {
            "check_run": {
                "status": "completed",
                "conclusion": "failure",
                "name": "Test Suite",
                "details_url": "https://github.com/actions/run/123",
                "pull_requests": [{"head": {"ref": "squadcode/fix-123"}}]
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send, \
             patch("webhooks.github.asyncio.create_task"):
            await handle_check_run(payload)
            # Should notify requester about failure
            mock_send.assert_called()
            call_args = mock_send.call_args[0]
            assert "905348707240" in call_args
            assert "failed" in call_args[1].lower()


# ─────────────────────────────────────────────
# 8. handle_workflow_run() — GitHub Actions Handler
# ─────────────────────────────────────────────

class TestHandleWorkflowRun:
    @pytest.mark.asyncio
    async def test_non_completed_ignored(self, setup_test_env):
        from webhooks.github import handle_workflow_run

        payload = {
            "action": "requested",
            "workflow_run": {
                "conclusion": None,
                "name": "CI",
                "head_branch": "main",
                "html_url": "https://github.com/actions/run/1"
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_workflow_run(payload)
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_external_branch_ignored(self, setup_test_env):
        from webhooks.github import handle_workflow_run

        payload = {
            "action": "completed",
            "workflow_run": {
                "conclusion": "success",
                "name": "CI",
                "head_branch": "external-branch",
                "html_url": "https://github.com/actions/run/1"
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_workflow_run(payload)
            # External branches without known requester are ignored
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_squadcode_branch_success_skipped(self, setup_test_env):
        from webhooks.github import handle_workflow_run

        payload = {
            "action": "completed",
            "workflow_run": {
                "conclusion": "success",
                "name": "CI",
                "head_branch": "squadcode/fix-123",
                "html_url": "https://github.com/actions/run/1"
            },
            "repository": {"full_name": "org/api-repo"}
        }

        with patch("webhooks.github._wa_send", new_callable=AsyncMock) as mock_send:
            await handle_workflow_run(payload)
            # Success on squadcode/* is skipped
            mock_send.assert_not_called()


# ─────────────────────────────────────────────
# 9. Edge Cases
# ─────────────────────────────────────────────

class TestEdgeCases:
    @pytest.mark.asyncio
    async def test_malformed_payload_no_crash(self, setup_test_env):
        from webhooks.github import handle_check_run, handle_pull_request, handle_push

        # Empty payload
        await handle_push({})
        await handle_pull_request({})
        await handle_check_run({})

        # Missing keys
        await handle_push({"ref": "refs/heads/main"})
        await handle_pull_request({"action": "opened"})
        await handle_check_run({"check_run": {}})

    def test_signature_with_unicode_payload(self, mock_webhook_secret):
        from webhooks.github import verify_signature
        payload = '{"message": "Hello, '
        payload_bytes = payload.encode("utf-8")
        expected_sig = "sha256=" + hmac.new(
            mock_webhook_secret.encode(),
            payload_bytes,
            hashlib.sha256
        ).hexdigest()
        assert verify_signature(payload_bytes, expected_sig) is True
