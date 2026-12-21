"""test_producer_completeness — FORCE the producer to build the endpoint.

route_lock deliberately skips a producer that emitted NOTHING; this closes that
gap (spec_d70647e5: backend built 0 of 6 endpoints, shipped completed). These pin
the pure comparison (built vs missing) + the directive + the shadow/strict gate.
"""
import time
from types import SimpleNamespace as _F

from v2.contracts import producer_completeness as pc

_NOW = time.time()
_FRESH_TS = _NOW - 3600          # 1h old → fresh (well inside the 72h TTL)
_STALE_TS = _NOW - 270 * 86400   # ~9 months old → NOT fresh (ghost row)


def _fact(method, url):
    return _F(method=method, url=url)


def _row(method, path, indexed_at=_FRESH_TS):
    """An atlas producer-route row: `producer_routes_for` emits `indexed_at` (no
    `fresh` key); the guard stamps freshness itself. Default FRESH so a row counts
    only when it is both fresh AND method/shape-equal."""
    r = {"method": method, "path": path}
    if indexed_at is not None:
        r["indexed_at"] = indexed_at
    return r


def test_built_true_when_a_route_agrees():
    assert pc._built(("GET", "/v1/users"), [_fact("GET", "/v1/users")]) is True
    # method-equal, path suffix-tolerant via route_lock._routes_agree
    assert pc._built(("GET", "/v1/users"),
                     [_fact("POST", "/other"), _fact("GET", "/v1/users")]) is True


def test_built_false_when_nothing_or_wrong():
    assert pc._built(("GET", "/v1/users"), []) is False            # built nothing
    assert pc._built(("GET", "/v1/users"), [_fact("POST", "/v1/users")]) is False  # wrong method
    assert pc._built(("GET", "/v1/users"), [_fact("GET", "/v1/orders")]) is False  # wrong path


def test_redo_directive_names_the_missing_endpoints():
    d = pc.redo_directive([
        {"contract_id": "search_users", "method": "GET", "path": "/v1/users",
         "built": []},
        {"contract_id": "delete_user", "method": "DELETE", "path": "/v1/users/{id}",
         "built": ["POST /v1/x"]}])
    assert "CONTRACT_PRODUCER_MISSING" in d
    assert "GET /v1/users" in d and "DELETE /v1/users/{id}" in d
    assert "built NOTHING" in d              # the empty case is called out
    assert "search_users" in d and "delete_user" in d


def test_enforce_returns_directive_directly(monkeypatch):
    # direct enforcement: a missing endpoint always yields the re-do directive
    monkeypatch.setattr(pc, "find_missing_producer_endpoints",
                        lambda **k: [{"contract_id": "c", "method": "GET",
                                      "path": "/x", "built": []}])
    out = pc.enforce(session={}, todo={}, todo_result={"ok": True}, projects={})
    assert out and "CONTRACT_PRODUCER_MISSING" in out


def test_enforce_no_missing_is_none(monkeypatch):
    monkeypatch.setattr(pc, "find_missing_producer_endpoints", lambda **k: [])
    assert pc.enforce(session={}, todo={}, todo_result={"ok": True},
                      projects={}) is None


def test_enforce_ok_guard_skips_failed_todo(monkeypatch):
    # a todo that already FAILED is never scanned — its real error must survive
    called = {"n": 0}
    monkeypatch.setattr(pc, "find_missing_producer_endpoints",
                        lambda **k: called.__setitem__("n", called["n"] + 1) or
                        [{"contract_id": "c", "method": "GET", "path": "/x",
                          "built": []}])
    assert pc.enforce(session={}, todo={}, todo_result={"ok": False},
                      projects={}) is None
    assert called["n"] == 0  # scan never even ran


def test_enforce_over_budget_stops_forcing(monkeypatch):
    # a genuine miss, but past the re-do budget → stop forcing (no loop)
    monkeypatch.setattr(pc, "find_missing_producer_endpoints",
                        lambda **k: [{"contract_id": "c", "method": "GET",
                                      "path": "/x", "built": []}])
    tr = {"ok": True}
    assert pc.enforce(session={}, todo={}, todo_result=tr, projects={},
                      attempt_no=pc._MAX_REDOS) is not None      # within budget
    assert pc.enforce(session={}, todo={}, todo_result=tr, projects={},
                      attempt_no=pc._MAX_REDOS + 1) is None      # past budget


def test_producer_facts_no_adapter_flags_had_adapter_false():
    # a diff with no recognized language → had_adapter False (caller LOUD-skips)
    facts, had = pc._producer_facts({"README.md": "x", "notes.txt": "y"})
    assert facts == [] and had is False


