"""Every FastAPI route must make an explicit, reviewed auth decision (W1).

The real-app check builds main.app in a SUBPROCESS: importing main needs a
DATABASE_URL (config.py exits without one) and attempts a schema init, and the
unit job runs with DATABASE_URL unset. The subprocess gets a dummy,
unreachable DSN, so no database is touched and this process's module state
(config / db singletons) is not polluted for the rest of the suite.

Fails, listing METHOD path (handler), when:
  * a route has no auth dependency and is not in security/route_auth_registry.py
  * a registry entry is stale (route gone, or it gained an auth dependency)
  * an in-handler-auth / webhook-signed entry names a verifier the handler
    never calls
  * an /api/admin/* or /api/ops/* route is on anything weaker than
    verify_super_admin and is not in TENANT_SCOPED_ADMIN
  * an unauthenticated route shadows an authenticated twin registered later
KNOWN_GAPS are tolerated but printed (and emitted as a warning) on every run.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import pathlib
import subprocess
import sys
import time
import warnings
from urllib.parse import urlencode

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request, WebSocket
from fastapi.testclient import TestClient

from security import route_auth_registry as reg
from security.route_auth_audit import audit, collect_routes, handler_uses_verifier

pytestmark = pytest.mark.unit

AGENT_DIR = pathlib.Path(__file__).resolve().parents[1]


# ── the real app ──────────────────────────────────────────────────────────

def _audit_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        # Unreachable on purpose: config.py requires a value, nothing may connect.
        "DATABASE_URL": "postgresql://route-audit:unused@127.0.0.1:9/route_audit",
        "SQUADCODE_ENV": "test",
        "AWS_EC2_METADATA_DISABLED": "true",  # no IMDS probing for Secrets Manager
        "PYTHONDONTWRITEBYTECODE": "1"
    })
    for k, v in (("ADMIN_WEB_TOKEN", "route-audit"), ("INTERNAL_WA_SECRET", "route-audit"),
                 ("CORS_ORIGINS", "http://localhost")):
        if not env.get(k):
            env[k] = v
    return env


@pytest.fixture(scope="module")
def real_app_report(tmp_path_factory):
    out = tmp_path_factory.mktemp("route_auth") / "report.json"
    proc = subprocess.run(
        [sys.executable, "-m", "security.route_auth_audit", "--out", str(out)],
        cwd=str(AGENT_DIR), env=_audit_env(), capture_output=True, text=True, timeout=180,
    )
    if not out.exists():
        pytest.fail("could not build main.app for the route-auth audit "
                    f"(exit {proc.returncode}):\n{proc.stderr[-4000:]}")
    return json.loads(out.read_text(encoding="utf-8"))


def test_every_route_has_an_explicit_auth_decision(real_app_report):
    rep = real_app_report
    summary = f"{rep['total']} routes: " + ", ".join(f"{k}={v}" for k, v in rep["by_category"].items())
    print("\n[route-auth] " + summary)
    for gap in rep["known_gaps"]:
        print("[route-auth] KNOWN GAP: " + gap)
        warnings.warn("route-auth KNOWN GAP: " + gap, stacklevel=1)
    assert rep["total"] > 500, summary  # sanity: the whole app was walked
    assert not rep["violations"], (
        "Route auth audit failed. Add an auth dependency (verify_admin_token / verify_super_admin / ...) "
        "or a reviewed entry in services/agent/security/route_auth_registry.py:\n  "
        + "\n  ".join(rep["violations"])
    )


def test_known_gaps_stay_visible_and_small(real_app_report):
    # The tolerated list may only shrink; growing it needs a deliberate edit here.
    # W1 small-items closed the last three (grafana webhook, /ws/missions, /metrics).
    assert len(real_app_report["known_gaps"]) == len(reg.KNOWN_GAPS) == 0


def test_get_current_user_is_not_counted_as_an_auth_dependency():
    # It returns None for anonymous callers instead of raising.
    assert "api.auth.get_current_user" not in reg.AUTH_DEPENDENCIES


# ── the audit logic, on small synthetic apps (fast, no main import) ──────

def gate_session(request: Request):
    return None


def gate_super(request: Request):
    return None


def check_token(request: Request):
    return None


AUTH = {f"{__name__}.gate_session": "session", f"{__name__}.gate_super": "super"}
H = __name__ + "."


def _run(app, registry=(), gaps=(), tenant_scoped=None):
    return audit(collect_routes(app.routes), list(registry), list(gaps), auth_dependencies=AUTH,
                 tenant_scoped_admin=tenant_scoped or {}, super_verifiers=frozenset({"gate_super"}))


def _entry(methods, path, handler, category="public", verifier="", **kw):
    return reg.RouteAuth(methods, path, H + handler, category, "test reason", verifier, **kw)


def test_unregistered_unauthenticated_route_fails():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/open")
    def open_route():
        return {}

    rep = _run(app)
    assert any("GET /api/open" in v and "not in" in v for v in rep["violations"]), rep


def test_dependency_found_in_nested_and_router_level_dependants():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    def wrapper(_=Depends(gate_session)):
        return None

    @app.get("/api/nested")
    def nested(_=Depends(wrapper)):
        return {}

    r = APIRouter(dependencies=[Depends(gate_session)])

    @r.get("/api/router-level")
    def router_level():
        return {}

    app.include_router(r)
    rep = _run(app)
    assert rep["violations"] == []
    assert rep["by_category"] == {"dependency:session": 2}


def test_non_auth_dependency_does_not_count():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    def get_db():
        return None

    @app.get("/api/db-only")
    def db_only(_=Depends(get_db)):
        return {}

    assert any("GET /api/db-only" in v for v in _run(app)["violations"])


def test_stale_registry_entry_fails():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    rep = _run(app, [_entry("GET", "/gone", "gone")])
    assert any("stale registry entry" in v and "GET /gone" in v for v in rep["violations"])


def test_registry_entry_for_authenticated_route_fails():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/x", dependencies=[Depends(gate_session)])
    def x():
        return {}

    rep = _run(app, [_entry("GET", "/api/x", "test_registry_entry_for_authenticated_route_fails.<locals>.x")])
    assert any("now has an auth dependency" in v for v in rep["violations"]), rep


def test_in_handler_verifier_must_really_be_called():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/checked")
    def checked(request: Request):
        check_token(request)
        return {}

    @app.get("/api/unchecked")
    def unchecked(request: Request):
        # check_token(request)  <- a comment does not count
        return {"note": "check_token"}

    @app.post("/hook")
    def hook(request: Request):
        return os.getenv("HOOK_SECRET") == request.headers.get("x")

    loc = "test_in_handler_verifier_must_really_be_called.<locals>."
    rep = _run(app, [
        _entry("GET", "/api/checked", loc + "checked", "in-handler-auth", "check_token"),
        _entry("GET", "/api/unchecked", loc + "unchecked", "in-handler-auth", "check_token"),
        _entry("POST", "/hook", loc + "hook", "webhook-signed", "env:HOOK_SECRET"),
    ])
    assert rep["violations"] == [
        f"GET /api/unchecked ({H}{loc}unchecked) is registered as in-handler-auth via 'check_token', "
        "but the handler never calls/references it"
    ]


def test_verifier_matching_handles_aliases():
    def h(request):
        import hmac as _h
        return _h.compare_digest("a", "b")

    assert handler_uses_verifier(h, "compare_digest")
    assert handler_uses_verifier(h, "hmac.compare_digest")
    assert not handler_uses_verifier(h, "verify_signature")
    assert not handler_uses_verifier(None, "x")


def test_admin_routes_need_super_admin_unless_tenant_scoped():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/admin/weak", dependencies=[Depends(gate_session)])
    def weak():
        return {}

    @app.get("/api/admin/strong", dependencies=[Depends(gate_super)])
    def strong():
        return {}

    @app.get("/api/admin/queue", dependencies=[Depends(gate_session)])
    def queue():
        return {}

    @app.get("/api/ops/inline")
    def inline(request: Request):
        check_token(request)
        return {}

    @app.get("/api/ops/public")
    def public():
        return {}

    loc = "test_admin_routes_need_super_admin_unless_tenant_scoped.<locals>."
    rep = _run(app, [
        _entry("GET", "/api/ops/inline", loc + "inline", "in-handler-auth", "check_token"),
        _entry("GET", "/api/ops/public", loc + "public", "public"),
    ], tenant_scoped={("GET", "/api/admin/queue"): "tenant filtered"})
    bad = sorted(v.split(" (")[0] for v in rep["violations"])
    assert bad == ["GET /api/admin/weak", "GET /api/ops/inline", "GET /api/ops/public"], rep["violations"]


def test_unauthenticated_route_shadowing_authenticated_twin_fails():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/missions")
    def shadow():
        return []

    @app.get("/api/missions", dependencies=[Depends(gate_session)])
    def real():
        return []

    loc = "test_unauthenticated_route_shadowing_authenticated_twin_fails.<locals>."
    rep = _run(app, [_entry("GET", "/api/missions", loc + "shadow")])
    assert len(rep["violations"]) == 1 and "shadows the authenticated" in rep["violations"][0], rep


def test_v1_alias_websocket_and_mount_are_classified():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/api/thing")
    def thing():
        return {}

    app.add_api_route("/api/v1/thing", thing, methods=["GET"])

    @app.websocket("/ws/feed")
    async def feed(ws: WebSocket):
        await ws.close()

    sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @sub.get("/inner")
    def inner():
        return {}

    app.mount("/sub", sub)
    loc = "test_v1_alias_websocket_and_mount_are_classified.<locals>."
    routes = collect_routes(app.routes)
    assert {(r.methods, r.path) for r in routes} == {
        ("GET", "/api/thing"), ("GET", "/api/v1/thing"), ("WS", "/ws/feed"), ("GET", "/sub/inner")}
    rep = _run(app, [_entry("GET", "/api/thing", loc + "thing"), _entry("GET", "/sub/inner", loc + "inner")],
               [_entry("WS", "/ws/feed", loc + "feed", "known-gap", fix="gate it")])
    assert rep["violations"] == []
    assert rep["by_category"] == {"known-gap": 1, "public": 3}
    assert len(rep["known_gaps"]) == 1 and "gate it" in rep["known_gaps"][0]


def test_registry_entries_are_well_formed():
    rep = audit([], reg.ROUTE_REGISTRY, reg.KNOWN_GAPS)
    # With no routes everything is stale; nothing else may be wrong.
    assert all(v.startswith("stale") for v in rep["violations"]), [
        v for v in rep["violations"] if not v.startswith("stale")]


# ── regressions for the routes fixed in W1 (no DB) ────────────────────────

SESSIONS = {"s-customer": {"email": "c@acme.example", "tenant_id": "t_acme"}}


@pytest.fixture()
def admin_client(monkeypatch):
    monkeypatch.delenv("ADMIN_WEB_TOKEN", raising=False)
    import api.admin as admin
    import api.auth
    monkeypatch.setattr(api.auth, "get_session", lambda tok: SESSIONS.get(tok))
    # S1: these sessions model tenant OWNERS (no DB in unit tests).
    import security.admin_roles as _ar
    _ar.clear_cache()
    monkeypatch.setattr(_ar, "_lookup_tenant_role", lambda uid, tid, email: "owner")
    app = FastAPI()
    app.include_router(admin.router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", ["/api/stats/roi", "/api/dashboard", "/api/workspaces/w1/setup/stream"])
@pytest.mark.parametrize("cookie", [None, "garbage-not-a-session"])
def test_previously_open_routes_reject_anonymous_and_bogus_session(admin_client, path, cookie):
    if cookie:
        admin_client.cookies.set("session", cookie)
    assert admin_client.get(path).status_code == 401


def test_roi_scopes_a_customer_session_to_its_tenant(admin_client, monkeypatch):
    import stats.tracker
    seen = {}
    monkeypatch.setattr(stats.tracker, "get_period_stats",
                        lambda period, tenant_id=None: seen.update(period=period, tenant=tenant_id) or {"ok": 1})
    admin_client.cookies.set("session", "s-customer")
    r = admin_client.get("/api/stats/roi?period=month")
    assert r.status_code == 200, r.text
    assert seen == {"period": "month", "tenant": "t_acme"}


def _slack_sign(secret: str, ts: str, body: bytes) -> str:
    base = f"v0:{ts}:{body.decode()}".encode()
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


