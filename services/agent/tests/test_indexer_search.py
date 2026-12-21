"""
test_indexer_search.py — Tests for indexer/search.py

Coverage:
  1. search() — BM25 keyword search (mocked db)
  2. _to_tsquery() — query sanitization
  3. _is_indexed() — index existence check
  4. search_formatted() — formatted results
  5. get_file_from_index() — file retrieval
  6. hybrid_search() — BM25 + semantic (mocked)
  7. search_indexed_code() — line-level search
  8. SNIPPET_SIZE constant
  9. Edge cases

Tests that require real PostgreSQL FTS are marked @pytest.mark.integration.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _make_cursor_ctx(mock_cursor):
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_cursor)
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _search_rows():
    """Simulated rows returned from PostgreSQL FTS query."""
    rows = [
        {"file_path": "src/auth.py", "snippet": "def authenticate(user, password)", "score": 0.85},
        {"file_path": "src/api.py", "snippet": "user = authenticate(request.user)", "score": 0.45},
    ]
    result = []
    for r in rows:
        m = MagicMock()
        m.__getitem__ = lambda s, k, row=r: row[k]
        result.append(m)
    return result


# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def patch_db():
    with patch("indexer.search._db") as mock_db:
        mock_cursor = MagicMock()
        mock_db.get_cursor.return_value = _make_cursor_ctx(mock_cursor)
        mock_cursor.fetchall.return_value = []
        mock_cursor.fetchone.return_value = None
        yield mock_db, mock_cursor


# ─────────────────────────────────────────────
# 1. search() — BM25 Keyword Search
# ─────────────────────────────────────────────

class TestSearch:
    def test_returns_list(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search
        results = search("proj_test", "authenticate")
        assert isinstance(results, list)

    def test_finds_matching_files(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = _search_rows()
        from indexer.search import search
        results = search("proj_test", "authenticate")
        assert len(results) == 2
        assert results[0]["file_path"] == "src/auth.py"

    def test_returns_snippets(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = _search_rows()
        from indexer.search import search
        results = search("proj_test", "authenticate")
        for r in results:
            assert "snippet" in r
            assert isinstance(r["snippet"], str)

    def test_returns_scores(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = _search_rows()
        from indexer.search import search
        results = search("proj_test", "authenticate")
        for r in results:
            assert "score" in r
            assert isinstance(r["score"], float)

    def test_respects_limit(self, patch_db):
        mock_db, mock_cursor = patch_db
        from indexer.search import search
        search("proj_test", "function", limit=2)
        sql = mock_cursor.execute.call_args[0][0]
        assert "LIMIT" in sql

    def test_filters_by_repo(self, patch_db):
        mock_db, mock_cursor = patch_db
        from indexer.search import search
        search("proj_test", "function", repo_name="frontend")
        sql = mock_cursor.execute.call_args[0][0]
        assert "repo_name" in sql

    def test_no_results_returns_empty(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search
        results = search("proj_test", "xyznonexistent123")
        assert results == []

    def test_handles_db_exception(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.execute.side_effect = Exception("connection error")
        from indexer.search import search
        results = search("proj_test", "test")
        assert results == []


# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# 3. _is_indexed() — Index Existence Check
# ─────────────────────────────────────────────

class TestIsIndexed:
    def test_indexed_project_returns_true(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchone.return_value = {"cnt": 1}
        from indexer.search import _is_indexed
        assert _is_indexed("proj_test") is True

    def test_non_indexed_project_returns_false(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchone.return_value = {"cnt": 0}
        from indexer.search import _is_indexed
        assert _is_indexed("nonexistent") is False

    def test_handles_db_error(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.execute.side_effect = Exception("connection error")
        from indexer.search import _is_indexed
        assert _is_indexed("proj_test") is False


# ─────────────────────────────────────────────
# 4. search_formatted() — Formatted Results
# ─────────────────────────────────────────────

class TestSearchFormatted:
    def test_returns_string(self, patch_db):
        from indexer.search import search_formatted
        with patch("indexer.search.hybrid_search", return_value=[
            {"file_path": "src/auth.py", "snippet": "authenticate", "score": 0.85}
        ]):
            result = search_formatted("proj_test", "authenticate")
        assert isinstance(result, str)

    def test_includes_query(self, patch_db):
        from indexer.search import search_formatted
        with patch("indexer.search.hybrid_search", return_value=[
            {"file_path": "src/auth.py", "snippet": "authenticate", "score": 0.85}
        ]):
            result = search_formatted("proj_test", "authenticate")
        assert "authenticate" in result

    def test_includes_file_paths(self, patch_db):
        from indexer.search import search_formatted
        with patch("indexer.search.hybrid_search", return_value=[
            {"file_path": "src/auth.py", "snippet": "def authenticate()", "score": 0.85}
        ]):
            result = search_formatted("proj_test", "authenticate")
        assert "auth.py" in result

    def test_not_indexed_message(self, patch_db):
        from indexer.search import search_formatted
        with patch("indexer.search.hybrid_search", return_value=[]):
            with patch("indexer.search._is_indexed", return_value=False):
                result = search_formatted("nonexistent_project", "test")
        assert "not indexed" in result.lower()

    def test_no_results_message(self, patch_db):
        from indexer.search import search_formatted
        with patch("indexer.search.hybrid_search", return_value=[]):
            with patch("indexer.search._is_indexed", return_value=True):
                result = search_formatted("proj_test", "xyznonexistent123")
        assert "no results" in result.lower()


# ─────────────────────────────────────────────
# 5. get_file_from_index() — File Retrieval
# ─────────────────────────────────────────────

class TestGetFileFromIndex:
    def test_returns_file_content(self, patch_db):
        mock_db, mock_cursor = patch_db
        row = {"file_path": "src/auth.py", "content": "def authenticate(user, password):\n    pass"}
        mock_row = MagicMock()
        mock_row.__getitem__ = lambda s, k: row[k]
        mock_cursor.fetchall.return_value = [mock_row]
        from indexer.search import get_file_from_index
        content = get_file_from_index("proj_test", "src/auth.py")
        assert content is not None
        assert "authenticate" in content

    def test_nonexistent_file_returns_none(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import get_file_from_index
        content = get_file_from_index("proj_test", "nonexistent.py")
        assert content is None

    def test_handles_db_error(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.execute.side_effect = Exception("error")
        from indexer.search import get_file_from_index
        content = get_file_from_index("proj_test", "auth.py")
        assert content is None


# ─────────────────────────────────────────────
# 6. search_indexed_code() — Line-Level Search
# ─────────────────────────────────────────────

class TestSearchIndexedCode:
    def test_returns_line_level_results(self, patch_db):
        mock_db, mock_cursor = patch_db
        row = {"file_path": "src/auth.py", "content": "line1\ndef authenticate(user):\nline3"}
        mock_row = MagicMock()
        mock_row.__getitem__ = lambda s, k: row[k]
        mock_cursor.fetchall.return_value = [mock_row]
        from indexer.search import search_indexed_code
        results = search_indexed_code("proj_test", "backend", "authenticate")
        assert len(results) >= 1
        assert results[0]["file"] == "src/auth.py"
        assert "authenticate" in results[0]["content"]

    def test_no_match_returns_empty(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search_indexed_code
        results = search_indexed_code("proj_test", "backend", "nonexistent")
        assert results == []


# ─────────────────────────────────────────────
# 7. hybrid_search() — BM25 + Semantic (Mocked)
# ─────────────────────────────────────────────

class TestHybridSearch:
    def test_falls_back_to_bm25_without_vectors(self, patch_db):
        from indexer.search import hybrid_search
        bm25_results = [{"file_path": "src/auth.py", "snippet": "auth", "score": 0.8}]
        with patch("indexer.search.search", return_value=bm25_results):
            with patch("indexer.vectors.has_vectors", return_value=False):
                results = hybrid_search("proj_test", "authenticate")
        assert results == bm25_results

    def test_returns_list(self, patch_db):
        from indexer.search import hybrid_search
        with patch("indexer.search.search", return_value=[]):
            with patch("indexer.vectors.has_vectors", return_value=False):
                results = hybrid_search("proj_test", "authenticate")
        assert isinstance(results, list)


# ─────────────────────────────────────────────
# 8. SNIPPET_SIZE
# ─────────────────────────────────────────────

class TestSnippetSize:
    def test_snippet_size_defined(self):
        from indexer.search import SNIPPET_SIZE
        assert SNIPPET_SIZE == 40


# ─────────────────────────────────────────────
# 9. Edge Cases
# ─────────────────────────────────────────────

class TestEdgeCases:
    def test_empty_query(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search
        results = search("proj_test", "")
        assert isinstance(results, list)

    def test_special_chars_query(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search
        results = search("proj_test", "!@#$%^&*()")
        assert isinstance(results, list)

    def test_unicode_query(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from indexer.search import search
        results = search("proj_test", "")
        assert isinstance(results, list)


# ─────────────────────────────────────────────
# 10. Integration tests (require real PostgreSQL)
# ─────────────────────────────────────────────

@pytest.mark.integration
class TestSearchIntegration:
    """These tests require a real PostgreSQL database with FTS configured.
    They validate actual full-text search ranking and scoring behavior."""

    @pytest.fixture(autouse=True)
    def skip_without_db(self):
        pytest.skip("Requires PostgreSQL with FTS — run with: pytest -m integration")

    def test_exact_match_ranks_higher(self):
        from indexer.search import search
        results = search("proj_test", "authenticate")
        if len(results) >= 2:
            assert results[0]["score"] >= results[1]["score"]

    def test_fts_scoring_is_float(self):
        from indexer.search import search
        results = search("proj_test", "authenticate")
        for r in results:
            assert isinstance(r["score"], float)
