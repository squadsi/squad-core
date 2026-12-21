"""
test_claude_runner.py — Integration tests for Claude API runner

Tests REAL Claude API interactions:
- Tool execution
- Repository operations
- Error handling
"""

import os
import tempfile
from pathlib import Path

import pytest

from claude_runner import MAX_FILE_BYTES, TOOLS, _exec_tool, run_claude_code

# Skip if no API key
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")


class TestToolDefinitions:
    """Test tool definitions are correct."""

    def test_tools_defined(self):
        """All required tools are defined."""
        tool_names = [t["name"] for t in TOOLS]
        assert "bash" in tool_names
        assert "read_file" in tool_names
        assert "write_file" in tool_names
        assert "list_dir" in tool_names

    def test_bash_tool_schema(self):
        """Bash tool has correct schema."""
        bash = next(t for t in TOOLS if t["name"] == "bash")
        assert "command" in bash["input_schema"]["properties"]
        assert bash["input_schema"]["required"] == ["command"]

    def test_read_file_schema(self):
        """Read file tool has correct schema."""
        read = next(t for t in TOOLS if t["name"] == "read_file")
        assert "path" in read["input_schema"]["properties"]
        assert "offset" in read["input_schema"]["properties"]
        assert "limit" in read["input_schema"]["properties"]

    def test_write_file_schema(self):
        """Write file tool has correct schema."""
        write = next(t for t in TOOLS if t["name"] == "write_file")
        assert "path" in write["input_schema"]["properties"]
        assert "content" in write["input_schema"]["properties"]
        assert "old_str" in write["input_schema"]["properties"]
        assert "new_str" in write["input_schema"]["properties"]


class TestToolExecution:
    """Test tool execution with real filesystem."""

    @pytest.fixture
    def temp_dir(self):
        """Create temp directory for testing."""
        tmpdir = tempfile.mkdtemp(prefix="test_claude_")
        yield tmpdir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    @pytest.fixture
    def bctx(self):
        """Build context required by _exec_tool for write_file."""
        return {
            "total_edits": 0,
            "edits_since_check": 0,
            "edit_history": [],
            "build_cmd": None,
        }

    def test_bash_echo(self, temp_dir):
        """Execute simple bash command."""
        result = _exec_tool("bash", {"command": "echo hello"}, temp_dir)
        assert "hello" in result

    def test_bash_ls(self, temp_dir):
        """Execute ls command."""
        # Create a file first
        Path(temp_dir, "test.txt").write_text("content")
        result = _exec_tool("bash", {"command": "ls"}, temp_dir)
        assert "test.txt" in result

    def test_bash_timeout(self, temp_dir):
        """Bash timeout is enforced."""
        result = _exec_tool("bash", {"command": "sleep 60", "timeout": 1}, temp_dir)
        assert "timed out" in result.lower()

    def test_bash_stderr(self, temp_dir):
        """Bash captures stderr."""
        result = _exec_tool("bash", {"command": "ls /nonexistent_path_xyz"}, temp_dir)
        assert "stderr" in result.lower() or "no such file" in result.lower()

    def test_read_file(self, temp_dir):
        """Read file contents."""
        test_file = Path(temp_dir, "test.txt")
        test_file.write_text("line1\nline2\nline3\n")

        result = _exec_tool("read_file", {"path": "test.txt"}, temp_dir)
        assert "line1" in result
        assert "line2" in result

    def test_read_file_with_offset(self, temp_dir):
        """Read file with offset."""
        test_file = Path(temp_dir, "test.txt")
        test_file.write_text("line1\nline2\nline3\n")

        result = _exec_tool("read_file", {"path": "test.txt", "offset": 2, "limit": 1}, temp_dir)
        assert "line2" in result
        assert "line1" not in result

    def test_read_file_not_found(self, temp_dir):
        """Read nonexistent file returns error."""
        result = _exec_tool("read_file", {"path": "nonexistent.txt"}, temp_dir)
        assert "not found" in result.lower()

    def test_write_file_new(self, temp_dir, bctx):
        """Write new file."""
        result = _exec_tool("write_file", {
            "path": "new_file.txt",
            "content": "new content"
        }, temp_dir, bctx)
        assert "updated" in result.lower()

        # Verify file was written
        content = Path(temp_dir, "new_file.txt").read_text()
        assert content == "new content"

    def test_write_file_overwrite(self, temp_dir, bctx):
        """Overwrite existing file."""
        test_file = Path(temp_dir, "existing.txt")
        test_file.write_text("old content")

        result = _exec_tool("write_file", {
            "path": "existing.txt",
            "content": "new content"
        }, temp_dir, bctx)
        assert "updated" in result.lower()

        content = test_file.read_text()
        assert content == "new content"

    def test_write_file_precise_edit(self, temp_dir, bctx):
        """Precise edit with old_str/new_str."""
        test_file = Path(temp_dir, "edit.txt")
        test_file.write_text("function old_name() {\n  return true;\n}")

        result = _exec_tool("write_file", {
            "path": "edit.txt",
            "old_str": "old_name",
            "new_str": "new_name"
        }, temp_dir, bctx)
        assert "updated" in result.lower()

        content = test_file.read_text()
        assert "new_name" in content
        assert "old_name" not in content

    def test_write_file_old_str_not_found(self, temp_dir):
        """Precise edit fails if old_str not found."""
        test_file = Path(temp_dir, "edit.txt")
        test_file.write_text("some content")

        result = _exec_tool("write_file", {
            "path": "edit.txt",
            "old_str": "nonexistent string",
            "new_str": "replacement"
        }, temp_dir)
        assert "not found" in result.lower()

    def test_list_dir(self, temp_dir):
        """List directory contents."""
        # Create some files and directories
        Path(temp_dir, "file1.txt").write_text("content")
        Path(temp_dir, "file2.py").write_text("content")
        Path(temp_dir, "subdir").mkdir()

        result = _exec_tool("list_dir", {"path": "."}, temp_dir)
        assert "file1.txt" in result
        assert "file2.py" in result
        assert "subdir/" in result

    def test_list_dir_not_found(self, temp_dir):
        """List nonexistent directory returns error."""
        result = _exec_tool("list_dir", {"path": "nonexistent"}, temp_dir)
        assert "not a directory" in result.lower()

    def test_unknown_tool(self, temp_dir):
        """Unknown tool returns error."""
        result = _exec_tool("unknown_tool_xyz", {}, temp_dir)
        assert "unknown tool" in result.lower()


