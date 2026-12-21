"""Contract endpoint GROUNDING resolver (2026-06-28).

Pins the precedence ladder: rung 0 (intended change → spec sovereign),
rung 1 (both-agree, template-aware), rung 2 (producer sovereign + conflict
flag), rung 3 (consumer call), freshness demotion (stale ignored), net-new
suppression, conservatism (ambiguity → keep guess), and the structural
never-raise / never-block invariant.
"""
from __future__ import annotations

from v2.contracts import resolve
from v2.contracts.resolve import Resolution, resolve_endpoint


def _decl(method="GET", path="/v1/filterCourses"):
    return {"method": method, "path": path}


def _route(method, path, fresh=True):
    return {"method": method, "path": path, "fresh": fresh}


def _call(method, url, fresh=True):
    return {"method": method, "url": url, "fresh": fresh}


# ── Rung 0: INTENDED_CHANGE ────────────────────────────────────────────
def test_rung0_intended_change_is_spec_sovereign():
    """Spec renames the endpoint → ground to the NEW path, NOT the existing
    producer route (never fight the user's request)."""
    r = resolve_endpoint(
        _decl("GET", "/v1/analytics"),
        change_intent={"method": "GET", "path": "/v1/analytics"},
        producer_routes=[_route("GET", "/v1/reports")],  # the OLD route
    )
    assert r.source == "intended_change"
    assert (r.method, r.path) == ("GET", "/v1/analytics")
    assert r.confidence == "high"


def test_rung0_outranks_producer_route():
    r = resolve_endpoint(
        _decl("POST", "/v2/orders"),
        change_intent={"path": "/v2/orders"},
        producer_routes=[_route("POST", "/v1/orders")],
    )
    assert r.source == "intended_change" and r.path == "/v2/orders"


# ── Rung 1: BOTH_AGREE (template-aware) ────────────────────────────────
def test_rung1_both_agree_exact():
    r = resolve_endpoint(
        _decl("GET", "/v1/filterCourses"),
        producer_routes=[_route("POST", "/v1/filterCourses")],
        consumer_calls=[_call("POST", "/v1/filterCourses")],
    )
    assert r.source == "both_agree"
    assert (r.method, r.path) == ("POST", "/v1/filterCourses")
    assert r.confidence == "high"
    assert r.changed is True   # moved off the declared GET


def test_rung1_both_agree_template_vs_concrete():
    """Producer route is a `{id}` template; consumer calls a concrete id;
    they must still agree (else BOTH_AGREE is dead on parameterized URLs)."""
    r = resolve_endpoint(
        _decl("GET", "/users/{userId}"),
        producer_routes=[_route("GET", "/users/{id}")],
        consumer_calls=[_call("GET", "https://api.x.com/users/123")],
    )
    assert r.source == "both_agree"


def test_rung1_both_agree_interpolated_consumer_url():
    r = resolve_endpoint(
        _decl("GET", "/users/{id}"),
        producer_routes=[_route("GET", "/users/{id}")],
        consumer_calls=[_call("GET", "${baseUrl}/users/${id}")],
    )
    assert r.source == "both_agree"


# ── Rung 2: PRODUCER_ROUTE (server sovereign) + conflict ───────────────
def test_rung2_producer_route_method_drift():
    """Backend serves GET, consumer (declared) guessed POST, no consumer
    evidence → ground to the producer's real route."""
    r = resolve_endpoint(
        _decl("POST", "/v1/filterCourses"),
        producer_routes=[_route("GET", "/v1/filterCourses")],
    )
    assert r.source == "producer_route"
    assert (r.method, r.path) == ("GET", "/v1/filterCourses")
    assert r.confidence == "medium"


def test_rung2_grounds_across_api_base_prefix_skew():
    """spec_ab9c3b6c (2026-09-17): the declared path drops the `api` base token
    the atlas' full route carries (`/Users/activatet/{id}` vs the real
    `/api/users/activatet/{id}`). `_best_match` must fold the leading base token
    and adopt the server's real method (GET), or the model's guessed POST survives
    and producer_completeness death-spirals on the absent POST."""
    r = resolve_endpoint(
        _decl("POST", "/Users/activatet/{userId}"),
        producer_routes=[_route("GET", "/api/users/activatet/{userId}")],
    )
    assert r.source == "producer_route"
    assert (r.method, r.path) == ("GET", "/api/users/activatet/{userId}")


