"""
test_workspace_store.py — Tests for workspace/store.py

Tests all 5 public functions across all phases.
Uses mock DB and temp filesystem.
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import workspace.store as store

# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def reset_phase():
    """Reset phase after each test."""
    original = store._PHASE
    yield
    store._PHASE = original


@pytest.fixture
def tmp_workspace(tmp_path):
    """Create a temp workspace directory structure."""
    ws_dir = tmp_path / "tenants" / "t1" / "workspaces" / "ws1"
    ws_dir.mkdir(parents=True)
    proj_dir = tmp_path / "tenants" / "t1" / "projects" / "p1"
    proj_dir.mkdir(parents=True)
    repo_dir = proj_dir / "repos" / "backend"
    repo_dir.mkdir(parents=True)
    return tmp_path


@pytest.fixture
def mock_db():
    """Mock database operations."""
    rows = {}

    def make_key(tenant_id, scope, scope_id, repo_name, file_name):
        return f"{tenant_id}:{scope}:{scope_id}:{repo_name or ''}:{file_name}"

    mock_cursor = MagicMock()

    def execute_side_effect(sql, params=None):
        sql_upper = sql.strip().upper()
        if sql_upper.startswith("SELECT CONTENT"):
            key = make_key(params[0], params[1], params[2], params[3], params[4])
            row = rows.get(key)
            mock_cursor.fetchone.return_value = {"content": row["content"]} if row else None
        elif sql_upper.startswith("SELECT 1"):
            key = make_key(params[0], params[1], params[2], params[3], params[4])
            mock_cursor.fetchone.return_value = {"1": 1} if key in rows else None
        elif sql_upper.startswith("SELECT FILE_NAME"):
            prefix = f"{params[0]}:{params[1]}:{params[2]}:"
            matching = [v for k, v in rows.items() if k.startswith(prefix)]
            mock_cursor.fetchall.return_value = matching
        elif sql_upper.startswith("INSERT"):
            key = make_key(params[0], params[1], params[2], params[3], params[4])
            rows[key] = {
                "file_name": params[4],
                "repo_name": params[3] or "",
                "content": params[5],
                "updated_at": datetime.now(timezone.utc),
            }
        elif sql_upper.startswith("DELETE"):
            key = make_key(params[0], params[1], params[2], params[3], params[4])
            rows.pop(key, None)

    mock_cursor.execute.side_effect = execute_side_effect
    mock_cursor.fetchone.return_value = None
    mock_cursor.fetchall.return_value = []

    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_cursor)
    ctx.__exit__ = MagicMock(return_value=False)

    with patch("db.get_cursor", return_value=ctx):
        yield rows


# ── Phase 2 Tests (write-through) ──────────────────────────────────

class TestPhase2WriteThrough:
    def test_write_saves_to_both(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            ok = store.write_file("t1", "workspace", "ws1", "CLAUDE.md", "# Context")
        assert ok
        # Check filesystem
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        assert fs_path.read_text() == "# Context"
        # Check DB
        assert "t1:workspace:ws1::CLAUDE.md" in mock_db
        assert mock_db["t1:workspace:ws1::CLAUDE.md"]["content"] == "# Context"

    def test_read_uses_filesystem(self, tmp_workspace, mock_db):
        store._PHASE = 2
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        fs_path.write_text("filesystem content")
        # DB has different content
        mock_db["t1:workspace:ws1::CLAUDE.md"] = {"content": "db content", "file_name": "CLAUDE.md", "repo_name": "", "updated_at": datetime.now(timezone.utc)}

        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "filesystem content"  # Phase 2 reads from filesystem

    def test_write_project_file(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            ok = store.write_file("t1", "project", "p1", "SKILLS.md", "# Skills")
        assert ok
        fs_path = tmp_workspace / "tenants" / "t1" / "projects" / "p1" / "SKILLS.md"
        assert fs_path.read_text() == "# Skills"
        assert mock_db["t1:project:p1::SKILLS.md"]["content"] == "# Skills"

    def test_write_repo_file(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            ok = store.write_file("t1", "repo", "p1", "CLAUDE.md", "# Repo", repo_name="backend")
        assert ok
        fs_path = tmp_workspace / "tenants" / "t1" / "projects" / "p1" / "repos" / "backend" / "CLAUDE.md"
        assert fs_path.read_text() == "# Repo"
        assert mock_db["t1:repo:p1:backend:CLAUDE.md"]["content"] == "# Repo"

    def test_file_exists_checks_filesystem(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            assert not store.file_exists("t1", "workspace", "ws1", "CLAUDE.md")
            (tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md").write_text("x")
            assert store.file_exists("t1", "workspace", "ws1", "CLAUDE.md")

    def test_empty_params_return_safely(self, mock_db):
        store._PHASE = 2
        assert store.read_file("", "workspace", "ws1", "CLAUDE.md") == ""
        assert store.write_file("t1", "workspace", "", "CLAUDE.md", "x") is False
        assert store.file_exists("t1", "workspace", "ws1", "") is False
        assert store.list_files("", "workspace", "ws1") == []

    def test_list_files_from_filesystem(self, tmp_workspace, mock_db):
        store._PHASE = 2
        ws_dir = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1"
        (ws_dir / "CLAUDE.md").write_text("a")
        (ws_dir / "SKILLS.md").write_text("b")
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            files = store.list_files("t1", "workspace", "ws1")
        assert len(files) == 2
        names = [f["file_name"] for f in files]
        assert "CLAUDE.md" in names
        assert "SKILLS.md" in names


# ── Phase 3 Tests (read-verify) ────────────────────────────────────

class TestPhase3ReadVerify:
    def test_db_matches_fs_returns_db(self, tmp_workspace, mock_db):
        store._PHASE = 3
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        fs_path.write_text("same content")
        mock_db["t1:workspace:ws1::CLAUDE.md"] = {"content": "same content", "file_name": "CLAUDE.md", "repo_name": "", "updated_at": datetime.now(timezone.utc)}

        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "same content"

    def test_mismatch_uses_fs_and_heals(self, tmp_workspace, mock_db):
        store._PHASE = 3
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        fs_path.write_text("filesystem version")
        mock_db["t1:workspace:ws1::CLAUDE.md"] = {"content": "stale db version", "file_name": "CLAUDE.md", "repo_name": "", "updated_at": datetime.now(timezone.utc)}

        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "filesystem version"
        # DB should be healed
        assert mock_db["t1:workspace:ws1::CLAUDE.md"]["content"] == "filesystem version"

    def test_db_miss_syncs_from_fs(self, tmp_workspace, mock_db):
        store._PHASE = 3
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        fs_path.write_text("only on fs")

        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "only on fs"
        assert "t1:workspace:ws1::CLAUDE.md" in mock_db


# ── Phase 4 Tests (db-primary) ─────────────────────────────────────

class TestPhase4DBPrimary:
    def test_reads_from_db(self, tmp_workspace, mock_db):
        store._PHASE = 4
        mock_db["t1:workspace:ws1::CLAUDE.md"] = {"content": "db content", "file_name": "CLAUDE.md", "repo_name": "", "updated_at": datetime.now(timezone.utc)}

        content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "db content"

    def test_falls_back_to_fs(self, tmp_workspace, mock_db):
        store._PHASE = 4
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        fs_path.write_text("fallback content")

        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            content = store.read_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert content == "fallback content"
        # Should have synced to DB
        assert "t1:workspace:ws1::CLAUDE.md" in mock_db


# ── Delete Tests ────────────────────────────────────────────────────

class TestDelete:
    def test_delete_removes_from_both(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            store.write_file("t1", "workspace", "ws1", "CLAUDE.md", "to delete")
            assert store.file_exists("t1", "workspace", "ws1", "CLAUDE.md")
            store.delete_file("t1", "workspace", "ws1", "CLAUDE.md")
        assert "t1:workspace:ws1::CLAUDE.md" not in mock_db
        fs_path = tmp_workspace / "tenants" / "t1" / "workspaces" / "ws1" / "CLAUDE.md"
        assert not fs_path.exists()


# ── Overwrite Tests ─────────────────────────────────────────────────

class TestOverwrite:
    def test_write_overwrites_existing(self, tmp_workspace, mock_db):
        store._PHASE = 2
        with patch("workspace.project_init.SQUADCODE_BASE", tmp_workspace):
            store.write_file("t1", "project", "p1", "CLAUDE.md", "version 1")
            store.write_file("t1", "project", "p1", "CLAUDE.md", "version 2")
        fs_path = tmp_workspace / "tenants" / "t1" / "projects" / "p1" / "CLAUDE.md"
        assert fs_path.read_text() == "version 2"
        assert mock_db["t1:project:p1::CLAUDE.md"]["content"] == "version 2"
