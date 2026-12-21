"""2026-10-15 — Acme spec_8ff6878b (MCP_JWKS_URL) lost real work because the
SquadCode pre-commit hook blocked it.

The milestone's task was "give MCP_JWKS_URL a default + add an env example". The
executor did the work (files=4) and edited `.env.example`. But the installed
pre-commit hook's `DENY_REGEX` (`\\.env(\\..+)?$`) matched `.env.example` and
`exit 1`'d — rejecting the ENTIRE commit. No commit was created, HEAD stayed at
origin/main's tip, the deferred push had nothing, GitHub 422'd "No commits
between", and the spec was mislabeled. The customer got nothing.

Fix: exempt env TEMPLATE files (.env.example/.sample/.template/.dist/.defaults/
.tpl) — placeholders, not secrets, meant to be committed — while still blocking
real `.env` / `.env.local|production|development|staging|test`.

This installs the ACTUAL hook into a throwaway git repo and drives real commits,
so it proves the git-level behavior end to end (not just a source grep).
"""
from __future__ import annotations

import os
import subprocess
import tempfile

from security import squadcode_artifacts as sa


def _git(args, cwd, env):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env,
        capture_output=True, text=True,
    )


def _repo():
    d = tempfile.mkdtemp(prefix="sq_hooktest_")
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_CONFIG_GLOBAL": os.path.join(d, ".gitconfig"),  # isolate from host hooks/config
        "GIT_CONFIG_SYSTEM": os.devnull,
    })
    _git(["init", "-q"], d, env)
    # seed a base commit so a rejected commit leaves a stable HEAD to compare
    open(os.path.join(d, "README.md"), "w").write("base\n")
    _git(["add", "README.md"], d, env)
    _git(["commit", "-q", "-m", "base"], d, env)
    assert sa.install_pre_commit_hook(d) is True
    hook = os.path.join(d, ".git", "hooks", "pre-commit")
    assert os.path.exists(hook) and os.access(hook, os.X_OK)
    return d, env


def _try_commit(path, content="X=placeholder\n"):
    """Return (committed: bool) after attempting to commit `path`."""
    d, env = _repo()
    full = os.path.join(d, path)
    os.makedirs(os.path.dirname(full), exist_ok=True) if os.path.dirname(path) else None
    open(full, "w").write(content)
    _git(["add", "-A"], d, env)
    head_before = _git(["rev-parse", "HEAD"], d, env).stdout.strip()
    _git(["commit", "-m", "add " + path], d, env)
    head_after = _git(["rev-parse", "HEAD"], d, env).stdout.strip()
    return head_after != head_before


def test_env_templates_commit_successfully():
    for p in (".env.example", ".env.sample", ".env.template",
              ".env.dist", ".env.defaults", "config/.env.example",
              "acme/mcp_server/.env.example"):
        assert _try_commit(p) is True, f"template should commit: {p}"


def test_real_env_files_are_still_blocked():
    for p in (".env", ".env.local", ".env.production",
              ".env.development", ".env.staging", ".env.test"):
        assert _try_commit(p, content="SECRET=abc\n") is False, f"real env must be blocked: {p}"


def test_other_secret_patterns_still_blocked():
    # the exemption is env-template-specific; unrelated secrets stay blocked
    assert _try_commit("id_rsa", content="k\n") is False
    assert _try_commit(".sq_askpass.sh", content="#!/bin/sh\n") is False
    assert _try_commit("server.pem", content="k\n") is False


def test_template_exemption_cannot_unblock_internal_artifacts():
    """fable R1: the carve-out is left-anchored (^|/), so an internal-artifact
    name that merely ENDS with a template suffix must stay BLOCKED — otherwise
    the hook (which exists for the `.sq_askpass.sh` live-token leak class) would
    be looser than is_denied_path."""
    assert _try_commit(".sq_.env.example", content="TOKEN=live\n") is False
    assert _try_commit("_squadcode_x.env.sample", content="x\n") is False
    assert _try_commit(".squadcode_y.env.dist", content="x\n") is False
    # suffix-smuggling: a real env file with a template suffix appended is NOT a template
    assert _try_commit(".env.example.local", content="SECRET=1\n") is False


def test_mixed_staging_blocks_when_any_real_secret_present():
    """A commit that stages a safe template AND a real secret in the same commit
    must still be blocked (filtering is line-wise, not all-or-nothing)."""
    d, env = _repo()
    open(os.path.join(d, ".env.example"), "w").write("X=placeholder\n")
    open(os.path.join(d, ".env"), "w").write("SECRET=real\n")
    _git(["add", "-A"], d, env)
    head_before = _git(["rev-parse", "HEAD"], d, env).stdout.strip()
    _git(["commit", "-m", "mixed"], d, env)
    head_after = _git(["rev-parse", "HEAD"], d, env).stdout.strip()
    assert head_after == head_before, "mixed commit with a real .env must be blocked"


def test_python_denylist_already_allows_env_example():
    # the Python layer was already correct (narrow SECRET_EXACT_NAMES); lock it
    assert sa.is_denied_path(".env.example") is False
    assert sa.is_denied_path(".env") is True
    assert sa.is_denied_path(".env.local") is True