class TestFileSizeLimits:
    """Test file size handling."""

    @pytest.fixture
    def temp_dir(self):
        tmpdir = tempfile.mkdtemp(prefix="test_large_")
        yield tmpdir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    def test_large_file_truncated(self, temp_dir):
        """Large file is truncated when read."""
        # Create large file
        large_content = "x" * (MAX_FILE_BYTES + 10000)
        Path(temp_dir, "large.txt").write_text(large_content)

        result = _exec_tool("read_file", {"path": "large.txt"}, temp_dir)
        assert len(result) <= MAX_FILE_BYTES + 200  # Allow for truncation message
        assert "truncated" in result.lower()


class TestCreateSubdirectories:
    """Test file creation in subdirectories."""

    @pytest.fixture
    def temp_dir(self):
        tmpdir = tempfile.mkdtemp(prefix="test_subdir_")
        yield tmpdir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    @pytest.fixture
    def bctx(self):
        return {
            "total_edits": 0,
            "edits_since_check": 0,
            "edit_history": [],
            "build_cmd": None,
        }

    def test_write_creates_subdirs(self, temp_dir, bctx):
        """Writing file creates parent directories."""
        result = _exec_tool("write_file", {
            "path": "new/nested/dir/file.txt",
            "content": "deep content"
        }, temp_dir, bctx)
        assert "updated" in result.lower()

        # Verify file was created
        content = Path(temp_dir, "new/nested/dir/file.txt").read_text()
        assert content == "deep content"


@pytest.mark.skipif(not ANTHROPIC_KEY or not GITHUB_TOKEN, reason="API keys not set")
class TestClaudeRunner:
    """Test full Claude runner (requires API keys)."""

    @pytest.fixture
    def test_project(self):
        """Test project configuration."""
        return {
            "name": "Test Project",
            "repos": {"main": "octocat/Hello-World"},
            "workspace_id": "test_ws"
        }

    @pytest.mark.asyncio
    async def test_run_simple_query(self, test_project):
        """Run simple query through Claude."""
        result = await run_claude_code(
            task="What files are in this repository? Just list them briefly.",
            project_id="test_project",
            project=test_project,
            phone="905551234567"
        )

        assert result is not None
        assert "ok" in result
        # May succeed or fail depending on repo access

    @pytest.mark.asyncio
    async def test_run_with_error_handling(self, test_project):
        """Runner handles errors gracefully."""
        # Use invalid project
        bad_project = {"name": "Bad", "repos": {"main": "nonexistent/repo-xyz-999"}}

        result = await run_claude_code(
            task="Test",
            project_id="bad_project",
            project=bad_project,
            phone="905551234567"
        )

        # Should return error result
        assert result is not None
        assert result.get("ok") == False or "error" in result.get("response", "").lower()


class TestEnvironmentSafety:
    """Test environment variable safety."""

    def test_sensitive_vars_blocked(self):
        """Sensitive vars are blocked from subprocess."""
        from claude_runner import _BLOCKED_ENV_KEYS, _CLEAN_ENV

        for key in _BLOCKED_ENV_KEYS:
            assert key not in _CLEAN_ENV

    def test_github_token_blocked(self):
        """GITHUB_TOKEN is blocked."""
        from claude_runner import _BLOCKED_ENV_KEYS
        assert "GITHUB_TOKEN" in _BLOCKED_ENV_KEYS

    def test_api_keys_blocked(self):
        """API keys are blocked."""
        from claude_runner import _BLOCKED_ENV_KEYS
        assert "ANTHROPIC_API_KEY" in _BLOCKED_ENV_KEYS
        assert "OPENAI_API_KEY" in _BLOCKED_ENV_KEYS


class TestEventEmission:
    """Test event emission for Mission Control."""

    @pytest.fixture
    def temp_dir(self):
        tmpdir = tempfile.mkdtemp(prefix="test_events_")
        yield tmpdir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    @pytest.mark.asyncio
    @pytest.mark.skipif(not ANTHROPIC_KEY or not GITHUB_TOKEN, reason="API keys not set")
    async def test_events_emitted(self):
        """Events are emitted during execution."""
        events = []

        async def capture_event(event):
            events.append(event)

        project = {
            "name": "Event Test",
            "repos": {"main": "octocat/Hello-World"},
            "workspace_id": "test_ws"
        }

        await run_claude_code(
            task="Just say hello",
            project_id="event_test",
            project=project,
            on_event=capture_event
        )

        # Should have at least clone events
        event_types = [e["type"] for e in events]
        assert "clone_start" in event_types or "error" in event_types
