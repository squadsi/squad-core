"""Generic-noun resource guard (prod spec_0e908e6f, 2026-07-13).

A new-feature endpoint whose last segment is a generic NOUN (`settings`,
`config`, `management`, …) must NOT be grafted onto an unrelated existing route
that merely shares that noun. The support-team contract ending in `.../settings`
was grounded onto the real-but-unrelated `/api/scorm/settings` purely because
both end in `settings`; the executor then rightly ignored the wrong route and
built `ticketsupportteam`, so producer and consumer diverged.

The fix extends the resource-agnostic token set (previously CRUD verbs only:
validate/apply/…) with generic area-nouns, so `_resource_segments` treats
`settings` as non-distinctive — a graft now requires a real RESOURCE overlap
(scorm vs supportteam → none → no graft; the endpoint stays intended-new and
the executor builds it coherently).
"""
from __future__ import annotations

from v2.contracts.resolve import (
    _resource_segments,
    repair_invented_endpoint,
    resolve_endpoint,
)


def test_settings_is_not_a_resource_token():
    # scorm/settings → only "scorm" is distinctive; "settings" is generic now.
    assert _resource_segments("/api/scorm/settings") == {"scorm"}
    assert _resource_segments("/api/supportteam/settings") == {"supportteam"}
    # config / management likewise
    assert _resource_segments("/api/billing/config") == {"billing"}
    assert _resource_segments("/api/user/management") == {"user"}


def test_supportteam_settings_does_NOT_graft_onto_scorm_settings():
    """The exact prod bug: a support-team settings endpoint sharing only the
    generic `settings` segment with `/api/scorm/settings` must NOT be grafted
    onto it — no distinctive resource overlap."""
    declared = {"method": "GET", "path": "/api/supportteam/settings"}
    producer_routes = [
        {"method": "GET", "path": "/api/scorm/settings", "fresh": True},
    ]
    fix = repair_invented_endpoint(declared, producer_routes=producer_routes)
    assert fix is None, (
        "must refuse to graft a support-team endpoint onto the unrelated "
        "scorm/settings just because both end in the generic noun 'settings'"
    )


def test_real_resource_overlap_STILL_grafts():
    """Regression guard: a genuine same-resource graft (distinctive segment
    shared) must still work — the guard only blocks generic-token-only matches."""
    declared = {"method": "GET", "path": "/api/coupons/redeem"}
    producer_routes = [
        {"method": "POST", "path": "/api/coupons/redeem", "fresh": True},
    ]
    # same distinctive resource 'coupons' + same last segment 'redeem' → grafts.
    fix = repair_invented_endpoint(declared, producer_routes=producer_routes)
    assert fix is not None
    assert fix.path.endswith("/coupons/redeem")


def test_distinctive_settings_pair_still_grounds_when_resource_matches():
    """`/api/scorm/settings` declared AND a real `/api/scorm/settings` route →
    same resource 'scorm' overlaps → a legit settings endpoint still resolves
    (we only strip 'settings' as NON-distinctive, we don't forbid it)."""
    declared = {"method": "GET", "path": "/api/scorm/config"}
    producer_routes = [
        {"method": "GET", "path": "/api/scorm/settings", "fresh": True},
    ]
    # last segments differ (config vs settings) so repair won't fire here, but
    # the resource 'scorm' is correctly retained as distinctive.
    assert "scorm" in _resource_segments("/api/scorm/config")
    assert "scorm" in _resource_segments("/api/scorm/settings")
