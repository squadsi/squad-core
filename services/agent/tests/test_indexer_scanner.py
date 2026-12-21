"""
test_indexer_scanner.py — Tests for indexer/scanner.py

Coverage:
  1. CODE_EXTS — allowed file extensions
  2. SKIP_PATHS — paths to skip
  3. MAX_FILE_SIZE — size limits
  4. _normalize_repo() — URL normalization
  5. _compute_stats() — tech stack detection
  6. Database-backed tests require PostgreSQL (marked integration)
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATA_PATH", "/tmp/squadcode_test_data")
os.makedirs("/tmp/squadcode_test_data", exist_ok=True)


# ─────────────────────────────────────────────
# 1. CODE_EXTS — Allowed Extensions
# ─────────────────────────────────────────────

class TestCodeExtensions:
    def test_python_included(self):
        from indexer.scanner import CODE_EXTS
        assert ".py" in CODE_EXTS

    def test_javascript_included(self):
        from indexer.scanner import CODE_EXTS
        assert ".js" in CODE_EXTS
        assert ".ts" in CODE_EXTS
        assert ".jsx" in CODE_EXTS
        assert ".tsx" in CODE_EXTS

    def test_common_languages_included(self):
        from indexer.scanner import CODE_EXTS
        assert ".java" in CODE_EXTS
        assert ".go" in CODE_EXTS
        assert ".rs" in CODE_EXTS
        assert ".rb" in CODE_EXTS
        assert ".php" in CODE_EXTS

    def test_config_files_included(self):
        from indexer.scanner import CODE_EXTS
        assert ".yaml" in CODE_EXTS
        assert ".yml" in CODE_EXTS
        assert ".json" in CODE_EXTS
        assert ".toml" in CODE_EXTS

    def test_web_files_included(self):
        from indexer.scanner import CODE_EXTS
        assert ".html" in CODE_EXTS
        assert ".css" in CODE_EXTS
        assert ".scss" in CODE_EXTS

    def test_binary_excluded(self):
        from indexer.scanner import CODE_EXTS
        assert ".exe" not in CODE_EXTS
        assert ".dll" not in CODE_EXTS
        assert ".so" not in CODE_EXTS
        assert ".png" not in CODE_EXTS
        assert ".jpg" not in CODE_EXTS


# ─────────────────────────────────────────────
# 2. SKIP_PATHS — Paths to Skip
# ─────────────────────────────────────────────

class TestSkipPaths:
    def test_node_modules_skipped(self):
        from indexer.scanner import SKIP_PATHS
        assert "node_modules" in SKIP_PATHS

    def test_git_skipped(self):
        from indexer.scanner import SKIP_PATHS
        assert ".git" in SKIP_PATHS

    def test_python_venv_skipped(self):
        from indexer.scanner import SKIP_PATHS
        assert ".venv" in SKIP_PATHS
        assert "venv" in SKIP_PATHS
        assert "__pycache__" in SKIP_PATHS

    def test_build_dirs_skipped(self):
        from indexer.scanner import SKIP_PATHS
        assert "dist" in SKIP_PATHS
        assert "build" in SKIP_PATHS
        assert ".next" in SKIP_PATHS
        assert "target" in SKIP_PATHS

    def test_lock_files_skipped(self):
        from indexer.scanner import SKIP_PATHS
        assert "package-lock.json" in SKIP_PATHS
        assert "yarn.lock" in SKIP_PATHS


# ─────────────────────────────────────────────
# 3. MAX_FILE_SIZE
# ─────────────────────────────────────────────

class TestMaxFileSize:
    def test_max_file_size_defined(self):
        from indexer.scanner import MAX_FILE_SIZE
        assert MAX_FILE_SIZE == 100_000  # 100KB


# ─────────────────────────────────────────────
# 4. _normalize_repo() — URL Normalization
# ─────────────────────────────────────────────

class TestNormalizeRepo:
    def test_normalizes_https_url(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("https://github.com/owner/repo")
        assert result == "owner/repo"

    def test_normalizes_git_url(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("git@github.com:owner/repo.git")
        assert result == "owner/repo"

    def test_removes_git_suffix(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("https://github.com/owner/repo.git")
        assert result == "owner/repo"

    def test_handles_already_normalized(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("owner/repo")
        assert result == "owner/repo"

    def test_strips_whitespace(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("  owner/repo  ")
        assert result == "owner/repo"


# ─────────────────────────────────────────────
# 5. Database Initialization
# ─────────────────────────────────────────────

@pytest.mark.integration
class TestDatabaseInit:
    """Database init tests require PostgreSQL (DATABASE_URL)."""

    def test_creates_index_meta_table(self):
        from indexer.scanner import get_db
        db = get_db()
        try:
            db.init_schema()
            status = db.get_index_status("__test_nonexistent__")
            assert isinstance(status, list)
        finally:
            db.close()

    def test_creates_code_index_table(self):
        from indexer.scanner import get_db
        db = get_db()
        try:
            db.init_schema()
            results = db.search("__test_nonexistent__", "test")
            assert isinstance(results, list)
        finally:
            db.close()

    def test_code_index_has_search(self):
        """Verify the database backend supports full-text search."""
        from indexer.scanner import get_db
        db = get_db()
        try:
            db.init_schema()
            # PostgreSQL uses tsvector; just verify search works
            results = db.search("__test_nonexistent__", "hello")
            assert isinstance(results, list)
        finally:
            db.close()


# ─────────────────────────────────────────────
# 6. get_index_stats() — Tech Stack Detection
# ─────────────────────────────────────────────

class TestGetIndexStats:
    def test_compute_stats_returns_dict(self):
        from indexer.scanner import _compute_stats
        result = _compute_stats([])
        assert isinstance(result, dict)

    def test_empty_file_list_returns_empty_languages(self):
        from indexer.scanner import _compute_stats
        result = _compute_stats([])
        assert result.get("languages", []) == []

    def test_detects_languages(self):
        from indexer.scanner import _compute_stats
        result = _compute_stats(["app.py", "utils.py", "app.tsx"])
        assert "languages" in result
        assert "Python" in result["languages"]


# ─────────────────────────────────────────────
# 7. get_index_status() — Index Metadata
# ─────────────────────────────────────────────

@pytest.mark.integration
class TestGetIndexStatus:
    """Index status tests require PostgreSQL (DATABASE_URL)."""

    def test_returns_list(self):
        from indexer.scanner import get_index_status
        result = get_index_status("__test_nonexistent__")
        assert isinstance(result, list)

    def test_empty_project_returns_empty_list(self):
        from indexer.scanner import get_index_status
        result = get_index_status("__test_nonexistent__")
        assert result == []

    def test_returns_metadata(self):
        from indexer.scanner import get_db

        db = get_db()
        try:
            db.init_schema()
            db.clear_repo("__test_meta__", "backend")
            db.update_meta("__test_meta__", "backend", "org/backend", 50)
            db.commit()
        finally:
            db.close()

        from indexer.scanner import get_index_status
        result = get_index_status("__test_meta__")
        assert len(result) >= 1
        entry = next(r for r in result if r["repo"] == "backend")
        assert entry["full_repo"] == "org/backend"
        assert entry["files"] == 50


# ─────────────────────────────────────────────
# 8. Index Repo (Mocked)
# ─────────────────────────────────────────────

@pytest.mark.integration
class TestIndexRepoMocked:
    def test_returns_error_without_github_token(self, monkeypatch):
        from indexer.scanner import index_repo
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

        # Without mocking GitHub, this should fail gracefully
        result = index_repo("proj_test", "backend", "org/repo")
        # Should return error dict, not crash
        assert isinstance(result, dict)
        assert "ok" in result or "message" in result


# ─────────────────────────────────────────────
# 9. File Path Filtering
# ─────────────────────────────────────────────

class TestFilePathFiltering:
    def test_should_index_python_file(self):
        from indexer.scanner import CODE_EXTS, SKIP_PATHS
        path = "src/app.py"
        ext_match = any(path.endswith(ext) for ext in CODE_EXTS)
        skip_match = any(skip in path for skip in SKIP_PATHS)
        assert ext_match is True
        assert skip_match is False

    def test_should_skip_node_modules(self):
        from indexer.scanner import SKIP_PATHS
        path = "node_modules/lodash/index.js"
        skip_match = any(skip in path for skip in SKIP_PATHS)
        assert skip_match is True

    def test_should_skip_git_directory(self):
        from indexer.scanner import SKIP_PATHS
        path = ".git/objects/abc123"
        skip_match = any(skip in path for skip in SKIP_PATHS)
        assert skip_match is True

    def test_should_skip_build_output(self):
        from indexer.scanner import SKIP_PATHS
        path = "dist/bundle.js"
        skip_match = any(skip in path for skip in SKIP_PATHS)
        assert skip_match is True


# ─────────────────────────────────────────────
# 10. Edge Cases
# ─────────────────────────────────────────────

class TestEdgeCases:
    def test_normalize_repo_empty_string(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("")
        assert result == ""

    def test_normalize_repo_github_enterprise(self):
        from indexer.scanner import _normalize_repo
        result = _normalize_repo("https://github.mycompany.com/org/repo")
        # Should extract org/repo
        assert "org/repo" in result

    def test_compute_stats_handles_empty_paths(self):
        from indexer.scanner import _compute_stats
        # Should not crash on empty or odd input
        result = _compute_stats([])
        assert result == {"languages": [], "file_count": 0}

    def test_compute_stats_handles_extensionless_files(self):
        from indexer.scanner import _compute_stats
        result = _compute_stats(["Dockerfile", "Makefile", "noext"])
        assert result["file_count"] == 3
        assert result["languages"] == []
