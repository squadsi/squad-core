"""2026-10-16 — destructive-git guard (mattpocock/skills guardrail adoption).

A force-push or `git stash drop/clear` can permanently destroy pushed/stashed work.
SquadCode already says "NEVER force-push" in several docstrings; this centralizes it at
`safe_run`, the one chokepoint every git subprocess flows through. `reset --hard` /
`clean -fdx` are deliberately NOT blocked (load-bearing for workspace-pool reuse,
failure-isolation rollback, customer-repo sync).

safe_subprocess is stdlib-only, so this runs on local py3.9 (no v2 chain) — the block
path returns BEFORE spawning any process, so asserting on a force-push is side-effect-free.
"""
from __future__ import annotations

from workspace.safe_subprocess import _git_destructive_reason, safe_run


def test_detects_force_push_all_forms():
    assert _git_destructive_reason(["git", "push", "-u", "origin", "br", "--force"])
    assert _git_destructive_reason(["git", "push", "-f", "origin", "br"])
    assert _git_destructive_reason(["git", "push", "origin", "br", "--force-with-lease"])
    assert _git_destructive_reason(["git", "push", "origin", "br", "--force-with-lease=br:sha"])
    # robust to `git -C <path>` prefix (the value is not mistaken for the subcommand)
    assert _git_destructive_reason(["git", "-C", "/tmp/repo", "push", "origin", "br", "--force"])
    # absolute git path
    assert _git_destructive_reason(["/usr/bin/git", "push", "--force", "origin", "br"])


def test_detects_destructive_push_variants():
    # --mirror / --delete / -d / +refspec are force-by-another-name (fable follow-up)
    assert _git_destructive_reason(["git", "push", "--mirror", "origin"])
    assert _git_destructive_reason(["git", "push", "origin", "--delete", "br"])
    assert _git_destructive_reason(["git", "push", "-d", "origin", "br"])
    assert _git_destructive_reason(["git", "push", "origin", "+br"])
    assert _git_destructive_reason(["git", "push", "origin", "+refs/heads/main:refs/heads/main"])


def test_detects_stash_drop_clear():
    assert _git_destructive_reason(["git", "stash", "drop"])
    assert _git_destructive_reason(["git", "stash", "clear"])


def test_allows_load_bearing_and_benign_git():
    # the ops that are load-bearing for sync / isolation / build cleanup — never blocked
    assert _git_destructive_reason(["git", "push", "origin", "br"]) == ""        # normal push
    assert _git_destructive_reason(["git", "reset", "--hard", "origin/main"]) == ""
    assert _git_destructive_reason(["git", "clean", "-fdx"]) == ""
    assert _git_destructive_reason(["git", "stash", "--include-untracked"]) == ""
    assert _git_destructive_reason(["git", "stash", "pop"]) == ""
    assert _git_destructive_reason(["git", "-C", "/tmp/r", "diff", "--name-only"]) == ""
    assert _git_destructive_reason(["git", "revert", "--no-edit", "deadbeef"]) == ""
    # a FETCH refspec with '+' is normal and safe — only a PUSH '+refspec' is force
    assert _git_destructive_reason(["git", "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*"]) == ""


def test_ignores_non_git_and_malformed():
    assert _git_destructive_reason(["echo", "--force"]) == ""   # not git
    assert _git_destructive_reason(["rm", "-f", "x"]) == ""
    assert _git_destructive_reason("git push --force") == ""    # shell string left alone
    assert _git_destructive_reason(["git"]) == ""               # too short
    assert _git_destructive_reason([]) == ""


def test_safe_run_blocks_force_push_without_spawning(monkeypatch):
    # the guard returns BEFORE Popen, so no git process runs and no cwd is touched
    r = safe_run(["git", "push", "origin", "br", "--force"])
    assert r.ok is False
    assert "destructive_git_blocked" in r.error
    assert "push" in r.stderr.lower()
    assert r.duration_seconds == 0.0  # never spawned


def test_safe_run_blocks_stash_drop(monkeypatch):
    r = safe_run(["git", "stash", "drop"])
    assert r.ok is False and "destructive_git_blocked" in r.error


def test_allow_force_push_escape_hatch_skips_guard(monkeypatch):
    # with the escape hatch, the guard is skipped — prove via a stubbed Popen so no real
    # git runs (allow_force_push proceeds to spawn; we must not actually force-push).
    import workspace.safe_subprocess as ss

    class _FakePopen:
        def __init__(self, *a, **k):
            self.pid = 424242
            self.stdout = _Empty()
            self.stderr = _Empty()
            self.stdin = None
            self.returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    class _Empty:
        def read1(self, _n):
            return b""

        def read(self, _n):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(ss.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(ss.os, "getpgid", lambda _pid: 424242)
    r = safe_run(["git", "push", "origin", "br", "--force"], allow_force_push=True)
    # it reached the (stubbed) spawn path instead of the guard's blocked result
    assert "destructive_git_blocked" not in (r.error or "")
