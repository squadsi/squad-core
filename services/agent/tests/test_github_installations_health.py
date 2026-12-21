"""Smoke test for the GET /api/github/installations/health operator endpoint.

Built after the 2026-06-07 13:14:38 UTC Acme incident — operators
need a way to see the installation-token cache state in seconds, so
the next stale-token class of bug surfaces immediately instead of in
the customer's PR.

Contract:
  - GET /api/github/installations/health, admin-gated
  - Returns {ok, installations[], recent_auth_failures_by_owner[], ...}
  - Each installation row carries token_age_seconds, expires_in_seconds,
    refresh_due_in_seconds, is_past_real_expiry, is_past_refresh_buffer
  - NEVER returns the token VALUES (security)
"""
from __future__ import annotations

import time
from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def _clear_caches():
    """Reset both caches before each test."""
    from api import github_app as ga
    from workspace import local_repo as lr
    ga._token_cache.clear()
    lr._AUTH_FAIL_LAST_SEEN.clear()
    yield
    ga._token_cache.clear()
    lr._AUTH_FAIL_LAST_SEEN.clear()


def _call_endpoint():
    """Invoke the FastAPI handler directly with a stub Request whose
    headers carry a valid admin token. Avoids spinning up the whole
    app for one endpoint."""
    from api import github_app as ga

    # Stub Request with the admin-token header. Match what verify_admin_token
    # reads (request.cookies for session, request.headers for x-admin-token).
    class _StubRequest:
        cookies = {}
        headers = {"x-admin-token": "test-admin-token"}

    # Force the verify path to accept "test-admin-token" by setting the
    # expected env var.
    import os
    os.environ["ADMIN_WEB_TOKEN"] = "test-admin-token"
    # static token = rollback mode only (2026-11-09); restore after the call
    prev = os.environ.get("SQ_DISABLE_STATIC_ADMIN_TOKEN")
    os.environ["SQ_DISABLE_STATIC_ADMIN_TOKEN"] = "off"

    import asyncio
    try:
        return asyncio.run(ga.installations_health(_StubRequest()))
    finally:
        if prev is None:
            os.environ.pop("SQ_DISABLE_STATIC_ADMIN_TOKEN", None)
        else:
            os.environ["SQ_DISABLE_STATIC_ADMIN_TOKEN"] = prev


def test_empty_cache_returns_empty_installations():
    """With no installations cached, the endpoint returns ok=True with
    an empty list — not 500 or 404."""
    result = _call_endpoint()
    assert result["ok"] is True
    assert result["installations"] == []
    assert result["installation_count"] == 0
    assert "now_unix" in result
    assert "refresh_buffer_seconds" in result


def test_cached_installation_reports_ages():
    """A token cached with a 1-hour expiry reports the right ages."""
    from api import github_app as ga

    now = time.time()
    # Token minted 5 min ago, expires in 55 min.
    ga._token_cache[12345] = ("ghs_redacted", now + 55 * 60)

    result = _call_endpoint()
    assert result["installation_count"] == 1
    row = result["installations"][0]
    assert row["installation_id"] == 12345
    # Token age = 5 min (300s).
    assert 290 <= row["token_age_seconds"] <= 310
    # Expires in 55 min (3300s).
    assert 3290 <= row["expires_in_seconds"] <= 3310
    # Refresh fires at expires_at - 600 (10 min buffer) = in 45 min.
    assert 2690 <= row["refresh_due_in_seconds"] <= 2710
    # Not past expiry, not past refresh buffer.
    assert row["is_past_real_expiry"] is False
    assert row["is_past_refresh_buffer"] is False


def test_token_about_to_expire_is_flagged():
    """A token within the refresh buffer is flagged so operators see
    the cache is about to refresh."""
    from api import github_app as ga

    now = time.time()
    # Token expires in 5 minutes — well inside the 10-min refresh buffer.
    ga._token_cache[12345] = ("ghs_redacted", now + 300)

    result = _call_endpoint()
    row = result["installations"][0]
    assert row["is_past_real_expiry"] is False
    assert row["is_past_refresh_buffer"] is True, (
        "Token within refresh buffer wasn't flagged. Operators won't "
        "see the cache is about to thrash on a refresh."
    )
    assert row["refresh_due_in_seconds"] < 0  # already past


def test_token_past_real_expiry_is_flagged():
    """A token whose real expiry has passed is loudly flagged — this
    is the 2026-06-07 failure mode and the most important signal."""
    from api import github_app as ga

    now = time.time()
    # Expired 30 seconds ago.
    ga._token_cache[12345] = ("ghs_redacted", now - 30)

    result = _call_endpoint()
    row = result["installations"][0]
    assert row["is_past_real_expiry"] is True
    assert row["is_past_refresh_buffer"] is True
    assert row["expires_in_seconds"] < 0


def test_response_never_includes_token_value():
    """Security: token strings must never appear in the response, even
    as substrings. Operators getting full tokens via this endpoint
    would be worse than the bug it exists to surface."""
    import json as _json

    from api import github_app as ga

    now = time.time()
    ga._token_cache[12345] = ("ghs_v1_SECRET_VALUE_NEVER_LEAK_THIS_ABC123XYZ", now + 1800)

    result = _call_endpoint()
    serialized = _json.dumps(result)
    assert "SECRET_VALUE_NEVER_LEAK" not in serialized, (
        "Token VALUE leaked into the health endpoint response. This is "
        "worse than the stale-cache bug it's meant to surface. Token "
        "values must NEVER appear in the response — only ages + metadata."
    )
    assert "ghs_v1" not in serialized


def test_recent_auth_failure_surfaces_per_owner():
    """When local_repo has recorded a recent auth failure for an owner,
    the endpoint surfaces it so operators see which orgs are currently
    in degraded-stale-tolerance mode."""
    from workspace import local_repo as lr

    lr._record_auth_failure("Acme/v1")

    result = _call_endpoint()
    failures = result["recent_auth_failures_by_owner"]
    assert len(failures) == 1
    f = failures[0]
    assert f["owner"] == "acme"
    assert f["last_failure_seconds_ago"] < 5  # just recorded
    assert f["within_recurrence_window"] is True
    assert f["active_stale_tolerance_seconds"] == lr._STALE_TOLERANCE_DEGRADED_S


def test_old_auth_failure_shows_default_tolerance():
    """Auth failure older than the recurrence window is still surfaced
    (for operator visibility) but its active tolerance is the default."""
    from workspace import local_repo as lr

    # Plant a failure older than the window.
    lr._AUTH_FAIL_LAST_SEEN["acme"] = (
        time.time() - lr._AUTH_FAIL_RECURRENCE_WINDOW_S - 10
    )

    result = _call_endpoint()
    failures = result["recent_auth_failures_by_owner"]
    assert len(failures) == 1
    assert failures[0]["within_recurrence_window"] is False
    assert failures[0]["active_stale_tolerance_seconds"] == lr._STALE_TOLERANCE_S
