"""The resource-overlap predicate for the consumer→producer route gate.

GOLD (spec_4b05946dab664d4f): the frontend called `/v1/tickets` etc.; v1API
serves the ticket resource at `api/settings/tickets` (+ no messages endpoint).
Every call 404s. The predicate MUST return `mismatch` (resource present, wrong
path → fire) for the gold calls, `match` when a producer serves the exact
resource-path (modulo base prefix), and `absent` (silent) when the resource is
nowhere on the producer (could be new/external — never a false positive).
"""
from __future__ import annotations

from v2.contracts.route_existence import (
    _resource_key,
    matching_resource_routes,
    route_existence_verdict,
    route_fresh,
)


def test_matching_resource_routes_lists_real_paths_for_realign():
    # POST /v1/tickets/{id}/status mismatches; the backend serves `tickets` at
    # other paths → those are the real routes to offer a realign directive.
    real = matching_resource_routes(
        "/v1/tickets/{id}/status",
        [{"path": "api/settings/tickets"}, {"path": "api/settings/updateticket"},
         {"path": "api/users"}])
    assert "api/settings/tickets" in real
    assert "api/users" not in real  # unrelated resource excluded
    # exact resource-path match is not a mismatch → excluded
    assert matching_resource_routes("api/settings/tickets",
                                    [{"path": "api/settings/tickets"}]) == []

# What v1API actually serves for tickets (base-stripped later by the predicate).
_V1API_ROUTES = [
    {"method": "GET", "path": "api/settings/tickets"},
    {"method": "GET", "path": "api/settings/mytickets/{userId}"},
    {"method": "POST", "path": "api/settings/updateticket"},
    {"method": "POST", "path": "api/settings/addticket"},
    {"method": "GET", "path": "api/users"},
    {"method": "POST", "path": "api/courses/enroll"},
]


def test_gold_incident_fires_mismatch():
    # every invented /v1/tickets call: resource `tickets` exists on the producer
    # (api/settings/tickets) but NOT at the called path → mismatch → gate fires.
    for url in ("/v1/tickets",
                "/v1/tickets/{id}",
                "/v1/tickets/123/messages",
                "/v1/tickets/{id}/status"):
        assert route_existence_verdict(url, _V1API_ROUTES) == "mismatch", url


def test_exact_match_after_base_fold():
    # proxy/base skew only: /v1/tickets ≡ producer served at api/tickets
    assert route_existence_verdict(
        "/v1/tickets", [{"path": "api/tickets"}]) == "match"
    assert route_existence_verdict(
        "/api/users", [{"path": "users"}]) == "match"          # proxy strips /api
    assert route_existence_verdict(
        "/v1/tickets/{id}", [{"path": "v1/tickets/999"}]) == "match"  # id fold


def test_absent_is_silent_no_false_positive():
    # a resource that appears NOWHERE on the producer → could be a genuinely new
    # backend endpoint or an external URL → must NOT fire.
    assert route_existence_verdict(
        "/v1/reports/export", _V1API_ROUTES) == "absent"
    assert route_existence_verdict(
        "https://api.stripe.com/v1/charges", _V1API_ROUTES) == "absent"
    assert route_existence_verdict("/v1", _V1API_ROUTES) == "absent"  # bare base


def test_resource_key_folds_base_and_ids():
    assert _resource_key("/v1/tickets") == "tickets"
    assert _resource_key("api/settings/tickets") == "settings/tickets"
    assert _resource_key("/v1/tickets/42/messages") == "tickets/{}/messages"
    assert _resource_key("https://x.io/api/orders/") == "orders"


def test_route_fresh_gate():
    import datetime as _dt
    now = 1_000_000.0
    fresh = {"indexed_at": now - 3600}          # 1h old
    stale = {"indexed_at": now - 80 * 3600}     # 80h old
    assert route_fresh(fresh, now_ts=now) is True
    assert route_fresh(stale, now_ts=now) is False
    assert route_fresh({}, now_ts=now) is False              # no ts → not fresh
    assert route_fresh(fresh, now_ts=None) is False          # no clock → not fresh
    # datetime-valued indexed_at (atlas returns datetimes)
    dt = _dt.datetime.fromtimestamp(now - 3600, _dt.timezone.utc)
    assert route_fresh({"indexed_at": dt},
                       now_ts=now) is True


def test_relative_producer_route_is_not_a_false_route_not_served():
    """2026-09-17 (spec_83e393ce): a C# producer route added in a diff extracts
    RELATIVE when its controller [Route] prefix sits outside the changed hunk — a
    new `[HttpDelete("grantedcertificates/{id}")]` extracts as
    `/grantedcertificates/{}` while the consumer calls the full
    `/api/Reports/grantedcertificates/{}`. Same endpoint (trailing suffix) → MUST
    be `match`, not the `mismatch` that HELD correct PRs as a false partial.
    Diff-sourced routes carry `rel=True` (the pool builder tags them)."""
    prod = [{"path": "/grantedcertificates/{certificateId}", "rel": True}]  # diff, prefix outside hunk
    assert route_existence_verdict("/api/Reports/grantedcertificates/{p}", prod) == "match"
    assert route_existence_verdict("/api/Reports/grantedcertificates/123", prod) == "match"


def test_shorter_atlas_route_is_a_real_mismatch_not_folded():
    """The adversarial regression: the SAME short path from the ATLAS (a FULL
    indexed route, `rel` absent) is NOT the relative extraction of the consumer's
    route — it is a GENUINELY different top-level endpoint. A frontend calling the
    controller-prefixed `/api/Reports/grantedcertificates/{}` while the backend
    only serves a top-level `/grantedcertificates/{}` is a REAL 404 → must stay
    `mismatch`, never silently folded to match. Provenance is the whole guard."""
    atlas_full = [{"path": "/grantedcertificates/{certificateId}"}]  # no rel → atlas/unknown
    assert route_existence_verdict(
        "/api/Reports/grantedcertificates/{p}", atlas_full) == "mismatch"
    # a bare string (unknown provenance) is likewise NOT rel-eligible
    assert route_existence_verdict(
        "/api/Reports/grantedcertificates/{p}", ["/grantedcertificates/{id}"]) == "mismatch"


def test_suffix_fold_does_not_over_match():
    # a GENUINELY different resource is still a real mismatch (404 class), even rel
    assert route_existence_verdict(
        "/api/Reports/grantedcertificates/{p}",
        [{"path": "/api/Reports/certificatetemplates/{id}", "rel": True}]) == "mismatch"
    # a bare id-only suffix must NEVER fold two routes
    assert route_existence_verdict(
        "/api/Reports/grantedcertificates/{p}", [{"path": "/{id}", "rel": True}]) == "absent"
    # an unrelated resource stays absent (silent)
    assert route_existence_verdict(
        "/api/Orders/checkout", [{"path": "/grantedcertificates/{id}", "rel": True}]) == "absent"
