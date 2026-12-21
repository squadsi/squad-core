"""Contract enforcement audit (2026-09-06) — group "specgen-grounding" (PR #461).

Pins the spec-gen side of the contract system: the shape a contract has at
lock time and how its endpoint is grounded against atlas evidence.

  1. lock-on-validate canonicalization (v2/contracts/canon.py): type
     defaulted, boundary folded into endpoint, method upper-cased, path
     pre-normalized (`:id`, `{id:int}`, trailing slash) instead of rejected;
     `_ground_contracts` grounds every schema._HTTP_TYPES type.
  2. repair_invented_endpoint: adopts the REAL route's method, never grafts a
     different path under a verb it does not serve, never grafts across
     resources; a rewrite is stamped `grounding="repaired"` +
     `declared_endpoint`.
  3. _best_match dedupes (method, cmp_key) so casing variants / identical
     rows never turn a real route into "invented".
  4. duplicate-endpoint detection keyed on (METHOD, folded path); spec-gen
     merges same-endpoint duplicates (first id, consumers unioned).
  5. _ground_contracts: one bad contract dict is logged + skipped; the import
     failure is logged; a one-sided atlas outage is unverifiable, not invented.
  6. the bug-report low-confidence bypass still scrubs labels + grounds.
"""
from __future__ import annotations

import inspect

import pytest

from v2.agents import spec_generator as sg
from v2.contracts import canon, grounding, schema
from v2.contracts.resolve import (
    _best_match,
    _rows,
    grounding_status,
    repair_invented_endpoint,
    resolve_endpoint,
)

pytestmark = pytest.mark.unit


# ── fixtures ──────────────────────────────────────────────────────────────
def _spec(contracts: list[dict]) -> dict:
    """Minimal valid 2-project spec for _validate_spec_json."""
    return {
        "intent": "Add a thing",
        "scope_hint": "multi_project",
        "request_type": "work",
        "projects": {
            "proj_backend": {"role": "edit", "why": "api", "expected_change": "x",
                             "reference_value": ""},
            "proj_frontend": {"role": "edit", "why": "ui", "expected_change": "y",
                              "reference_value": ""},
        },
        "todos": [
            {"title": "Backend: add endpoint", "description": "Add the endpoint.",
             "edit_project_ids": ["proj_backend"], "todo_type": "code_change"},
            {"title": "Frontend: call endpoint", "description": "Wire the UI.",
             "edit_project_ids": ["proj_frontend"], "todo_type": "code_change"},
        ],
        "contracts": contracts,
        "dag": [],
    }


def _contract(cid="c1", method="POST", path="/v1/things", **extra) -> dict:
    c = {
        "id": cid, "transport": "http",
        "endpoint": {"method": method, "path": path},
        "response_status": 201,
        "producer": {"project_id": "proj_backend", "todo_idx": 0},
        "consumers": [{"project_id": "proj_frontend", "todo_idx": 1}],
    }
    c.update(extra)
    return c


def _ground_env(monkeypatch, routes=None, calls=None, *, routes_raise=False, calls_raise=False):
    """Wire the atlas + registry + freshness seams the way the existing
    grounding tests do (atlas.db.* attributes are read at call time)."""
    def _routes(*a, **k):
        if routes_raise:
            raise RuntimeError("atlas down")
        return list(routes or [])

    def _calls(*a, **k):
        if calls_raise:
            raise RuntimeError("atlas down")
        return list(calls or [])
    monkeypatch.setattr("atlas.db.producer_routes_for", _routes)
    monkeypatch.setattr("atlas.db.http_calls_for", _calls)
    monkeypatch.setattr("v2.contracts.contract_registry.find_producers_for_endpoint",
                        lambda *a, **k: [])
    monkeypatch.setattr(sg, "_route_fresh", lambda *a, **k: True)


def _parsed(contracts: list) -> dict:
    return {"contracts": contracts, "todos": [{"title": "backend"}, {"title": "frontend"}],
            "coverage": []}


def _gc(cid, ctype, method, path) -> dict:
    return {"id": cid, "type": ctype, "endpoint": {"method": method, "path": path},
            "producer": {"todo_idx": 0, "project_id": "proj_backend"},
            "consumers": [{"todo_idx": 1, "project_id": "proj_frontend"}]}


