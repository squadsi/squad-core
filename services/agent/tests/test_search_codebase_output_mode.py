"""test_search_codebase_output_mode — output_mode reducer over fixed match list.

Pure unit test. The underlying engine (workspace.local_repo.search_files,
which shells out to grep) is patched to return a fixed list of matches;
we then exercise the three output_mode branches in the v2 search_codebase
tool: "content" (legacy default), "files_with_matches", "count".

These tests guard the LLM-facing contract: backward-compat for callers
that don't pass output_mode, and shape invariants for the two new modes
(deduplication, counts, ordering). They also pin the validation error
for an unknown mode so the model gets a loud signal instead of a silent
fallback.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

# Import ONCE at module load. Patching v2.tools.local_tools.get_manager
# after a sys.modules.pop + re-import doesn't stick — the re-import
# rebinds the module's `get_manager` attribute from the (unpatched)
# original. Importing here, then patching the module's attribute lookups
# at call time, gives us a stable target.
from v2.tools import local_tools as _local_tools_module


def _fake_manager_factory(matches):
    """Return a get_manager stand-in whose .search_files() yields `matches`."""

    def _fake_get_manager(*_args, **_kwargs):
        return SimpleNamespace(
            search_files=lambda _repo, _query, _glob: list(matches),
            read_file=lambda *_a, **_k: "",
            list_dir=lambda *_a, **_k: [],
        )

    return _fake_get_manager


def _build_search_tool(matches):
    """Build search_codebase with a mocked engine, returning just that tool."""
    # Patch the module-level `get_manager` reference the closure looks up
    # AT CALL TIME (not at import time, since the closure dereferences
    # module globals lazily). Same for the github-token resolver.
    with patch.object(
        _local_tools_module,
        "get_manager",
        side_effect=_fake_manager_factory(matches),
    ), patch.object(
        _local_tools_module,
        "_get_token",
        return_value="dummy",
    ):
        tools = _local_tools_module.build_local_tools(
            project_id="proj_test",
            repos={"main": "owner/repo"},
            github_token="dummy",
            tenant_id="tenant_test",
        )
    # Tools come back as LangChain @tool-decorated callables; resolve by name.
    return {t.name: t for t in tools}["search_codebase"]


@pytest.fixture
def search_tool():
    return _build_search_tool([
        {"file": "src/a.py", "line": 10, "content": "import User"},
        {"file": "src/b.py", "line": 22, "content": "import User"},
        {"file": "src/b.py", "line": 45, "content": "User.get_by_id"},
        {"file": "src/c.py", "line":  3, "content": "from .models import User"},
    ])


def _invoke(tool, **kwargs):
    """Call a langchain tool with kwargs in a way that works across versions."""
    # @tool exposes .invoke({...}) in modern LangChain.
    return tool.invoke({"query": "User", **kwargs})


def test_default_output_mode_is_content(search_tool):
    """No output_mode arg ⇒ legacy content-mode output (line previews)."""
    out = _invoke(search_tool)
    assert "Found 4 matches" in out
    assert "src/a.py:10" in out
    assert "src/b.py:45" in out
    assert "import User" in out


def test_output_mode_files_with_matches_dedupes(search_tool):
    """files_with_matches collapses b.py's two hits to one entry."""
    out = _invoke(search_tool, output_mode="files_with_matches")
    assert "Files matching 'User'" in out
    # Three distinct files, b.py listed once not twice.
    files = [line for line in out.splitlines() if line.startswith("src/")]
    assert files == ["src/a.py", "src/b.py", "src/c.py"]
    # No content lines leaked through.
    assert "import User" not in out


def test_output_mode_count_aggregates_per_file(search_tool):
    """count returns file:N rows ordered by descending count then path."""
    out = _invoke(search_tool, output_mode="count")
    assert "4 matches across 3 files" in out
    # b.py has 2 hits → first row. a.py and c.py both have 1 → alphabetic.
    rows = [
        line for line in out.splitlines() if ":" in line and line.startswith("src/")
    ]
    assert rows == ["src/b.py:2", "src/a.py:1", "src/c.py:1"]


def test_invalid_output_mode_returns_loud_error(search_tool):
    """Unknown mode must fail loudly so the model corrects, not silently
    fall back to content (which would mislead downstream reasoning)."""
    out = _invoke(search_tool, output_mode="json")
    assert out.startswith("Error: invalid output_mode")
    assert "content" in out and "files_with_matches" in out and "count" in out


def test_no_matches_short_circuits_before_mode():
    """An empty result set returns the same 'No matches' message regardless
    of mode — the mode-specific reducers must not run on empty input."""
    # Stub the index fallback to return [] so the empty path is exercised
    # (without this, search_codebase would fall through to the indexer
    # and could return real results, defeating the test).
    with patch("indexer.search.search_indexed_code", return_value=[], create=True):
        empty_tool = _build_search_tool([])
        for mode in ("content", "files_with_matches", "count"):
            out = empty_tool.invoke({"query": "Nothing", "output_mode": mode})
            assert "No matches found" in out, mode
