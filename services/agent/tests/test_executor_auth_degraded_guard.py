"""Regression tests for the auth-degraded executor guard.

Protects against the 2026-06-07 Acme payment-spec class of failure:
GitHub installation token went stale mid-milestone, every `read_file`
returned the auth-error string, the executor LLM treated those as
normal tool results and wrote a new file based on its prior priors —
customer received a PR with garbage code.

The guard's invariant: within a single `build_local_tools` instance,
if any read tool catches PullAuthError / CloneFailedPermanently /
AppTokenUnavailable for repo X, every subsequent write tool against
repo X MUST raise ExecutorAuthDegraded. The milestone aborts cleanly
instead of committing half-edits.
"""
from __future__ import annotations

from unittest import mock

import pytest

from workspace.local_repo import (
    AppTokenUnavailable,
    CloneFailedPermanently,
    ExecutorAuthDegraded,
    PullAuthError,
)


def _build_tools_with_mock_mgr(mock_mgr):
    """Build the V2 local tools with a mocked LocalRepoManager.

    Returns `(tools_by_name, _auth_degraded_repos_inspector)`. The
    inspector lets tests peek into the closure's set without depending
    on the function's internal name.
    """
    from v2.tools import local_tools as lt

    with mock.patch.object(lt, "get_manager", return_value=mock_mgr):
        all_tools = lt.build_local_tools(
            project_id="proj_test",
            repos={"v1": "Owner/v1"},
            github_token="",
            tenant_id="tenant_test",
        )
    return {getattr(t, "name", ""): t for t in all_tools}


def _read(tool, **kwargs):
    """LangChain tools use `.invoke` or `.run`. Try both for compat."""
    if hasattr(tool, "invoke"):
        return tool.invoke(kwargs)
    return tool.run(kwargs)


def test_read_classifies_pull_auth_error_and_marks_repo_degraded():
    """When read_file catches PullAuthError, it returns the
    AUTH_ERROR_DO_NOT_PROCEED marker string AND records the repo
    in the auth-degraded set so subsequent writes fail loudly."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="remote: Invalid username or token",
    )

    tools = _build_tools_with_mock_mgr(mock_mgr)
    result = _read(tools["read_file"], file_path="src/main.py", repo="v1")
    assert isinstance(result, str)
    assert result.startswith("AUTH_ERROR_DO_NOT_PROCEED:"), (
        f"Read tool returned plain error string {result!r} — pre-fix "
        f"this would NOT trigger the executor's classification and "
        f"the LLM would treat it as a normal read result. The marker "
        f"prefix is required for executor.py's message-scan fallback."
    )
    assert "PullAuthError" in result


def test_write_after_failed_read_raises_executor_auth_degraded():
    """The core invariant: read auth-failed → next write raises."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="remote: Invalid username or token",
    )
    # The write would succeed on the mgr side if reached. The guard
    # MUST raise BEFORE mgr.write_file is called.
    mock_mgr.write_file.return_value = None

    tools = _build_tools_with_mock_mgr(mock_mgr)

    # First: read fails. Repo gets marked degraded.
    _read(tools["read_file"], file_path="src/main.py", repo="v1")
    # Second: write must raise — not return an error string.
    with pytest.raises(ExecutorAuthDegraded) as exc_info:
        _read(tools["write_file"], file_path="src/main.py", content="garbage", repo="v1")
    assert exc_info.value.repo_alias == "v1"
    assert exc_info.value.project_id == "proj_test"
    assert "PullAuthError" in exc_info.value.prior_failure
    # The guard must fire BEFORE mgr.write_file is called.
    assert mock_mgr.write_file.call_count == 0, (
        "Guard fired AFTER mgr.write_file ran — that means the bad "
        "write hit disk before being caught. Pre-fix this is exactly "
        "the failure: the executor would write garbage based on cached "
        "LLM priors. Guard MUST short-circuit before mgr.* is called."
    )