# ── 1. lock-on-validate canonicalization ──────────────────────────────────
@pytest.mark.parametrize("raw,want", [
    ("/v1/users/:id", "/v1/users/{id}"),
    ("/v1/users/:id/orders/:orderId", "/v1/users/{id}/orders/{orderId}"),
    ("/v1/users/{id:int}", "/v1/users/{id}"),
    ("/v1/users/{id:guid}/x", "/v1/users/{id}/x"),
    ("/v1/users/{id?}", "/v1/users/{id}"),
    ("/v1/users/{id{int}}", "/v1/users/{id}"),          # legacy nested extractor shape
    ("/v1/users/<int:id>", "/v1/users/{id}"),
    ("/v1/users/", "/v1/users"),
    ("v1/users", "/v1/users"),
    ("  /v1/filterCourses  ", "/v1/filterCourses"),      # case preserved
    ("/", "/"),
    ("", ""),
])
def test_normalize_path_folds_the_shapes_extractors_already_fold(raw, want):
    assert canon.normalize_path(raw) == want


def test_canonicalize_defaults_type_uppercases_method_and_folds_boundary():
    c = {"id": "c", "endpoint": {"method": "get", "path": "/old"},
         "boundary": {"method": "post", "path": "/v1/users/:id/", "auth": {"type": "bearer"}},
         "producer": {"project_id": "b", "todo_idx": 0}, "consumers": []}
    out = canon.canonicalize_contract(c)
    assert out["type"] == "http_api"
    # boundary wins the disagreement (it is what Contract.from_dict trusted)
    # and the endpoint becomes the single canonical source of truth.
    assert out["endpoint"] == {"method": "POST", "path": "/v1/users/{id}"}
    # boundary carried `auth` → kept, but SYNCED to the canonical endpoint.
    assert out["boundary"]["method"] == "POST" and out["boundary"]["path"] == "/v1/users/{id}"
    assert out["boundary"]["auth"] == {"type": "bearer"}
    assert c["endpoint"] == {"method": "get", "path": "/old"}, "input must not be mutated"


def test_canonicalize_drops_a_boundary_that_only_duplicates_the_endpoint():
    out = canon.canonicalize_contract(
        {"id": "c", "type": "http_api", "boundary": {"method": "POST", "path": "/v1/x"}})
    assert out["endpoint"] == {"method": "POST", "path": "/v1/x"}
    assert "boundary" not in out


def test_canonicalize_boundary_without_method_path_does_not_blank_the_endpoint():
    # Contract.from_dict defaulted such a boundary to GET / and shadowed the
    # real endpoint; canonical form keeps the endpoint and syncs the boundary.
    out = canon.canonicalize_contract(
        {"id": "c", "endpoint": {"method": "delete", "path": "/v1/x/:id"},
         "boundary": {"auth": {"type": "bearer"}}})
    assert out["endpoint"] == {"method": "DELETE", "path": "/v1/x/{id}"}
    assert out["boundary"]["method"] == "DELETE" and out["boundary"]["path"] == "/v1/x/{id}"


def test_canonicalize_leaves_non_http_types_and_junk_alone():
    dto = {"id": "d", "type": "shared_dto", "producer": {"project_id": "b", "todo_idx": 0}}
    assert canon.canonicalize_contract(dto) == dto
    assert canon.canonicalize_contract("junk") == "junk"
    assert canon.canonicalize_contracts(None) is None


def test_validate_spec_json_accepts_and_persists_canonical_shape():
    spec = _spec([_contract(method="post", path="/v1/things/:id/")])
    del spec["contracts"][0]["transport"]
    ok, reason = sg._validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok, reason
    c = spec["contracts"][0]
    assert c["type"] == "http_api"                       # persisted, not just defaulted in memory
    assert c["endpoint"] == {"method": "POST", "path": "/v1/things/{id}"}
    assert c["status"] == "locked"


def test_validate_spec_json_still_rejects_a_genuinely_bad_path():
    spec = _spec([_contract(path="/v1/things/*")])
    ok, reason = sg._validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok and "*" in reason


