"""GitHub App permissions for the contract check (ce5, trimmed 2026-10-22):
permission cache, manifest WITHOUT administration (Squad never touches
branch protection), neutral Check Run for UNKNOWN with status fallback,
read-only probe script."""
import asyncio

import httpx
import pytest

from v2.contracts import app_permissions as perm
from v2.contracts import check_runs as cr
from v2.contracts import contract_status as cs

CTX = "squad-core/contract-compliance"


class _Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body


class _GH:
    """Fake GitHub: records every call."""

    def __init__(self, check_code=201, post_code=201):
        self.check_code, self.post_code = check_code, post_code
        self.calls = []

    def client(self, *a, **k):
        gh = self

        class _C:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, **k):
                gh.calls.append(("GET", url, None))
                return _Resp(404, {})

            async def put(self, url, json=None, **k):
                gh.calls.append(("PUT", url, json))
                return _Resp(200, {})

            async def post(self, url, json=None, **k):
                gh.calls.append(("POST", url, json))
                if "/check-runs" in url:
                    return _Resp(gh.check_code, {"id": 1})
                return _Resp(gh.post_code, {})
        return _C()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    perm._by_token.clear()
    perm._by_install.clear()
    cr._no_checks.clear()


def _run(coro):
    return asyncio.run(coro)


# ── permission cache ─────────────────────────────────────────────────────────

def test_remember_caches_by_token_and_installation():
    perm.remember(42, {"checks": "write", "statuses": "read"}, "tok")
    assert perm.can_write(perm.for_token("tok"), "checks") is True
    assert perm.can_write(perm.for_token("tok"), "statuses") is False
    assert perm.for_installation(42)["statuses"] == "read"
    assert perm.for_token("other") is None and perm.can_write(None, "checks") is None


def test_github_app_token_mint_hooks_permissions():
    import inspect

    from api import github_app
    src = inspect.getsource(github_app.get_installation_token)
    assert "_remember_perms(installation_id, data.get(\"permissions\"), token)" in src


def test_manifest_requests_no_administration():
    import json
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[3]
    m = json.loads((root / "github-app-manifest.json").read_text())["default_permissions"]
    assert "administration" not in m                       # never touch customer merge rules
    assert m["checks"] == "write" and m["statuses"] == "write"
    assert m["contents"] == "write" and m["pull_requests"] == "write" and m["metadata"] == "read"


def test_normalize_repo():
    assert perm.normalize_repo("https://github.com/Acme/API.git") == "acme/api"
    assert perm.normalize_repo({"url": "git@github.com:O/r"}) == "o/r"


# ── Check Runs ──────────────────────────────────────────────────────────────

def test_check_run_neutral_when_checks_write(monkeypatch):
    perm.remember(1, {"checks": "write"}, "tok")
    gh = _GH()
    monkeypatch.setattr(httpx, "AsyncClient", gh.client)
    assert _run(cr.post_unknown(repo_full="Acme/api", sha="abc", token="tok",
                                summary="Couldn't verify — not a proven break")) is True
    (_m, url, body), = gh.calls
    assert url.endswith("/repos/Acme/api/check-runs")
    assert body["name"] == "squad-core contracts" and body["conclusion"] == "neutral"
    assert body["status"] == "completed" and body["output"]["title"] == "Couldn't verify"
    assert body["head_sha"] == "abc"


def test_check_run_skipped_without_permission(monkeypatch):
    perm.remember(1, {"checks": "read"}, "tok")
    gh = _GH()
    monkeypatch.setattr(httpx, "AsyncClient", gh.client)
    assert _run(cr.post_unknown(repo_full="o/r", sha="abc", token="tok", summary="x")) is False
    assert gh.calls == []


def test_check_run_403_falls_back_and_is_remembered(monkeypatch):
    gh = _GH(check_code=403)
    monkeypatch.setattr(httpx, "AsyncClient", gh.client)
    assert _run(cr.post_unknown(repo_full="o/r", sha="a", token="pat", summary="x")) is False
    assert _run(cr.post_unknown(repo_full="o/r", sha="b", token="pat", summary="x")) is False
    assert len(gh.calls) == 1                                 # second time: no retry


def _publish(monkeypatch, gh, verdict):
    monkeypatch.setattr(httpx, "AsyncClient", gh.client)
    monkeypatch.setattr(cs, "contract_verdict", lambda *a, **k: verdict)
    monkeypatch.setattr(cs, "_describe", lambda *a, **k: "Couldn't verify — not a proven break.")
    return _run(cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "p", "sha": "abc", "repo_full": "Acme/api",
                     "github_token": "tok"}],
        enforce_result={}, audit_catches=[], resolve_repo_token=None))


def test_unknown_verdict_posts_check_run_and_resolves_status(monkeypatch):
    perm.remember(1, {"checks": "write", "statuses": "write"}, "tok")
    gh = _GH()
    out = _publish(monkeypatch, gh, "unverified")
    urls = [c[1] for c in gh.calls]
    assert any(u.endswith("/check-runs") for u in urls)
    status = [c[2] for c in gh.calls if "/statuses/" in c[1]]
    assert status and status[0]["state"] == "success" and status[0]["context"] == CTX
    assert out["written"] == 1


def test_unknown_verdict_403_check_run_falls_back_to_status(monkeypatch):
    gh = _GH(check_code=403)
    _publish(monkeypatch, gh, "unverified")
    assert [c for c in gh.calls if "/statuses/" in c[1]][0][2]["state"] == "success"


def test_green_and_red_never_post_check_runs(monkeypatch):
    perm.remember(1, {"checks": "write"}, "tok")
    for v in ("holds", "violated"):
        gh = _GH()
        _publish(monkeypatch, gh, v)
        assert not any("/check-runs" in c[1] for c in gh.calls)


# ── probe script stays read-only ────────────────────────────────────────────

def test_probe_script_pending_update_and_read_only():
    import importlib.util
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "github_app_permissions_probe.py"
    spec = importlib.util.spec_from_file_location("gh_probe", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pend = mod.pending_update({"checks": "write", "statuses": "write", "contents": "write"},
                              {"checks": "read", "contents": "write"})
    assert pend == {"checks": {"requested": "write", "granted": "read"},
                    "statuses": {"requested": "write", "granted": "none"}}
    assert "administration" not in mod.FOCUS
    src = p.read_text()
    for verb in (".put(", ".patch(", ".delete("):
        assert verb not in src
    assert src.count(".post(") == 1 and "access_tokens" in src   # token mint only
    assert "/protection" not in src                             # no branch-protection API
