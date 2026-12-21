"""
test_indexer_integration.py — Integration tests for code indexer

Tests REAL:
- GitHub API access
- PostgreSQL full-text search
- File content extraction
- Progress callbacks
"""

import os

import pytest

from indexer.scanner import (
    CODE_EXTS,
    SKIP_PATHS,
    USE_POSTGRES,
    get_db,
    get_index_stats,
    get_index_status,
    index_repo,
    search_code,
)

# Skip if no GitHub token
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
pytestmark = pytest.mark.skipif(not GITHUB_TOKEN, reason="GITHUB_TOKEN not set")


class TestDatabaseBackend:
    """Test database backend selection and operations."""

    def test_uses_postgres_when_configured(self):
        """Verify PostgreSQL backend is used when DATABASE_URL is set."""
        assert USE_POSTGRES == True, "Should use PostgreSQL when DATABASE_URL is set"

    def test_get_db_returns_postgres_backend(self):
        """get_db() returns PostgresBackend."""
        db = get_db()
        assert type(db).__name__ == "PostgresBackend"
        db.close()

    def test_db_schema_initialization(self):
        """Schema initializes without error."""
        db = get_db()
        db.init_schema()  # Should not raise
        db.close()

    def test_insert_and_search(self, clean_test_data):
        """Insert content and search for it."""
        db = get_db()
        db.init_schema()
        db.clear_repo("test_search", "test_repo")
        db.insert_chunk("test_search", "test_repo", "main.py", """
            def calculate_fibonacci(n):
                if n <= 1:
                    return n
                return calculate_fibonacci(n-1) + calculate_fibonacci(n-2)
        """, """
            def calculate_fibonacci(n):
                if n <= 1:
                    return n
                return calculate_fibonacci(n-1) + calculate_fibonacci(n-2)
        """)
        db.commit()

        # Search for the function
        results = db.search("test_search", "fibonacci")
        db.close()

        assert len(results) >= 1
        assert any("fibonacci" in r.get("file_path", "").lower() or
                   "fibonacci" in r.get("content", "").lower()
                   for r in results)

    def test_clear_repo_removes_data(self, clean_test_data):
        """clear_repo removes all data for that repo."""
        db = get_db()
        db.init_schema()

        # Insert data
        db.insert_chunk("test_clear", "repo1", "file.py", "content1", "content1")
        db.insert_chunk("test_clear", "repo2", "file.py", "content2", "content2")
        db.commit()

        # Clear only repo1
        db.clear_repo("test_clear", "repo1")
        db.commit()

        # repo2 should still exist
        results = db.search("test_clear", "content2")
        db.close()
        assert len(results) >= 1


class TestGitHubAccess:
    """Test GitHub API access."""

    def test_can_access_public_repo(self):
        """Can access public GitHub repo."""
        from github import Github
        gh = Github(GITHUB_TOKEN)
        repo = gh.get_repo("octocat/Hello-World")
        assert repo.full_name == "octocat/Hello-World"

    def test_can_get_repo_tree(self):
        """Can get repository file tree."""
        from github import Github
        gh = Github(GITHUB_TOKEN)
        repo = gh.get_repo("octocat/Hello-World")
        tree = repo.get_git_tree("master", recursive=True)
        assert len(tree.tree) > 0

    def test_can_get_blob_content(self):
        """Can fetch file content via blob API."""
        import base64

        from github import Github
        gh = Github(GITHUB_TOKEN)
        repo = gh.get_repo("octocat/Hello-World")
        tree = repo.get_git_tree("master", recursive=True)

        # Find README
        readme_item = next((item for item in tree.tree if "README" in item.path), None)
        assert readme_item is not None

        blob = repo.get_git_blob(readme_item.sha)
        content = base64.b64decode(blob.content).decode("utf-8")
        assert "Hello World" in content