# ── Repo-existence guard (spec_58a6b9aa: modify-existing-endpoint FP) ──────
#
# The CONTRACT_PRODUCER_MISSING gate sees ONLY the todo's diff. A spec that fixes
# the LOGIC of an endpoint that ALREADY EXISTS (route decl outside the hunk) builds
# no NEW route signature → `_built()` is False → the gate falsely demands a "new
# build" and burns redos (spec_58a6b9aa: GET /api/report/grantedcertificates/{id}
# already served in v1API; the fix only joined user→email). The guard consults the
# producer repo before flagging: a route that VERIFIABLY exists is not missing.

_PROJECTS = {"projA": {"id": "projA", "workspace_id": "wsA", "tenant_id": "t1"}}


def _patch_routes(monkeypatch, rows):
    """Stub atlas.db.producer_routes_for with a fixed served-route list."""
    import atlas.db as _adb
    monkeypatch.setattr(_adb, "producer_routes_for",
                        lambda *a, **k: list(rows), raising=True)


def test_route_exists_in_repo_true_for_preexisting(monkeypatch):
    # spec_58a6b9aa shape: the contract's canonical route is ALREADY served
    # (same controller+action, base/version-folded, FRESH, method-equal GET==GET)
    # → exists → NOT missing.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}")])
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is True


