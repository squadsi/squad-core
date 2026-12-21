"""squad-core Admin UI backend: setup presets API, Today payload, super-admin gate."""
from __future__ import annotations

import contextlib
import sys
import types

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _app(monkeypatch):
    import api.setup as setup
    from api.admin import verify_super_admin
    from api.ops_audit import audited

    app = FastAPI()
    app.include_router(setup.router)
    app.dependency_overrides[verify_super_admin] = lambda: None
    for dep in list(setup.router.routes):
        for d in getattr(dep, "dependencies", []) or []:
            if getattr(d.dependency, "__name__", "") != "verify_super_admin":
                app.dependency_overrides[d.dependency] = lambda: None
    return TestClient(app)


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *a, **k):
        pass

    def fetchall(self):
        return self.rows


def _fake_db(monkeypatch, rows):
    @contextlib.contextmanager
    def gc():
        yield _Cur(rows)
    monkeypatch.setitem(sys.modules, "db", types.SimpleNamespace(get_cursor=gc))


def test_presets_list_reports_missing_providers_and_keys(monkeypatch):
    import model_setup
    _fake_db(monkeypatch, [{"provider_id": "deepseek_direct", "api_key_env": "DEEPSEEK_API_KEY", "enabled": False}])
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(model_setup, "presets", lambda: {
        "cheapest": {"label": "Cheapest", "tiers": {"reasoning": "deepseek_direct/x", "coding": "deepseek_direct/x"}},
        "best": {"tiers": {"reasoning": "anthropic_api/y"}}})
    monkeypatch.setattr(model_setup, "model_info",
                        lambda ref: {"provider_id": ref.split("/")[0], "model": ref.split("/")[1]})
    c = _app(monkeypatch)
    r = c.get("/api/setup/presets")
    assert r.status_code == 200
    by = {p["name"]: p for p in r.json()["presets"]}
    assert by["cheapest"]["missing_keys"] == ["DEEPSEEK_API_KEY"] and by["cheapest"]["missing_providers"] == []
    assert by["best"]["missing_providers"] == ["anthropic_api"]


def test_preset_apply_returns_coverage_and_maps_errors(monkeypatch):
    import model_setup
    monkeypatch.setattr(model_setup, "apply_preset", lambda n: {"preset": n, "stages": 31, "providers": ["p"],
                                                                "missing_keys": []})
    monkeypatch.setattr(model_setup, "coverage", lambda: {"complete": True, "missing": [], "presets": []})
    c = _app(monkeypatch)
    r = c.post("/api/setup/presets/cheapest/apply")
    assert r.status_code == 200 and r.json()["complete"] is True and r.json()["stages"] == 31

    def boom(n):
        raise KeyError("unknown preset 'x'")
    monkeypatch.setattr(model_setup, "apply_preset", boom)
    assert c.post("/api/setup/presets/x/apply").status_code == 404


def test_status_counts_the_local_git_host(monkeypatch):
    import githost
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", "/tmp/sq-git-test")
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    assert githost.is_local()
    import api.setup as setup
    import model_setup
    monkeypatch.setattr(model_setup, "coverage", lambda: {"complete": True, "missing": [], "presets": []})
    monkeypatch.setattr(setup, "_db_ok", lambda: True)
    monkeypatch.setattr(setup, "_operator_exists", lambda: True)
    c = _app(monkeypatch)
    j = c.get("/api/setup/status").json()
    assert j["steps"]["github_app"] is True and j["git_host"] == "local"
    assert j["github_app_missing"] == []