def test_best_match_base_fold_is_equality_not_suffix():
    """The base-fold is EQUALITY on the resource path — NEVER a suffix match. A
    bare generic single-segment declared path must NOT bind a deep unrelated route
    (the `repair_invented_endpoint` cross-resource-graft class): `/validate` stays
    a model_guess, it does not ground onto `/api/coupons/validate`."""
    for m, p, route in (("POST", "/validate", "/api/coupons/validate"),
                        ("GET", "/settings", "/api/scorm/settings"),
                        ("POST", "/apply", "/api/discounts/apply")):
        r = resolve_endpoint(_decl(m, p), producer_routes=[_route(m, route)])
        assert r.source == "model_guess", f"{m} {p} wrongly ground onto {route}"
    # but a real base-prefix skew on the SAME resource still grounds
    r = resolve_endpoint(_decl("GET", "/coupons/validate"),
                         producer_routes=[_route("POST", "/api/coupons/validate")])
    assert r.source == "producer_route" and r.method == "POST"


def test_rung2_conflict_flag_when_consumer_disagrees():
    """Producer GET, consumer POST same path → pre-existing drift: ground
    to producer (sovereign) AND flag the conflict."""
    r = resolve_endpoint(
        _decl("GET", "/v1/filterCourses"),
        producer_routes=[_route("GET", "/v1/filterCourses")],
        consumer_calls=[_call("POST", "/v1/filterCourses")],
    )
    assert r.source == "producer_route"
    assert r.method == "GET"
    assert r.conflict is True


def test_rung2_no_conflict_when_consumer_agrees_goes_both():
    r = resolve_endpoint(
        _decl("GET", "/v1/filterCourses"),
        producer_routes=[_route("GET", "/v1/filterCourses")],
        consumer_calls=[_call("GET", "/v1/filterCourses")],
    )
    assert r.source == "both_agree" and r.conflict is False


# ── Rung 3: CONSUMER_CALL ──────────────────────────────────────────────
def test_rung3_consumer_call_when_no_producer():
    r = resolve_endpoint(
        _decl("POST", "/v1/filterCourses"),
        consumer_calls=[_call("GET", "/v1/filterCourses")],
    )
    assert r.source == "consumer_call"
    assert (r.method, r.path) == ("GET", "/v1/filterCourses")


# ── FRESHNESS: stale evidence is demoted below the guess ───────────────
def test_stale_producer_route_ignored_falls_to_guess():
    r = resolve_endpoint(
        _decl("POST", "/v1/new"),
        producer_routes=[_route("GET", "/v1/old", fresh=False)],
    )
    assert r.source == "model_guess"
    assert (r.method, r.path) == ("POST", "/v1/new")


def test_stale_demotion_does_not_block_fresh_sibling_evidence():
    r = resolve_endpoint(
        _decl("POST", "/v1/x"),
        producer_routes=[_route("GET", "/v1/x", fresh=False), _route("POST", "/v1/x", fresh=True)],
    )
    assert r.source == "producer_route" and r.method == "POST"


# ── NET-NEW-IN-SPEC suppression ────────────────────────────────────────
def test_sibling_creates_suppresses_grounding():
    """A sibling todo builds the route this run → atlas (even fresh) is
    anti-evidence; keep the declared guess."""
    r = resolve_endpoint(
        _decl("POST", "/v1/orders"),
        producer_routes=[_route("GET", "/v1/order")],  # stale/old singular
        sibling_creates=True,
    )
    assert r.source == "model_guess"
    assert (r.method, r.path) == ("POST", "/v1/orders")


# ── CONSERVATISM: ambiguity → keep the guess ───────────────────────────
def test_ambiguous_two_methods_same_path_no_ground():
    r = resolve_endpoint(
        _decl("GET", "/v1/thing"),
        producer_routes=[_route("POST", "/v1/thing"), _route("PUT", "/v1/thing")],
    )
    # two routes, same path, neither method == declared GET → ambiguous
    assert r.source == "model_guess"


def test_no_false_both_agree_on_unrelated_shared_endpoint():
    """Shadow-caught regression: the contract declares /v1/bundle-user-order,
    but a shared /Account/authenticate exists on BOTH sides. A naive all-pairs
    match produced both_agree on the unrelated /auth endpoint. Anchoring every
    rung to the declared endpoint must keep this a model_guess (no producer
    route relates to /v1/bundle-user-order)."""
    r = resolve_endpoint(
        _decl("GET", "/v1/bundle-user-order"),
        producer_routes=[_route("POST", "/Account/authenticate"),
                         _route("GET", "/v1/billing")],
        consumer_calls=[_call("POST", "/Account/authenticate")],
    )
    assert r.source == "model_guess"
    assert (r.method, r.path) == ("GET", "/v1/bundle-user-order")


