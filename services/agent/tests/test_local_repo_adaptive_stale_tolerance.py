"""Regression test for the adaptive stale-tolerance fix.

2026-06-07 Acme incident: GitHub installation token went stale at
13:14:38; the L-heavy `local_repo.ensure_repo` correctly raised
PullAuthError for two repos (`acmev1` 3924s stale, `v2` 3969s
stale — both past the 30-min tolerance) but SERVED STALE CODE for
`acmeapp` because its disk copy was 0s old (within tolerance).
Mixed-state reads (some auth-rejected, some served-stale) confused
the executor into writing code based on a degraded picture.

This test pins the fix: after one auth failure for an owner, the
NEXT auth failure for that same owner within 60s uses a 5-min
tolerance (not 30 min). One transient = forgivable. Two within 60s
= sustained outage, stop serving stale.
"""
from __future__ import annotations

import time
from unittest import mock


def test_first_auth_failure_uses_default_tolerance():
    """A single auth failure with a fresh disk copy is forgivable —
    we keep serving stale within the 30-min default tolerance."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()

    # No prior failure recorded → default tolerance.
    assert lr._stale_tolerance_for("Owner/Repo") == lr._STALE_TOLERANCE_S


def test_second_auth_failure_within_window_uses_degraded_tolerance():
    """After recording an auth failure for owner X, the next call to
    `_stale_tolerance_for("X/Repo")` returns the tighter degraded
    tolerance — provided we're still within the recurrence window."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()
    lr._record_auth_failure("Acme/acmev1")

    assert lr._stale_tolerance_for("Acme/acmeapp") == lr._STALE_TOLERANCE_DEGRADED_S, (
        "After one recorded auth failure for owner 'Acme', the "
        "next call returns the default tolerance — the adaptive "
        "behavior didn't fire. This is the 2026-06-07 failure mode: "
        "a sustained outage continues serving stale for 30 min."
    )


def test_auth_failure_for_one_owner_doesnt_affect_another_owner():
    """Per-owner isolation: a rotted installation for org A shouldn't
    shrink the tolerance for unrelated org B."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()
    lr._record_auth_failure("Acme/v1")

    # Unrelated owner — still default tolerance.
    assert lr._stale_tolerance_for("Example/api") == lr._STALE_TOLERANCE_S
    # Same owner — degraded.
    assert lr._stale_tolerance_for("Acme/v2") == lr._STALE_TOLERANCE_DEGRADED_S


def test_auth_failure_expires_after_recurrence_window():
    """Old failures don't count forever — once the recurrence window
    passes, tolerance returns to default. Operator fix during a quiet
    period shouldn't be punished by a stale failure 2 hours ago."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()

    # Manually plant a stale failure (longer ago than the window).
    lr._AUTH_FAIL_LAST_SEEN["acme"] = (
        time.time() - lr._AUTH_FAIL_RECURRENCE_WINDOW_S - 5
    )
    assert lr._stale_tolerance_for("Acme/v1") == lr._STALE_TOLERANCE_S


def test_empty_repo_name_returns_default_tolerance():
    """Edge case: callers without a repo_full_name (operator paths)
    just get default. No crash, no surprise tightening."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()
    assert lr._stale_tolerance_for("") == lr._STALE_TOLERANCE_S
    assert lr._stale_tolerance_for("invalid-no-slash") == lr._STALE_TOLERANCE_S


def test_record_auth_failure_lowercases_owner():
    """Owner names from GitHub are case-insensitive; record + lookup
    must normalize to lowercase so capitalization differences don't
    let the same owner slip through twice."""
    import workspace.local_repo as lr

    lr._AUTH_FAIL_LAST_SEEN.clear()
    lr._record_auth_failure("Acme/v1")
    # Lookup with mixed case + lowercase both work.
    assert lr._stale_tolerance_for("acme/v2") == lr._STALE_TOLERANCE_DEGRADED_S
    assert lr._stale_tolerance_for("ACME/v3") == lr._STALE_TOLERANCE_DEGRADED_S