class TestIndexRepo:
    """Test full index_repo function."""

    def test_index_public_repo(self, clean_test_data):
        """Index a public GitHub repo."""
        progress_messages = []

        def progress_cb(msg):
            progress_messages.append(msg)

        result = index_repo(
            project_id="test_index_public",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN,
            progress_callback=progress_cb
        )

        assert result["ok"] == True
        assert result["files_indexed"] >= 1
        assert len(progress_messages) > 0  # Should have progress updates

    def test_index_repo_invalid_path(self):
        """Invalid repo path returns error."""
        result = index_repo(
            project_id="test_invalid",
            repo_name="bad",
            full_repo="not-a-valid-path",
            token=GITHUB_TOKEN
        )
        assert result["ok"] == False
        assert "Invalid repo path" in result["message"]

    def test_index_repo_nonexistent(self):
        """Nonexistent repo returns error."""
        result = index_repo(
            project_id="test_nonexistent",
            repo_name="bad",
            full_repo="definitely-not-real/repo-xyz-999",
            token=GITHUB_TOKEN
        )
        assert result["ok"] == False
        assert "Error" in result["message"]

    def test_index_updates_meta(self, clean_test_data):
        """Index updates metadata table."""
        index_repo(
            project_id="test_meta",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )

        status = get_index_status("test_meta")
        assert len(status) >= 1
        assert any(s["repo_name"] == "hello" for s in status)

    def test_progress_callback_receives_updates(self, clean_test_data):
        """Progress callback receives real-time updates."""
        messages = []

        def cb(msg):
            messages.append(msg)

        index_repo(
            project_id="test_progress",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN,
            progress_callback=cb
        )

        # Should have multiple progress messages
        assert len(messages) >= 2  # At least start and end
        assert any("files to index" in m for m in messages)


class TestSearchCode:
    """Test code search functionality."""

    @pytest.fixture(autouse=True)
    def setup_indexed_repo(self, clean_test_data):
        """Index a repo before search tests."""
        index_repo(
            project_id="test_search_project",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )

    def test_search_finds_content(self):
        """Search finds indexed content."""
        results = search_code("test_search_project", "Hello")
        assert len(results) >= 1

    def test_search_returns_file_paths(self):
        """Search results include file paths."""
        results = search_code("test_search_project", "README")
        if results:
            assert all("file_path" in r for r in results)

    def test_search_respects_limit(self):
        """Search respects limit parameter."""
        results = search_code("test_search_project", "a", limit=2)
        assert len(results) <= 2

    def test_search_empty_query(self):
        """Empty query returns empty results."""
        results = search_code("test_search_project", "")
        assert len(results) == 0

    def test_search_nonexistent_project(self):
        """Search on nonexistent project returns empty."""
        results = search_code("nonexistent_project_xyz", "test")
        assert len(results) == 0


class TestIndexStats:
    """Test index statistics."""

    def test_get_index_stats(self, clean_test_data):
        """Get stats for indexed project."""
        index_repo(
            project_id="test_stats",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )

        stats = get_index_stats("test_stats")
        assert stats is not None
        assert stats.get("total_files", 0) >= 1

    def test_stats_nonexistent_project(self):
        """Stats for nonexistent project returns zeros."""
        stats = get_index_stats("nonexistent_xyz")
        assert stats.get("total_files", 0) == 0


class TestFileFiltering:
    """Test file extension and path filtering."""

    def test_code_extensions_defined(self):
        """CODE_EXTS contains expected extensions."""
        assert ".py" in CODE_EXTS
        assert ".js" in CODE_EXTS
        assert ".ts" in CODE_EXTS
        assert ".go" in CODE_EXTS

    def test_skip_paths_defined(self):
        """SKIP_PATHS contains expected paths."""
        assert "node_modules" in SKIP_PATHS
        assert ".git" in SKIP_PATHS
        assert "__pycache__" in SKIP_PATHS

    def test_binary_files_excluded(self, clean_test_data):
        """Binary files are not indexed."""
        # Index a repo
        index_repo(
            project_id="test_binary",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )

        # Search should not return binary content
        results = search_code("test_binary", "PNG")
        # PNG header shouldn't be in results
        for r in results:
            content = r.get("content", "")
            assert "\x89PNG" not in content


class TestConcurrentIndexing:
    """Test concurrent indexing operations."""

    def test_multiple_repos_same_project(self, clean_test_data):
        """Can index multiple repos in same project."""
        result1 = index_repo(
            project_id="test_concurrent",
            repo_name="repo1",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )
        result2 = index_repo(
            project_id="test_concurrent",
            repo_name="repo2",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )

        assert result1["ok"] == True
        assert result2["ok"] == True

        status = get_index_status("test_concurrent")
        repo_names = [s["repo_name"] for s in status]
        assert "repo1" in repo_names
        assert "repo2" in repo_names

    def test_reindex_clears_old_data(self, clean_test_data):
        """Re-indexing clears old data first."""
        # Index once
        index_repo(
            project_id="test_reindex",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )
        stats1 = get_index_stats("test_reindex")

        # Index again
        index_repo(
            project_id="test_reindex",
            repo_name="hello",
            full_repo="octocat/Hello-World",
            token=GITHUB_TOKEN
        )
        stats2 = get_index_stats("test_reindex")

        # File count should be same (not doubled)
        assert stats1.get("total_files") == stats2.get("total_files")