def test_ground_contracts_grounds_every_http_type_not_only_http_api(monkeypatch):
    src = inspect.getsource(sg._ground_contracts)
    assert "_HTTP_TYPES" in src and '!= "http_api"' not in src
    _ground_env(monkeypatch, routes=[{"method": "POST", "path": "/api/settings/other",
                                      "indexed_at": None}])
    parsed = _parsed([
        _gc("fs", "frontend_service", "GET", "/api/settings/other"),
        _gc("wh", "webhook", "GET", "/api/settings/other"),
        _gc("gc", "generated_client", "GET", "/api/settings/other"),
        {**_gc("dto", "shared_dto", "GET", "/api/settings/other")},
    ])
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    for c in parsed["contracts"][:3]:
        assert c["endpoint"]["method"] == "POST", c["id"]       # method drift corrected
        assert c.get("grounding") == "repaired" and c["declared_endpoint"] == {
            "method": "GET", "path": "/api/settings/other"}
    assert parsed["contracts"][3]["endpoint"]["method"] == "GET"  # non-HTTP type untouched
    assert "grounding" not in parsed["contracts"][3]


# ── 2. repair_invented_endpoint ───────────────────────────────────────────
def test_repair_adopts_the_real_routes_method_on_a_path_equivalent_match():
    r = repair_invented_endpoint(
        {"method": "GET", "path": "/api/coupons/redeem"},
        producer_routes=[{"method": "POST", "path": "/api/coupons/redeem", "fresh": True}])
    assert r is not None and (r.method, r.path) == ("POST", "/api/coupons/redeem")


def test_repair_never_grafts_a_different_path_under_a_verb_it_does_not_serve():
    # prod spec_3eb1b632 shape with the WRONG verb: the old code returned
    # `GET /account/register` — a route no server serves (a second invention).
    r = repair_invented_endpoint(
        {"method": "GET", "path": "/api/auth/register"},
        producer_routes=[{"method": "POST", "path": "account/register", "fresh": True}])
    assert r is None
    # same-method match among the variants → graft with THAT method
    r = repair_invented_endpoint(
        {"method": "POST", "path": "/api/auth/register"},
        producer_routes=[{"method": "GET", "path": "account/register", "fresh": True},
                         {"method": "POST", "path": "account/register", "fresh": True}])
    assert r is not None and (r.method, r.path) == ("POST", "/account/register")
    # no declared method → adopt the route's, never invent one
    r = repair_invented_endpoint(
        {"method": "", "path": "/api/auth/register"},
        producer_routes=[{"method": "PUT", "path": "account/register", "fresh": True}])
    assert r is not None and r.method == "PUT"


def test_repair_requires_resource_overlap_unconditionally():
    # Last segment `v1` is scaffolding (not a resource): billing vs scorm share
    # NO resource → refuse, even though the token is unique and same-verb.
    r = repair_invented_endpoint(
        {"method": "GET", "path": "/billing/v1"},
        producer_routes=[{"method": "GET", "path": "/scorm/v1", "fresh": True}])
    assert r is None
    # A distinctive shared segment IS a resource overlap → still repairs.
    r = repair_invented_endpoint(
        {"method": "POST", "path": "/api/auth/register"},
        producer_routes=[{"method": "POST", "path": "account/register", "fresh": True}])
    assert r is not None and r.path.endswith("account/register")


def test_ground_contracts_stamps_declared_endpoint_and_repaired_on_rewrite(monkeypatch):
    _ground_env(monkeypatch, routes=[{"method": "POST", "path": "/account/register",
                                      "indexed_at": None}])
    parsed = _parsed([_gc("reg", "http_api", "POST", "/api/auth/register")])
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    c = parsed["contracts"][0]
    assert c["endpoint"] == {"method": "POST", "path": "/account/register"}
    assert c["grounding"] == "repaired"
    assert c["declared_endpoint"] == {"method": "POST", "path": "/api/auth/register"}


def test_stamp_rewrite_is_a_noop_when_nothing_changes_and_keeps_first_declared():
    c = {"id": "c"}
    ep = {"method": "GET", "path": "/v1/x"}
    grounding.stamp_rewrite(c, ep, method="get", path="/v1/x", source="producer_route")
    assert "grounding" not in c and "declared_endpoint" not in c
    grounding.stamp_rewrite(c, ep, method="POST", path="/v1/x", source="producer_route")
    grounding.stamp_rewrite(c, ep, method="PUT", path="/v1/y", source="both_agree")
    assert c["declared_endpoint"] == {"method": "GET", "path": "/v1/x"}   # the ORIGINAL
    assert ep == {"method": "PUT", "path": "/v1/y"} and c["grounding"] == "repaired"


