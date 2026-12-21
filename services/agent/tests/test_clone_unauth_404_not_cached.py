"""Root-cause guard (2026-06-20): an unauthenticated clone that 404s
("repository not found") must NOT be cached as a permanent failure.

WHY: a private repo always 404s to an anonymous request. This happens when
GitHub-App token resolution loses a cold-start race
(get_github_token_for_repo → "") and local_repo falls back to an unauth URL.
Pre-fix, that 404 was classified PERMANENT and cached 120s, poisoning every
read in the run → empty discovery → "couldn't analyze the idea / complete the
analysis". The fix: skip the failure cache when the clone URL had no
`x-access-token:` (unauth) and the error is auth-style.

This test locks the decision predicate the inline clone() guard implements.
"""
from __future__ import annotations

from workspace.local_repo import _is_transient_clone_error

_AUTH_STYLE = (
    "repository not found", "authentication failed",
    "invalid username or token", "could not read username",
    "support for password authentication was removed",
)


def _should_cache(remote_url: str, returncode: int, stderr: str) -> bool:
    """Mirror of the clone() decision: cache a failure only when it is NOT
    transient AND NOT an unauth auth-style 404/401."""
    is_transient = _is_transient_clone_error(returncode, stderr)
    was_authed = "x-access-token:" in (remote_url or "")
    auth_style = any(p in stderr.lower() for p in _AUTH_STYLE)
    skip = is_transient or (auth_style and not was_authed)
    return not skip


_AUTH_URL = "https://x-access-token:ghs_xxx@github.com/Acme/acmev1.git"
_UNAUTH_URL = "https://github.com/Acme/acmev1.git"
_NOT_FOUND = "remote: Repository not found.\nfatal: repository '...' not found"


def test_unauth_repo_not_found_is_NOT_cached():
    # the poison case — token race → unauth clone → 404. Must not cache.
    assert _should_cache(_UNAUTH_URL, 128, _NOT_FOUND) is False


def test_authed_repo_not_found_IS_cached():
    # a 404 with a real token = repo genuinely gone/unauthorized → cache it.
    assert _should_cache(_AUTH_URL, 128, _NOT_FOUND) is True


def test_authed_auth_failure_is_cached():
    assert _should_cache(_AUTH_URL, 128, "fatal: Authentication failed") is True


def test_unauth_auth_failure_is_NOT_cached():
    assert _should_cache(_UNAUTH_URL, 128, "fatal: Authentication failed") is False


def test_transient_never_cached_regardless_of_auth():
    # network drop is transient → never cached, authed or not.
    assert _should_cache(_AUTH_URL, 128, "early EOF") is False
    assert _should_cache(_UNAUTH_URL, 128, "connection reset by peer") is False


def test_real_clone_error_unrelated_to_auth_still_cached_when_authed():
    # a non-auth permanent-ish error on an authed URL still caches (unchanged).
    assert _should_cache(_AUTH_URL, 128, "fatal: some other permanent error") is True
