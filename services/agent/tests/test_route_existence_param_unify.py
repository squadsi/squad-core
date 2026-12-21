"""route_existence: a consumer literal segment that aligns with a producer
`{param}` at the same depth RESOLVES to that handler — it must be `match`, not
a false `route_not_served`.

2026-10-19 (fable follow-up on #636, route_existence "Bug B"): a hardcoded id
slug like `/admin/models/claude-sonnet-5-5` does not fold via `_ID_SEG` (not
numeric/hex/`:id`/`{}`), so against a served `/admin/models/{id}` it read as a
distinctive mismatch → route_not_served. route_existence is verb-agnostic and
answers path RESOLUTION; the call genuinely resolves to the `{id}` handler.
"""
import v2.contracts.route_existence as rx

_SERVED = ["/admin/models", "/admin/models/{id}"]


def test_hardcoded_slug_resolves_to_param_route(monkeypatch):
    assert rx.route_existence_verdict(
        "/admin/models/claude-sonnet-5-5", _SERVED) == "match"


def test_exact_literal_route_still_wins(monkeypatch):
    assert rx.route_existence_verdict(
        "/users/settings", ["/users/{id}", "/users/settings"]) == "match"


def test_consumer_id_value_does_not_bind_producer_literal(monkeypatch):
    assert rx.route_existence_verdict("/users/123", ["/users/active"]) == "mismatch"


def test_different_depth_is_not_unified(monkeypatch):
    assert rx.route_existence_verdict(
        "/admin/models/abc/children", _SERVED) == "mismatch"


def test_wrong_resource_is_not_laundered_to_match(monkeypatch):
    v = rx.route_existence_verdict("/admin/widgets/some-slug", _SERVED)
    assert v != "match"


# ── fable review holes (regression) ──────────────────────────────────
def test_hole_A_all_param_catchall_does_not_absorb(monkeypatch):
    routes = [{"path": "/{id}", "rel": True}, "/api/admin/models"]
    assert rx.route_existence_verdict("/api/models", routes) == "mismatch"


def test_hole_B_id_shaped_literal_route_does_not_absorb(monkeypatch):
    routes = ["/api/users", "/api/users/me"]
    assert rx.route_existence_verdict("/api/users/export", routes) == "mismatch"


def test_hole_B_numeric_literal_route_does_not_absorb(monkeypatch):
    routes = ["/exams/2024/results"]
    assert rx.route_existence_verdict("/exams/latest/results", routes) != "match"


def test_declared_param_slug_still_resolves_after_hardening(monkeypatch):
    assert rx.route_existence_verdict(
        "/admin/models/claude-sonnet-5-5",
        [{"path": "/admin/models/{id}", "rel": True}]) == "match"