# ── 3. _best_match dedupe ─────────────────────────────────────────────────
def test_best_match_dedupes_casing_variants_and_identical_rows():
    rows = _rows([
        {"method": "GET", "path": "/api/Users/{id}", "fresh": True},
        {"method": "GET", "path": "/api/users/{id}", "fresh": True},
        {"method": "GET", "path": "/api/users/{id}", "fresh": True},
    ], "path")
    from v2.contracts.resolve import _cmp_key
    m = _best_match(rows, "GET", _cmp_key("/api/users/{userId}"))
    assert m is not None and m[0] == "GET"
    res = resolve_endpoint({"method": "GET", "path": "/api/users/{userId}"},
                           producer_routes=[{"method": "GET", "path": "/api/Users/{id}", "fresh": True},
                                            {"method": "GET", "path": "/api/users/{id}", "fresh": True}])
    assert res.source == "producer_route"
    assert grounding_status({"method": "GET", "path": "/api/users/{userId}"},
                            producer_routes=[{"method": "GET", "path": "/api/Users/{id}", "fresh": True},
                                             {"method": "GET", "path": "/api/users/{id}", "fresh": True}],
                            ) == "grounded"


def test_best_match_still_refuses_a_real_method_ambiguity():
    rows = _rows([{"method": "GET", "path": "/v1/x", "fresh": True},
                  {"method": "POST", "path": "/v1/x", "fresh": True}], "path")
    from v2.contracts.resolve import _cmp_key
    assert _best_match(rows, "PUT", _cmp_key("/v1/x")) is None
    assert _best_match(rows, "POST", _cmp_key("/v1/x"))[0] == "POST"


# ── 4. duplicate detection / merge ────────────────────────────────────────
def test_validate_contracts_duplicate_key_is_method_plus_folded_path():
    c1 = schema.Contract.from_dict(_contract("a", "post", "/v1/Users/{id}"))
    c2 = schema.Contract.from_dict(_contract("b", "POST", "/v1/users/{userId}"))
    errors = schema.validate_contracts([c1, c2])
    assert any("Two contracts cannot share the same endpoint" in e for e in errors), errors
    c3 = schema.Contract.from_dict(_contract("c", "GET", "/v1/users/{userId}"))
    assert not any("cannot share" in e for e in schema.validate_contracts([c1, c3]))


def test_merge_duplicates_keeps_first_id_and_unions_consumers():
    a = _contract("a", "POST", "/v1/Users/{id}")
    b = _contract("b", "post", "/v1/users/{userId}",
                  consumers=[{"project_id": "proj_frontend", "todo_idx": 1},
                             {"project_id": "proj_mobile", "todo_idx": 2}])
    other = _contract("o", "GET", "/v1/users/{id}")
    merged, merges = canon.merge_duplicate_endpoints([canon.canonicalize_contract(x)
                                                      for x in (a, b, other)])
    assert [c["id"] for c in merged] == ["a", "o"]
    assert merged[0]["consumers"] == [{"project_id": "proj_frontend", "todo_idx": 1},
                                      {"project_id": "proj_mobile", "todo_idx": 2}]
    assert merges == [{"kept": "a", "dropped": "b", "method": "POST", "path": "/v1/users/{p}"}]


def test_validate_spec_json_merges_same_endpoint_contracts_instead_of_rejecting():
    spec = _spec([_contract("a", "POST", "/v1/things"),
                  _contract("b", "post", "/v1/things/",
                            consumers=[{"project_id": "proj_frontend", "todo_idx": 1}])])
    ok, reason = sg._validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok, reason
    assert [c["id"] for c in spec["contracts"]] == ["a"]
    assert spec["contracts"][0]["consumers"] == [{"project_id": "proj_frontend", "todo_idx": 1}]
    assert spec["contracts"][0]["status"] == "locked"