def test_route_exists_in_repo_false_for_genuinely_absent(monkeypatch):
    # the producer serves a DIFFERENT resource → the declared route is genuinely
    # new → NOT found in repo → the gate must still flag.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/otherthing/{id}")])
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_route_exists_in_repo_rejects_stale_ghost_row(monkeypatch):
    # P1-A (fable repro A): a ~9-month-old row for the EXACT route (same method,
    # same path) — a DELETED/RENAMED route's stale ghost. Not fresh → NOT trusted
    # → the gate STILL FLAGS (returns False). A no-timestamp row is also stale.
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}", indexed_at=_STALE_TS)])
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}", indexed_at=None)])
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_route_exists_in_repo_rejects_wrong_method(monkeypatch):
    # P1-B (fable repro B): repo serves only GET /x; contract needs POST /x. A
    # suppression at least as strict as `_built` must require method equality — an
    # existing GET must NOT suppress a POST contract (405 class). → still flags.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}")])
    canonical = ("POST", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_route_exists_in_repo_rejects_param_shape_skew(monkeypatch):
    # P2 (fable repro C): repo serves GET /orders/{id} (item); contract needs
    # POST /orders (list/collection). Method AND param-shape differ → still flags.
    _patch_routes(monkeypatch, [_row("GET", "api/orders/{id}")])
    canonical = ("POST", "/api/orders")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False
    # even same-method list vs item must NOT fold (shape-only skew still flags).
    _patch_routes(monkeypatch, [_row("GET", "api/orders/{id}")])
    assert pc._route_exists_in_repo(("GET", "/api/orders"), "projA",
                                    _PROJECTS, "t1") is False


def test_route_exists_in_repo_fail_safe_on_lookup_error(monkeypatch):
    # atlas lookup RAISES (stale/down) → fail-safe to False → still flags.
    import atlas.db as _adb
    def _boom(*a, **k):
        raise RuntimeError("atlas down")
    monkeypatch.setattr(_adb, "producer_routes_for", _boom, raising=True)
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_route_exists_in_repo_fail_safe_on_empty_atlas(monkeypatch):
    # cold atlas (no rows) → cannot confirm existence → False → still flags.
    _patch_routes(monkeypatch, [])
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_route_exists_in_repo_fail_safe_unknown_project(monkeypatch):
    # project not in the projects dict → no workspace_id → cannot verify → False.
    _patch_routes(monkeypatch,
                  [{"method": "GET", "path": "api/report/grantedcertificates/{id}"}])
    canonical = ("GET", "/api/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "ghost", _PROJECTS, "t1") is False
    # no tenant_id → also cannot verify (fail-safe).
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "") is False


def test_route_exists_in_repo_folds_proj_prefix_and_api(monkeypatch):
    # normalization reuse: the atlas path carries NO proj_<hex>/<label>/ prefix
    # (it is a per-project enumerator), and base/api/version tokens fold — so a
    # contract `/api/v1/report/grantedcertificates/{x}` matches a FRESH, METHOD-
    # EQUAL served `report/grantedcertificates/{id}`. Same path matcher as
    # grounding (no activatet regression).
    _patch_routes(monkeypatch,
                  [_row("GET", "report/grantedcertificates/{id}")])
    canonical = ("GET", "/api/v1/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is True


def test_route_exists_in_repo_wrong_verb_not_suppressed(monkeypatch):
    # FLIPPED (fable FN-B): previously this path folded a verb-skew row to True
    # ("method-agnostic by design"). That is TOO LOOSE for a safety gate — an
    # existing POST route must NOT suppress a GET contract (or the gate ships a
    # 405 with no downstream net). Same fresh, path-equal row, WRONG method →
    # NOT suppressed → still flagged.
    _patch_routes(monkeypatch,
                  [_row("POST", "report/grantedcertificates/{id}")])
    canonical = ("GET", "/api/v1/report/grantedcertificates/{certificateId}")
    assert pc._route_exists_in_repo(canonical, "projA", _PROJECTS, "t1") is False


def test_judge_scope_skips_preexisting_route(monkeypatch):
    # INTEGRATION (spec_58a6b9aa STILL works): a producer contract whose diff built
    # NO matching route, but a FRESH, method-equal (GET==GET) route EXISTS in the
    # repo → guard suppresses → NO missing row, NO redo.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}")])
    contract = {"id": "cert_report", "type": "http_api",
                "endpoint": {"method": "GET",
                             "path": "/api/report/grantedcertificates/{certificateId}"}}
    # diff facts built an UNRELATED route (mirrors spec_58a6b9aa: other code changed)
    facts = [_fact("GET", "/api/report/otherthing/{id}")]
    out = pc._judge_scope([contract], facts, "spec58a6", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=True)
    assert out == []                                   # NOT producer-missing


def test_judge_scope_still_flags_genuine_missing(monkeypatch):
    # PRECISION: route NOT built in the diff AND NOT served in the repo → the gate
    # MUST still flag it (the cross-project broken-feature class the gate exists
    # for). Guard on, but repo lookup finds a different resource.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/otherthing/{id}")])
    contract = {"id": "cert_report", "type": "http_api",
                "endpoint": {"method": "GET",
                             "path": "/api/report/grantedcertificates/{certificateId}"}}
    facts = [_fact("GET", "/api/report/otherthing/{id}")]
    out = pc._judge_scope([contract], facts, "spec58a6", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=True)
    assert len(out) == 1 and out[0]["path"].endswith("grantedcertificates/{certificateId}")


def test_judge_scope_flags_wrong_method_despite_path_match(monkeypatch):
    # fable repro B (end-to-end): the repo serves GET /x but the contract needs
    # POST /x. The verb-agnostic suppression would have hidden this → shipped 405.
    # Now method must agree → the genuine missing POST producer STILL flags.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}")])
    contract = {"id": "cert_report", "type": "http_api",
                "endpoint": {"method": "POST",
                             "path": "/api/report/grantedcertificates/{certificateId}"}}
    facts = [_fact("GET", "/api/report/otherthing/{id}")]
    out = pc._judge_scope([contract], facts, "spec58a6", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=True)
    assert len(out) == 1 and out[0]["method"] == "POST"


def test_judge_scope_flags_param_shape_skew(monkeypatch):
    # fable repro C (end-to-end): repo serves GET /orders/{id} (item), contract
    # needs POST /orders (list). Method + shape differ → genuine missing → flags.
    _patch_routes(monkeypatch, [_row("GET", "api/orders/{id}")])
    contract = {"id": "orders_create", "type": "http_api",
                "endpoint": {"method": "POST", "path": "/api/orders"}}
    facts = [_fact("GET", "/api/other")]
    out = pc._judge_scope([contract], facts, "specorders", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=True)
    assert len(out) == 1 and out[0]["path"] == "/api/orders"


def test_judge_scope_flags_stale_ghost_row(monkeypatch):
    # fable repro D (end-to-end): a STALE GET row + a POST contract. Stale → not
    # fresh → not trusted (and method skew too) → the missing row is emitted.
    _patch_routes(monkeypatch,
                  [_row("GET", "api/report/grantedcertificates/{id}", indexed_at=_STALE_TS)])
    contract = {"id": "cert_report", "type": "http_api",
                "endpoint": {"method": "POST",
                             "path": "/api/report/grantedcertificates/{certificateId}"}}
    facts = [_fact("GET", "/api/report/otherthing/{id}")]
    out = pc._judge_scope([contract], facts, "spec58a6", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=True)
    assert len(out) == 1 and out[0]["method"] == "POST"


def test_judge_scope_guard_off_restores_old_behavior(monkeypatch):
    # reversibility: guard OFF → the pre-guard behavior (flag even a pre-existing
    # route) is exactly restored — the lookup is never consulted.
    import atlas.db as _adb
    def _boom(*a, **k):
        raise AssertionError("lookup must not run when guard is off")
    monkeypatch.setattr(_adb, "producer_routes_for", _boom, raising=True)
    contract = {"id": "cert_report", "type": "http_api",
                "endpoint": {"method": "GET",
                             "path": "/api/report/grantedcertificates/{certificateId}"}}
    facts = [_fact("GET", "/api/report/otherthing/{id}")]
    out = pc._judge_scope([contract], facts, "spec58a6", "projA", 0,
                          projects=_PROJECTS, tenant_id="t1", guard_on=False)
    assert len(out) == 1                               # old behavior: flagged
