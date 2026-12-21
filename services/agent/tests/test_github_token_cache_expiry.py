"""Regression test for 2026-06-07 13:14:38 UTC GitHub App stale-token incident.

What broke
----------
identity/github_token.py held a 50-min wall-clock cache of installation
tokens. The lower cache in api/github_app.py correctly tracked GitHub's
real 1-hour expiry, but the upper cache ignored it and applied its own
TTL anchored to its own write time. The two caches drifted apart: the
upper cache could hold a token past the real GitHub-side expiry.

Concretely: process starts at T=0. Lower cache mints token T0, real
expiry T0+3600s. Upper cache first writes at T=480s (user's first call)
with TTL = T+3000s = T0+3480s. From T0+3480s to T0+3600s the upper
cache returns a token within minutes of real expiry — every GitHub call
in that window has a ~5% probability of returning "Invalid username or
token" (it's race-y depending on GitHub's clock skew). Once we cross
T0+3600s, every call fails until the lower cache refreshes — which only
happens when SOMETHING evicts the upper cache, but the upper cache
refuses to refresh until T0+3480s+3000s = T0+6480s. That's the gap.

What this test pins
-------------------
The upper cache MUST refuse to serve a token whose real GitHub expiry
(supplied by the lower cache) has been reached, regardless of the
upper cache's own write time.
"""
from __future__ import annotations

import time
from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def _clear_caches():
    """Reset both caches before each test so prior runs don't leak."""
    from identity import github_token as gt
    gt._token_cache.clear()
    yield
    gt._token_cache.clear()


def test_upper_cache_respects_real_expires_at_from_lower_cache():
    """The bug: upper cache used `now + 3000s` instead of the lower
    cache's real `expires_at`. After this fix, the upper cache stores
    `expires_at - safety_buffer` from the lower cache directly.

    Scenario: lower cache returns a token that expires in 90s (already
    close to expiry — simulates the cache being warm before the upper
    layer first wrote). The upper cache must NOT extend that — it must
    refuse to serve once 90s has elapsed, NOT after its own 50min TTL.
    """
    from identity import github_token as gt

    now = time.time()
    fake_token = "ghs_close_to_expiry"
    real_expires_at = now + 90  # 90s of real life left

    with mock.patch.object(
        gt,
        "_get_app_token",
        return_value=(fake_token, real_expires_at),
    ):
        # First call — populates the upper cache.
        tok = gt.get_github_token("tenant_x", "Owner/Repo")
        assert tok == fake_token

    # Confirm the upper cache stored an expiry near the REAL one,
    # NOT `now + 3000`. Allow safety buffer wiggle (60s).
    cached = gt._token_cache.get(("tenant_x", "owner"))
    assert cached is not None
    cached_token, cached_expires_at = cached
    assert cached_token == fake_token
    # Pre-fix: cached_expires_at would be ~now+3000. Post-fix: near
    # `real_expires_at - 60s safety buffer` = now+30.
    assert cached_expires_at < now + 200, (
        f"Upper cache stored expires_at={cached_expires_at - now:.0f}s "
        f"from now, but the real GitHub-side expiry is only "
        f"{real_expires_at - now:.0f}s away. The upper cache is "
        f"holding the token past its real lifetime — this is exactly "
        f"the 2026-06-07 13:14:38 UTC failure mode."
    )


def test_upper_cache_evicts_once_real_expiry_passes():
    """After the real GitHub expiry, the upper cache must miss and
    re-resolve. Pre-fix it would serve stale until its own 50min TTL.
    """
    from identity import github_token as gt

    now = time.time()
    stale_token = "ghs_stale"
    fresh_token = "ghs_fresh"

    # First resolve: returns a token with very short real expiry (10s).
    # The fixture writes it into the upper cache with expiry =
    # real_expires_at - safety_buffer = approx now - 50s (already past!).
    call_count = {"n": 0}
    def _fake_get(tenant_id, repo_full_name):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return (stale_token, now + 10)  # 10s of real life
        return (fresh_token, now + 3600)    # fresh hour

    with mock.patch.object(gt, "_get_app_token", side_effect=_fake_get):
        # First call: caches stale_token with expiry ~now-50s (already
        # expired because real_expires=now+10 minus 60s safety buffer).
        tok1 = gt.get_github_token("tenant_y", "Owner/Repo")
        assert tok1 == stale_token

        # Second call: cache MUST miss (because the cached expires_at
        # is already past). New resolution returns fresh_token.
        tok2 = gt.get_github_token("tenant_y", "Owner/Repo")
        assert tok2 == fresh_token, (
            f"Upper cache served stale token instead of re-resolving. "
            f"Call count was {call_count['n']} — should have been 2 "
            f"if the cache correctly evicted. Pre-fix bug: cache TTL "
            f"was 50min wall-clock, so the second call returned the "
            f"stale token from cache without ever calling _get_app_token."
        )
        assert call_count["n"] == 2


def test_upper_cache_serves_warm_token_within_real_expiry():
    """Belt-and-braces: when the real expiry is far enough away, the
    upper cache MUST serve from memory (no re-resolve). This proves
    we didn't accidentally disable the cache entirely.
    """
    from identity import github_token as gt

    now = time.time()
    fake_token = "ghs_warm"

    call_count = {"n": 0}
    def _fake_get(tenant_id, repo_full_name):
        call_count["n"] += 1
        return (fake_token, now + 3600)  # full hour

    with mock.patch.object(gt, "_get_app_token", side_effect=_fake_get):
        tok1 = gt.get_github_token("tenant_z", "Owner/Repo")
        tok2 = gt.get_github_token("tenant_z", "Owner/Repo")
        tok3 = gt.get_github_token("tenant_z", "Owner/Repo")
        assert tok1 == tok2 == tok3 == fake_token
        assert call_count["n"] == 1, (
            f"Upper cache re-resolved {call_count['n']} times. "
            f"Should have called once and served the rest from cache. "
            f"The fix went too far — cache is now useless."
        )


def test_empty_token_returns_empty_with_zero_expiry():
    """When `_get_app_token` returns ('', 0.0) (no installation, all
    timeouts, etc.), `get_github_token` must NOT cache the empty
    token under a future expiry. Tested implicitly by the cache-
    key check + the `if cached and token:` predicate at the read
    site — verify here that empty tokens don't pollute cache.
    """
    from identity import github_token as gt

    with mock.patch.object(
        gt, "_get_app_token", return_value=("", 0.0)
    ), mock.patch.object(
        gt, "_get_tenant_pat", return_value=""
    ):
        tok = gt.get_github_token("tenant_empty", "Owner/Repo")
        assert tok == ""

    # Cache MUST NOT contain ("", expires_at) for tenant_empty —
    # the read path's `if cached and token:` check would already
    # treat "" as no-hit, but we also avoid the write in the first
    # place for cleanliness.
    cached = gt._token_cache.get(("tenant_empty", "owner"))
    assert cached is None, (
        f"Empty token leaked into cache as {cached!r}. Empty tokens "
        f"shouldn't populate the cache — every read still falls "
        f"through to re-resolve, but a cache hit on '' would short-"
        f"circuit cleanly anyway. Either way: avoid the write."
    )