# ── 5. _ground_contracts resilience + outage semantics ───────────────────
def test_ground_contracts_one_bad_dict_does_not_lose_the_rest(monkeypatch):
    _ground_env(monkeypatch, routes=[{"method": "POST", "path": "/api/settings/other",
                                      "indexed_at": None}])
    bad = _gc("bad", "http_api", "GET", "/api/settings/other")
    bad["consumers"] = 7                       # iterating an int raises inside the body
    good = _gc("good", "http_api", "GET", "/api/settings/other")
    parsed = _parsed([bad, good])
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")   # must not raise
    assert parsed["contracts"][1]["endpoint"]["method"] == "POST"     # the rest still grounded
    src = inspect.getsource(sg._ground_contracts)
    assert "contract_ground_failed" in src and "contract_ground_import_failed" in src


def test_ground_contracts_logs_the_import_failure(monkeypatch):
    events: list = []

    class _L:
        def __getattr__(self, level):
            return lambda ev, **kw: events.append((level, ev, kw))
    monkeypatch.setattr("observability.logging.get_logger", lambda *a, **k: _L())
    monkeypatch.setitem(__import__("sys").modules, "v2.contracts.intent", None)  # import → ImportError
    parsed = _parsed([_gc("c", "http_api", "GET", "/v1/x")])
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    assert ("error", "contract_ground_import_failed") in [(e[0], e[1]) for e in events], events
    assert parsed["contracts"][0]["endpoint"] == {"method": "GET", "path": "/v1/x"}


def test_grounding_status_one_sided_outage_is_unverifiable_not_invented():
    decl = {"method": "GET", "path": "/v1/tickets"}
    calls = [{"method": "GET", "url": "/v1/other", "fresh": True}]
    # Re-pinned 2026-09-06 (audit/refutations): consumer calls alone never prove
    # a producer route is absent — invented needs fresh PRODUCER evidence.
    assert grounding_status(decl, consumer_calls=calls) == "unverifiable"
    assert grounding_status(decl, consumer_calls=calls, producer_atlas_ok=False) == "unverifiable"
    routes = [{"method": "GET", "path": "/v1/other", "fresh": True}]
    assert grounding_status(decl, producer_routes=routes, consumer_atlas_ok=False) == "unverifiable"
    # a side that MATCHES still grounds even when the other side is down
    assert grounding_status(decl, producer_routes=[{"method": "GET", "path": "/v1/tickets", "fresh": True}],
                            consumer_atlas_ok=False) == "grounded"


def test_ground_contracts_producer_atlas_outage_never_tags_invented(monkeypatch):
    _ground_env(monkeypatch, calls=[{"method": "GET", "url": "/v1/other"}], routes_raise=True)
    parsed = _parsed([_gc("t", "http_api", "GET", "/v1/tickets")])
    sg._ground_contracts(parsed, tenant_id="t1", workspace_id="w1")
    c = parsed["contracts"][0]
    assert c.get("grounding") != "invented"
    assert c["endpoint"] == {"method": "GET", "path": "/v1/tickets"}


def test_gather_atlas_evidence_reports_per_side_and_caches_the_failure():
    calls: list = []

    def _routes(*a, **k):
        calls.append("r")
        raise RuntimeError("down")
    c = _gc("c", "http_api", "GET", "/v1/x")
    failed: set = set()
    rc: dict = {}
    cc: dict = {}
    for _ in range(2):
        pr, cons, p_ok, c_ok = grounding.gather_atlas_evidence(
            c, tenant_id="t", workspace_id="w", routes_cache=rc, calls_cache=cc,
            atlas_failed=failed, routes_for=_routes,
            calls_for=lambda *a, **k: [{"method": "GET", "url": "/v1/y"}],
            fresh_fn=lambda *a: True, fresh_hours=72.0)
    assert calls == ["r"], "a failed project is not re-queried per contract"
    assert pr == [] and p_ok is False and c_ok is True
    assert cons == [{"method": "GET", "url": "/v1/y", "fresh": True}]


# ── 6. bug-report bypass still scrubs + grounds ──────────────────────────
def test_bug_report_bypass_runs_sanitize_and_ground_before_returning_ok():
    src = inspect.getsource(sg.generate_spec)
    i = src.index("confidence-gate BYPASS")
    block = src[i:src.index("return result", i)]
    assert "_sanitize_customer_labels(parsed)" in block
    assert "_ground_contracts(parsed, tenant_id, workspace_id)" in block
    assert 'result["low_atlas_grounding"] = True' in block
    # and the normal ok path still has them too (two call sites, same order)
    assert src.count("_ground_contracts(parsed, tenant_id, workspace_id)") == 2