def test_no_substring_jump_to_unrelated_user_route():
    """Shadow-caught #2: GET /v1/bundle-user-order grounded onto
    DELETE /api/users/user/{userId} because 'user' is a SUBSTRING of
    'bundle-user-order' (loose last-segment relatedness). Grounding must
    only correct method drift on the SAME path — an unrelated route (and a
    different verb!) stays a model_guess."""
    r = resolve_endpoint(
        _decl("GET", "/v1/bundle-user-order"),
        producer_routes=[_route("DELETE", "/api/users/user/{userId}"),
                         _route("GET", "/api/users/user/{userId}/profile")],
    )
    assert r.source == "model_guess"
    assert (r.method, r.path) == ("GET", "/v1/bundle-user-order")


def test_grounds_only_on_path_equivalent_route():
    """The legit core still works: a producer route on the SAME path (method
    drift) grounds; a route on a DIFFERENT path never does."""
    # same path, method drift → grounds
    r1 = resolve_endpoint(
        _decl("GET", "/v1/bundle-user-order"),
        producer_routes=[_route("POST", "/v1/bundle-user-order")],
    )
    assert r1.source == "producer_route" and r1.method == "POST"
    # different path (even sharing a token) → model_guess
    r2 = resolve_endpoint(
        _decl("GET", "/v1/bundle-user-order"),
        producer_routes=[_route("GET", "/v1/order-history")],
    )
    assert r2.source == "model_guess"


def test_both_agree_still_fires_on_the_declared_endpoint():
    """But when the producer route + consumer call for the DECLARED endpoint
    agree, both_agree must still fire (even amid unrelated shared calls)."""
    r = resolve_endpoint(
        _decl("GET", "/v1/bundle-user-order"),
        producer_routes=[_route("POST", "/Account/authenticate"),
                         _route("POST", "/v1/bundle-user-order")],
        consumer_calls=[_call("POST", "/Account/authenticate"),
                        _call("POST", "/v1/bundle-user-order")],
    )
    assert r.source == "both_agree"
    assert (r.method, r.path) == ("POST", "/v1/bundle-user-order")


def test_unrelated_routes_no_ground():
    r = resolve_endpoint(
        _decl("GET", "/v1/filterCourses"),
        producer_routes=[_route("GET", "/v1/auth/login"), _route("GET", "/v1/billing")],
    )
    assert r.source == "model_guess"


def test_two_same_path_routes_prefers_declared_method():
    r = resolve_endpoint(
        _decl("PUT", "/v1/thing"),
        producer_routes=[_route("POST", "/v1/thing"), _route("PUT", "/v1/thing")],
    )
    assert r.source == "producer_route" and r.method == "PUT"


# ── no evidence → untouched guess ──────────────────────────────────────
def test_no_evidence_is_model_guess():
    r = resolve_endpoint(_decl("GET", "/v1/x"))
    assert r.source == "model_guess"
    assert (r.method, r.path) == ("GET", "/v1/x")
    assert r.changed is False


# ── structural invariants: never raise, never "ok=False" ───────────────
def test_never_raises_on_garbage():
    assert resolve_endpoint(None).source == "model_guess"
    assert resolve_endpoint({}, producer_routes=["nope", 5, {"method": "X"}]).source == "model_guess"
    assert resolve_endpoint(_decl(), consumer_calls=[{"bad": 1}]).source == "model_guess"


def test_resolver_module_has_no_block_return():
    """ممنوع الفشل (structural): the grounding module must contain no
    path that fails/blocks a task — only Resolution returns."""
    import inspect
    src = inspect.getsource(resolve)
    assert "ok = False" not in src and "ok=False" not in src
    assert "raise " not in src.split('"""', 2)[-1]  # no raise in code body


def test_apply_sources_excludes_guess_and_only_both_agree_enforces():
    assert "model_guess" not in resolve.APPLY_SOURCES
    assert resolve.ENFORCE_ELIGIBLE_SOURCES == frozenset({"both_agree"})


def test_resolution_as_dict_roundtrip():
    r = Resolution("GET", "/x", "producer_route", "medium", True, conflict=True)
    d = r.as_dict()
    assert d["source"] == "producer_route" and d["conflict"] is True


# ── grounding_status: surface the INVENTED-endpoint class ────────────────
# The resolver only fixes drift on an exact-matching route; it silently keeps a
# wholly-invented path as model_guess. grounding_status flags that class.
# Prod spec_3eb1b632: planner declared `/api/auth/register` (+ two invented
# `/api/auth/phone/otp/*`) while the real route is `account/register`; the
# executor then grafted the change onto the wrong `RegisterNewUserViaMobile`.
from v2.contracts.resolve import grounding_status  # noqa: E402


