"""
test_claude_md_no_leak.py — regression guard for the 2026-08-04 CLAUDE.md leak.

Squad materialises the internal project constitution as `CLAUDE.md` in the
executor's checkout so the Claude Code CLI reads it as project context. It
must NEVER end up in the customer commit/PR. The original guard
(`git update-index --assume-unchanged`) only works for TRACKED files, so a
freshly-written UNTRACKED CLAUDE.md silently leaked via the model's
`git add -A` (Example-Academy/newpanel #28/#29). The fix uses
`.git/info/exclude` (`_git_local_exclude`), which DOES block untracked files.
"""
from __future__ import annotations

import subprocess

from claude_runner import _git_local_exclude


def _git(cwd: str, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout


def _init_repo(path: str) -> None:
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t.co")
    _git(path, "config", "user.name", "t")
    (open(f"{path}/app.txt", "w")).write("real code\n")
    _git(path, "add", "app.txt")
    _git(path, "commit", "-qm", "init")


def test_untracked_claude_md_not_staged_by_add_all(tmp_path):
    """The leak path: materialise an untracked CLAUDE.md, then `git add -A`.
    After `_git_local_exclude`, it must NOT be staged — but MUST stay on disk
    so the executor can still read it."""
    repo = str(tmp_path)
    _init_repo(repo)
    (tmp_path / "CLAUDE.md").write_text("INTERNAL CONSTITUTION — do not leak\n")

    _git_local_exclude(repo, "CLAUDE.md")
    _git(repo, "add", "-A")

    staged = _git(repo, "diff", "--cached", "--name-only")
    assert "CLAUDE.md" not in staged.split(), (
        f"CLAUDE.md leaked into the index: {staged!r}"
    )
    assert (tmp_path / "CLAUDE.md").exists(), "context file must remain on disk"


def test_real_code_changes_still_commit(tmp_path):
    """The exclude must be surgical — genuine edits still stage/commit."""
    repo = str(tmp_path)
    _init_repo(repo)
    (tmp_path / "CLAUDE.md").write_text("internal\n")
    (tmp_path / "feature.py").write_text("print('shipped')\n")

    _git_local_exclude(repo, "CLAUDE.md")
    _git(repo, "add", "-A")

    staged = _git(repo, "diff", "--cached", "--name-only").split()
    assert "feature.py" in staged
    assert "CLAUDE.md" not in staged


def test_idempotent(tmp_path):
    """Calling twice must not duplicate the exclude entry or raise."""
    repo = str(tmp_path)
    _init_repo(repo)
    _git_local_exclude(repo, "CLAUDE.md")
    _git_local_exclude(repo, "CLAUDE.md")
    excl = (tmp_path / ".git" / "info" / "exclude").read_text()
    assert excl.split().count("CLAUDE.md") == 1


def test_never_raises_on_non_git_dir(tmp_path):
    """A non-git path must be a silent no-op, never an exception."""
    _git_local_exclude(str(tmp_path), "CLAUDE.md")  # no .git/ — must not raise