def test_write_after_failed_search_raises_executor_auth_degraded():
    """search_codebase auth failure also marks repo degraded."""
    mock_mgr = mock.MagicMock()
    mock_mgr.search_files.side_effect = AppTokenUnavailable(
        project_id="proj_test",
        repo_alias="v1",
        tenant_id="tenant_test",
    )
    mock_mgr.edit_file.return_value = None

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["search_codebase"], query="foo", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["edit_file"],
              file_path="src/main.py",
              old_text="x",
              new_text="y",
              repo="v1")
    assert mock_mgr.edit_file.call_count == 0


def test_write_after_failed_list_directory_raises():
    """list_directory auth failure also marks repo degraded."""
    mock_mgr = mock.MagicMock()
    mock_mgr.list_dir.side_effect = CloneFailedPermanently(
        project_id="proj_test",
        repo_alias="v1",
        message="git clone returned exit 128",
    )
    mock_mgr.write_file.return_value = None

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["list_directory"], path="src", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["write_file"], file_path="src/new.py", content="x", repo="v1")


def test_write_after_failed_find_files_raises():
    """find_files auth failure also marks repo degraded."""
    mock_mgr = mock.MagicMock()
    mock_mgr.ensure_repo.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="remote: Invalid username or token",
    )
    mock_mgr.write_file.return_value = None

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["find_files"], pattern="*.py", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["write_file"], file_path="src/new.py", content="x", repo="v1")


def test_commit_changes_blocked_when_repo_degraded():
    """commit_changes is local-only (no network) but committing garbage
    is the failure mode. Guard must still fire."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="auth fail",
    )
    mock_mgr.commit.return_value = "abc1234"

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["read_file"], file_path="src/main.py", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["commit_changes"], message="fix", repo="v1")
    assert mock_mgr.commit.call_count == 0


def test_push_changes_blocked_when_repo_degraded():
    """push_changes IS the most critical — pushing garbage to GitHub
    is exactly the customer-visible failure."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="auth fail",
    )
    mock_mgr.push.return_value = True

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["read_file"], file_path="src/main.py", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["push_changes"], repo="v1")
    assert mock_mgr.push.call_count == 0


def test_create_branch_blocked_when_repo_degraded():
    """create_branch needs a valid local clone — blocked too."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="auth fail",
    )
    mock_mgr.create_branch.return_value = True

    tools = _build_tools_with_mock_mgr(mock_mgr)
    _read(tools["read_file"], file_path="src/main.py", repo="v1")
    with pytest.raises(ExecutorAuthDegraded):
        _read(tools["create_branch"], branch_name="feat/x", repo="v1")
    assert mock_mgr.create_branch.call_count == 0


def test_write_on_clean_repo_still_works():
    """Belt-and-braces: when no reads have auth-failed, writes proceed
    normally. We didn't accidentally block ALL writes."""
    mock_mgr = mock.MagicMock()
    mock_mgr.read_file.return_value = "1 | hello\n2 | world"
    mock_mgr.write_file.return_value = None

    tools = _build_tools_with_mock_mgr(mock_mgr)
    # Clean read.
    _read(tools["read_file"], file_path="src/main.py", repo="v1")
    # Write proceeds.
    result = _read(tools["write_file"],
                   file_path="src/main.py",
                   content="new content",
                   repo="v1")
    assert mock_mgr.write_file.call_count == 1
    assert "Wrote" in str(result) or "✅" in str(result)


def test_write_blocked_even_without_prior_read_if_write_itself_auth_fails():
    """Edge case: an LLM that skips reads and goes straight to write
    (which itself triggers auth failure, e.g. write tries to fetch
    base branch). The write must still raise ExecutorAuthDegraded —
    NOT silently fail and let the milestone continue with no diff."""
    mock_mgr = mock.MagicMock()
    mock_mgr.write_file.side_effect = PullAuthError(
        project_id="proj_test",
        repo_alias="v1",
        message="auth fail at write",
    )

    tools = _build_tools_with_mock_mgr(mock_mgr)
    with pytest.raises(ExecutorAuthDegraded) as exc_info:
        _read(tools["write_file"],
              file_path="src/main.py",
              content="x",
              repo="v1")
    assert exc_info.value.repo_alias == "v1"
    assert "PullAuthError" in exc_info.value.prior_failure