def test_grounding_status_flags_invented_endpoint():
    # Real routes exist, but the declared path matches NONE of them → invented.
    st = grounding_status(
        _decl("POST", "/api/auth/register"),
        producer_routes=[_route("POST", "account/register"),
                         _route("POST", "account/register_via_mobile")],
        consumer_calls=[_call("POST", "account/register")],
    )
    assert st == "invented"


def test_grounding_status_grounded_when_declared_matches_real_route():
    st = grounding_status(
        _decl("POST", "account/register"),
        producer_routes=[_route("POST", "account/register")],
        consumer_calls=[_call("POST", "account/register")],
    )
    assert st == "grounded"


def test_grounding_status_unverifiable_without_atlas_evidence():
    assert grounding_status(_decl("POST", "/api/auth/register")) == "unverifiable"


def test_grounding_status_intended_new_is_not_invented():
    # A spec that creates/renames the endpoint is allowed to name a new one.
    st = grounding_status(
        _decl("POST", "/api/auth/phone/otp/send"),
        producer_routes=[_route("POST", "account/register")],
        change_intent={"method": "POST", "path": "/api/auth/phone/otp/send"},
    )
    assert st == "intended_new"


def test_grounding_status_never_raises_on_junk():
    assert grounding_status(None) in {"invented", "unverifiable", "grounded", "intended_new"}


# ── repair_invented_endpoint: conservative evidence-based repair ──────────
from v2.contracts.resolve import repair_invented_endpoint  # noqa: E402


def test_repair_invented_grounds_to_unique_last_segment_route():
    # The exact prod case: `/api/auth/register` repairs to `account/register`
    # (unique last-seg `register`), NOT `account/register_via_mobile`.
    r = repair_invented_endpoint(
        _decl("POST", "/api/auth/register"),
        producer_routes=[_route("POST", "account/register"),
                         _route("POST", "account/register_via_mobile")],
    )
    assert r is not None
    assert r.path.endswith("account/register") and "register_via_mobile" not in r.path
    assert r.source == "invented_repaired_producer"


def test_repair_returns_none_for_genuinely_new_endpoint():
    # `.../otp/send` — no producer route shares last-seg `send` → stays invented.
    r = repair_invented_endpoint(
        _decl("POST", "/api/auth/phone/otp/send"),
        producer_routes=[_route("POST", "account/register")],
    )
    assert r is None


def test_repair_returns_none_when_last_segment_is_ambiguous():
    # Two different resources share last-seg `register` → refuse (safe).
    r = repair_invented_endpoint(
        _decl("POST", "/api/auth/register"),
        producer_routes=[_route("POST", "account/register"),
                         _route("POST", "admin/register")],
    )
    assert r is None


def test_repair_falls_back_to_consumer_call_when_no_producer():
    r = repair_invented_endpoint(
        _decl("POST", "/api/auth/register"),
        consumer_calls=[_call("POST", "account/register")],
    )
    assert r is not None and r.source == "invented_repaired_consumer"


def test_repair_never_raises_on_junk():
    assert repair_invented_endpoint(None) is None


def test_repair_refuses_cross_resource_graft_on_generic_verb():
    # prod spec_7f9dae98 (2026-07-06): a NEW `/api/coupons/validate` must NOT be
    # grafted onto the sole same-verb route `/api/scorm/settings/validate`.
    # `validate` is a generic verb and the resources (coupons vs scorm/settings)
    # don't overlap → the endpoint is genuinely new and is KEPT (returns None,
    # the executor creates it). This is the root fix, not a semantic band-aid.
    r = repair_invented_endpoint(
        _decl("POST", "/api/coupons/validate"),
        producer_routes=[_route("POST", "/api/scorm/settings/validate")],
    )
    assert r is None
    # Same trap with another generic verb.
    r2 = repair_invented_endpoint(
        _decl("POST", "/api/coupons/apply"),
        producer_routes=[_route("POST", "/api/scorm/settings/apply")],
    )
    assert r2 is None


def test_repair_still_grounds_generic_verb_within_same_resource():
    # Same generic verb BUT the RESOURCE (`coupons`) overlaps → genuine drift
    # (missing /api prefix), so the repair still fires.
    r = repair_invented_endpoint(
        _decl("POST", "/coupons/validate"),
        producer_routes=[_route("POST", "/api/coupons/validate")],
    )
    assert r is not None and r.path.endswith("coupons/validate")


def test_repair_distinctive_verb_unaffected_by_generic_guard():
    # `register` is NOT a generic verb, so the documented cross-namespace repair
    # (auth/register -> account/register) is untouched by the guard.
    r = repair_invented_endpoint(
        _decl("POST", "/api/auth/register"),
        producer_routes=[_route("POST", "account/register")],
    )
    assert r is not None and r.path.endswith("account/register")
