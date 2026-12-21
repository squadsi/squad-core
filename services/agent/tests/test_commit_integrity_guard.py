"""2026-10-15 — commit-integrity invariant (Acme spec_8ff6878b, Slice 2).

The executor silently dropped real work: it changed files (files=4) but the
pre-commit hook rejected the commit, so HEAD never advanced. The defer path then
re-read HEAD (the stale PARENT sha) and reported success → empty push → GitHub
422 → the spec was mislabeled no_changes and the customer got nothing.

The guard sits right after `git commit` in claude_runner.run_claude_code,
BEFORE the defer/non-defer split (so both paths are protected): if a staged diff
existed but HEAD did not advance, the commit was rejected/failed → fail LOUDLY
(_err with the commit stderr) instead of shipping an empty branch. A genuine
no-op (nothing staged) is intentionally NOT caught.

py3.9 local can't import claude_runner's full chain, so this is a source-level
assertion (same precedent as the other executor-path tests).
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CR = os.path.join(_AGENT_DIR, "claude_runner.py")


def _src() -> str:
    return open(_CR, encoding="utf-8").read()


def test_guard_exists_and_compares_head_around_commit():
    src = _src()
    # the guard captures HEAD before + after the commit and detects a staged diff
    assert "_head_pre_commit" in src and "_head_post_commit" in src
    assert 'safe_run(\n                ["git", "diff", "--cached", "--quiet"]' in src
    assert "_had_staged" in src
    # fires only when a staged diff existed but HEAD did not advance
    assert "if _had_staged and _head_post_commit and _head_post_commit == _head_pre_commit:" in src


def test_guard_fails_loudly_not_silently():
    src = _src()
    guard = src.split("_had_staged and _head_post_commit", 1)[1][:800]
    # loud structured signal + hard error return (never falls through to defer)
    assert "commit_integrity_fail" in guard
    assert "return _err(" in guard
    # surfaces the real reason (the hook/commit stderr), not a generic message
    assert "_commit_err" in guard


def test_guard_runs_before_the_defer_push_split():
    """The guard must sit before the defer_push_and_pr branch so BOTH the
    deferred (workspace-pool) and legacy push paths are protected — the stale
    HEAD re-read that caused the incident lives in the defer path."""
    src = _src()
    i_guard = src.index("Commit-integrity invariant")
    i_defer = src.index("defer_push_and_pr=True — local commit")
    assert i_guard < i_defer, "integrity guard must precede the defer-path HEAD re-read"


def test_true_noop_is_not_caught():
    """A genuine no-op (nothing staged) must NOT trip the guard — only a
    staged-but-not-committed diff does."""
    src = _src()
    # the condition is gated on _had_staged (staged diff present), so an empty
    # stage (returncode 0 → _had_staged False) skips the failure path
    assert "returncode == 1" in src.split("_had_staged = safe_run", 1)[1][:260]