def _github_host_status(monkeypatch, **env):
    monkeypatch.setenv("SQ_GIT_HOST", "github")
    for n in ("GITHUB_APP_ID", "GITHUB_APP_NAME", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_FILE"):
        monkeypatch.delenv(n, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import api.setup as setup
    import model_setup
    monkeypatch.setattr(model_setup, "coverage", lambda: {"complete": True, "missing": [], "presets": []})
    monkeypatch.setattr(setup, "_db_ok", lambda: True)
    monkeypatch.setattr(setup, "_operator_exists", lambda: True)
    return _app(monkeypatch).get("/api/setup/status").json()


def test_status_github_host_requires_the_app_name(monkeypatch):
    j = _github_host_status(monkeypatch, GITHUB_APP_ID="123", GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/app.pem")
    assert j["git_host"] == "github"
    assert j["steps"]["github_app"] is False and j["complete"] is False
    assert j["github_app_missing"] == ["GITHUB_APP_NAME"]


def test_status_github_host_lists_every_missing_setting_and_completes(monkeypatch):
    import api.setup as setup
    monkeypatch.setattr(setup, "_github_installations", lambda: 1)
    j = _github_host_status(monkeypatch)
    assert j["github_app_missing"] == ["GITHUB_APP_ID", "GITHUB_APP_NAME", "GITHUB_APP_PRIVATE_KEY_FILE"]
    j = _github_host_status(monkeypatch, GITHUB_APP_ID="123", GITHUB_APP_NAME="acme-squad",
                            GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/app.pem")
    assert j["steps"]["github_app"] is True and j["github_app_missing"] == []
    assert j["github_installations"] == 1 and j["github_hint"] == ""


def test_status_github_host_needs_a_bound_installation(monkeypatch):
    """App settings complete but no installation bound -> the step is not done and the
    hint names the command (found in the first live run: Setup said done, nothing worked)."""
    import api.setup as setup
    monkeypatch.setattr(setup, "_github_installations", lambda: 0)
    j = _github_host_status(monkeypatch, GITHUB_APP_ID="123", GITHUB_APP_NAME="acme-squad",
                            GITHUB_APP_PRIVATE_KEY_FILE="/run/secrets/app.pem")
    assert j["github_app_missing"] == []
    assert j["steps"]["github_app"] is False and j["complete"] is False
    assert j["github_installations"] == 0
    assert "first_run github-install" in j["github_hint"]


def test_routers_auth_super_admin_is_the_api_admin_one():
    """One implementation (no second copy with default e-mails)."""
    import inspect

    import routers.auth as ra
    src = inspect.getsource(ra.verify_super_admin)
    assert "from api.admin import verify_super_admin" in src and "SQ_SUPER_ADMIN_EMAILS\"," not in src


def test_super_admin_accepts_the_admin_ui_cookie_jwt(monkeypatch):
    import pytest
    from fastapi import HTTPException

    import security.admin_jwt as aj
    from api.admin import verify_super_admin

    monkeypatch.setattr(aj, "verify_admin_jwt", lambda tok: {"role": "admin"} if tok == "good" else None)
    monkeypatch.delenv("SQ_SUPER_ADMIN_EMAILS", raising=False)

    class Req:
        def __init__(self, cookies):
            self.cookies = cookies
            self.headers = {}
            self.client = None
            self.url = types.SimpleNamespace(path="/api/admin/x")
            self.method = "GET"
    assert verify_super_admin(Req({"admin_token": "good"}), None) is None
    with pytest.raises(HTTPException):
        verify_super_admin(Req({"admin_token": "bad"}), None)


def test_today_payload_sections(monkeypatch):
    from api.ops_v2 import _common as c
    from api.ops_v2 import attention as a
    from api.ops_v2 import today as t
    monkeypatch.setattr(c, "one", lambda sql, params=(), **k: {"ok": 1} if "SELECT 1" in sql else
                        ({"live": 1, "awaiting_approval": 0, "stuck": 0, "failed_24h": 0, "completed_today": 2}
                         if "v2_sessions" in sql else {"d": 1_000_000, "m": 2_000_000, "u": 0}))
    monkeypatch.setattr(c, "rows", lambda *a, **k: [])
    monkeypatch.setattr(a, "attention_cached", lambda: {"items": [], "total": 0, "counts": {}, "source_errors": {}})
    d = t.today()
    assert d["kpis"]["completed_today"] == 2 and d["money"]["cogs_mtd_usd"] == 2.0
    assert d["money"]["revenue_mtd_usd"] is None and d["live"] == []
    assert {x["key"] for x in d["health"]} >= {"db", "models", "channels", "git"}
