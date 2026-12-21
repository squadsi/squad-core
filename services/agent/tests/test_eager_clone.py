"""Regression for the 2026-06-04 tenant-onboarding eager-clone feature.

Pre-warms `LocalRepoManager` cache when a customer installs the
SquadCode GitHub App (or via explicit ops API call). Eliminates
the 60-90s cold-clone cost on first spec per project.

These tests lock the pure-function behavior. The webhook + API
integration is tested implicitly via source-level pins.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from workspace.eager_clone import (
    EagerCloneResult,
    _clone_one_project,
    _eager_clone_enabled,
    _projects_per_tenant_cap,
    schedule_warm_in_background,
    warm_workspace_pool_for_tenant,
)

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (_AGENT_ROOT / rel).read_text(encoding="utf-8")


def test_projects_per_tenant_cap_default():
    if "EAGER_CLONE_PROJECTS_PER_TENANT" in os.environ:
        del os.environ["EAGER_CLONE_PROJECTS_PER_TENANT"]
    assert _projects_per_tenant_cap() == 5


def test_projects_per_tenant_cap_env_override(monkeypatch):
    monkeypatch.setenv("EAGER_CLONE_PROJECTS_PER_TENANT", "12")
    assert _projects_per_tenant_cap() == 12
    monkeypatch.setenv("EAGER_CLONE_PROJECTS_PER_TENANT", "junk")
    assert _projects_per_tenant_cap() == 5
    monkeypatch.setenv("EAGER_CLONE_PROJECTS_PER_TENANT", "0")
    assert _projects_per_tenant_cap() == 1  # clamped to ≥ 1


def test_warm_skipped_on_empty_tenant_id(monkeypatch):
    result = asyncio.run(warm_workspace_pool_for_tenant(""))
    assert "no tenant_id" in result.skipped_reason


def test_warm_with_explicit_enforce_false_bypasses_flag(monkeypatch):
    """Ops endpoints pass `enforce_flag=False` so manual calls
    always proceed."""
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value.fetchall.return_value = []
    fake_cm.__exit__.return_value = False
    with patch("db.get_cursor", return_value=fake_cm):
        result = asyncio.run(warm_workspace_pool_for_tenant(
            "tenant_x", enforce_flag=False,
        ))
    # Either skipped_reason="tenant has no projects" or
    # project_count==0 — both indicate the flag-off shortcut did
    # NOT fire.
    assert "eager clone is off" not in result.skipped_reason


# ─────────────────────────────────────────────────────────────────────
# _clone_one_project — pure synchronous helper
# ─────────────────────────────────────────────────────────────────────

def test_clone_one_project_succeeds():
    project = {
        "id": "proj_a",
        "name": "Backend V1",
        "repos": {"backend": "Org/backend-repo"},
    }
    result = EagerCloneResult(tenant_id="t1")
    mock_mgr = MagicMock()
    with patch("workspace.local_repo.LocalRepoManager", return_value=mock_mgr), \
         patch("identity.github_token.get_github_token_for_repo", return_value="ghs_xxx"):
        _clone_one_project(project, "t1", result)
    assert result.project_count == 1
    assert result.repo_count == 1
    assert result.succeeded == 1
    assert result.failed == []
    mock_mgr.ensure_repo.assert_called_once_with("backend")


def test_clone_one_project_records_token_failure():
    project = {
        "id": "proj_a",
        "name": "Backend V1",
        "repos": {"backend": "Org/repo"},
    }
    result = EagerCloneResult(tenant_id="t1")
    with patch("identity.github_token.get_github_token_for_repo", return_value=""):
        _clone_one_project(project, "t1", result)
    assert result.succeeded == 0
    assert len(result.failed) == 1
    assert "no github token" in result.failed[0][1]


def test_clone_one_project_continues_after_per_repo_failure():
    """One repo's clone failure must not stop the others."""
    project = {
        "id": "proj_a",
        "name": "Multi",
        "repos": {"r1": "Org/r1", "r2": "Org/r2"},
    }
    result = EagerCloneResult(tenant_id="t1")

    class FlakyMgr:
        def __init__(self, *a, **kw):
            self._calls = 0

        def ensure_repo(self, alias):
            self._calls += 1
            if alias == "r1":
                raise RuntimeError("clone failed for r1")
            return Path("/tmp/fake")

    with patch("workspace.local_repo.LocalRepoManager", FlakyMgr), \
         patch("identity.github_token.get_github_token_for_repo", return_value="ghs"):
        _clone_one_project(project, "t1", result)
    assert result.repo_count == 2
    assert result.succeeded == 1
    assert len(result.failed) == 1
    assert "r1" in result.failed[0][0]


def test_clone_one_project_empty_repos_short_circuits():
    project = {"id": "proj_a", "name": "Empty", "repos": {}}
    result = EagerCloneResult(tenant_id="t1")
    _clone_one_project(project, "t1", result)
    assert result.project_count == 0
    assert result.repo_count == 0


def test_clone_one_project_handles_string_repos_json():
    """JSONB-encoded repos may come back as a string from psycopg
    when raw — _clone_one_project tolerates that."""
    project = {
        "id": "proj_a",
        "name": "Stringly typed",
        "repos": '{"backend": "Org/r"}',  # raw JSON string
    }
    result = EagerCloneResult(tenant_id="t1")
    mock_mgr = MagicMock()
    with patch("workspace.local_repo.LocalRepoManager", return_value=mock_mgr), \
         patch("identity.github_token.get_github_token_for_repo", return_value="ghs"):
        _clone_one_project(project, "t1", result)
    assert result.succeeded == 1


# ─────────────────────────────────────────────────────────────────────
# schedule_warm_in_background — fire-and-forget shape
# ─────────────────────────────────────────────────────────────────────

def test_schedule_warm_no_running_loop_uses_thread():
    """When called outside an event loop (the typical webhook case
    when FastAPI runs the handler in a thread pool), the scheduler
    must spawn a thread instead of crashing on
    `get_running_loop` RuntimeError."""
    # Patch warm_workspace_pool_for_tenant so we don't actually run
    # the network calls.
    with patch("workspace.eager_clone.warm_workspace_pool_for_tenant",
               new=MagicMock(return_value=asyncio.sleep(0))):
        # Should not raise
        schedule_warm_in_background("tenant_x")


# ─────────────────────────────────────────────────────────────────────
# Source-level pins for webhook + ops endpoint
# ─────────────────────────────────────────────────────────────────────

def test_webhook_handles_installation_event():
    src = _read("api/admin.py")
    assert 'event == "installation"' in src, (
        "GitHub webhook no longer routes the `installation` event "
        "— eager-clone warm-up never fires on new tenant connect."
    )
    # And it MUST call schedule_warm_in_background — not the sync version
    # that would block the webhook.
    assert "schedule_warm_in_background" in src


def test_admin_api_eager_clone_endpoint_exists():
    src = _read("api/admin.py")
    assert '@router.post("/api/admin/eager_clone"' in src, (
        "Admin /api/admin/eager_clone endpoint missing — ops can't "
        "manually trigger warm-up for a tenant."
    )
    # Must use the bypass-flag variant so manual calls always run.
    assert "enforce_flag=False" in src
