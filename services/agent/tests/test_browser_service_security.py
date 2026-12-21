"""S1 browser hardening: services/browser auth on every route + SSRF guard,
and the agent-side callers sending the internal token.

services/browser/server.py imports Playwright at module import; the CI unit
venv has no Playwright, so a stub module is injected (no Chromium is ever
started: TestClient is used without its startup lifespan). The egress proxy
(services/browser/ssrf_proxy.py) is pure asyncio and is exercised with real
sockets.
"""
from __future__ import annotations

import asyncio
import importlib
import pathlib
import sys
import types

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

BROWSER_DIR = pathlib.Path(__file__).resolve().parents[2] / "browser"
TOKEN = "t" * 64


def _stub_playwright(monkeypatch):
    mod = types.ModuleType("playwright.async_api")
    for n in ("Browser", "BrowserContext", "ConsoleMessage", "Page", "Request", "Response"):
        setattr(mod, n, type(n, (), {}))
    mod.async_playwright = lambda: None
    pkg = types.ModuleType("playwright")
    pkg.async_api = mod
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", mod)


@pytest.fixture()
def ssrf(monkeypatch):
    monkeypatch.syspath_prepend(str(BROWSER_DIR))
    monkeypatch.delenv("SQ_BROWSER_ALLOW_PRIVATE", raising=False)
    sys.modules.pop("ssrf_proxy", None)
    return importlib.import_module("ssrf_proxy")


@pytest.fixture()
def server(monkeypatch, ssrf):
    _stub_playwright(monkeypatch)
    monkeypatch.setenv("SQ_BROWSER_TOKEN", TOKEN)
    monkeypatch.delenv("SQ_BROWSER_AUTH", raising=False)
    sys.modules.pop("server", None)
    mod = importlib.import_module("server")
    yield mod
    sys.modules.pop("server", None)


ROUTES = [
    ("/visit", {"url": "https://example.com"}),
    ("/scenario", {"start_url": "https://example.com", "steps": []}),
    ("/assert", {"url": "https://example.com", "kind": "status_ok"}),
    ("/extract", {"url": "https://example.com"}),
]


@pytest.mark.parametrize("path,body", ROUTES)
def test_every_route_requires_the_token(server, path, body):
    c = TestClient(server.app)
    assert c.post(path, json=body).status_code == 401
    assert c.post(path, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.post(path, json=body, headers={"X-SQ-Browser-Token": "wrong"}).status_code == 401


def test_unknown_and_docs_routes_also_gated(server):
    c = TestClient(server.app)
    for p in ("/docs", "/openapi.json", "/screenshot", "/anything"):
        assert c.get(p).status_code == 401, p
    assert c.get("/docs", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 404


def test_healthz_is_open_and_reports_guard(server):
    r = TestClient(server.app).get("/healthz")
    assert r.status_code == 200
    j = r.json()
    assert j["auth"] is True and j["auth_configured"] is True and TOKEN not in r.text


def test_fails_closed_without_configured_token(server, monkeypatch, tmp_path):
    monkeypatch.delenv("SQ_BROWSER_TOKEN", raising=False)
    monkeypatch.setenv("SQ_BROWSER_TOKEN_FILE", str(tmp_path / "missing"))
    r = TestClient(server.app).post("/visit", json={"url": "https://example.com"},
                                    headers={"Authorization": "Bearer "})
    assert r.status_code == 503


def test_token_file_is_read(server, monkeypatch, tmp_path):
    f = tmp_path / "token"
    f.write_text("file-token\n")
    monkeypatch.delenv("SQ_BROWSER_TOKEN", raising=False)
    monkeypatch.setenv("SQ_BROWSER_TOKEN_FILE", str(f))
    c = TestClient(server.app)
    r = c.post("/visit", json={"url": "http://127.0.0.1/"}, headers={"Authorization": "Bearer file-token"})
    assert r.status_code == 200 and r.json()["error"].startswith("blocked")


PRIVATE = ["http://127.0.0.1:8000/", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/",
           "http://localhost/", "http://redis:6379/", "file:///etc/passwd", "http://[::1]/",
           "http://[::ffff:127.0.0.1]/", "http://100.64.0.1/", "ftp://example.com/", "javascript:alert(1)"]


@pytest.mark.parametrize("url", PRIVATE)
def test_ssrf_guard_on_every_route(server, url):
    c = TestClient(server.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    v = c.post("/visit", json={"url": url}, headers=h).json()
    assert v["ok"] is False and v["error"].startswith("blocked"), v
    s = c.post("/scenario", json={"start_url": url, "steps": []}, headers=h).json()
    assert s["ok"] is False and s["error"].startswith("blocked")
    a = c.post("/assert", json={"url": url, "kind": "status_ok"}, headers=h).json()
    assert a["ok"] is False and a["evidence"]["error"].startswith("blocked")
    e = c.post("/extract", json={"url": url}, headers=h).json()
    assert e["ok"] is False and e["error"].startswith("blocked")


def test_scenario_goto_step_is_checked(server):
    ok, detail = asyncio.run(server._run_step(object(), {"action": "goto", "url": "http://169.254.169.254/"}, 1000))
    assert ok is False and detail.startswith("blocked")


def test_ip_classification(ssrf):
    for a in ("127.0.0.1", "10.1.2.3", "172.17.0.2", "192.168.1.1", "169.254.169.254", "100.64.0.1",
              "0.0.0.0", "::1", "fe80::1", "::ffff:10.0.0.1", "fc00::1", "224.0.0.1", "2002:a00:1::"):
        assert ssrf.ip_is_public(a) is False, a
    for a in ("93.184.215.14", "8.8.8.8", "2606:4700::1111"):
        assert ssrf.ip_is_public(a) is True, a


async def _with_proxy(ssrf, coro_fn):
    server, port = await ssrf.start()
    try:
        return await coro_fn(port)
    finally:
        server.close()
        await server.wait_closed()


async def _send(port, raw: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    data = await asyncio.wait_for(r.read(4096), 10)
    w.close()
    return data


def test_proxy_blocks_private_connect_and_http(ssrf):
    async def go(port):
        a = await _send(port, b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: x\r\n\r\n")
        b = await _send(port, b"GET http://127.0.0.1:9/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        c = await _send(port, b"GET http://localhost:9/ HTTP/1.1\r\nHost: localhost\r\n\r\n")
        return a, b, c
    for resp in asyncio.run(_with_proxy(ssrf, go)):
        assert resp.startswith(b"HTTP/1.1 403"), resp[:80]


def test_proxy_forwards_to_allowed_target_and_pins_ip(ssrf, monkeypatch):
    """A redirect hop / subresource is just another proxied request: allowed
    hosts are forwarded to the CHECKED ip, blocked ones never connect."""
    seen = []

    async def upstream(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    real = ssrf.ip_is_public
    monkeypatch.setattr(ssrf, "ip_is_public", lambda a: a == "127.0.0.1" or real(a))

    async def go(port):
        up = await asyncio.start_server(upstream, "127.0.0.1", 0)
        up_port = up.sockets[0].getsockname()[1]
        try:
            ok = await _send(port, f"GET http://127.0.0.1:{up_port}/x?y=1 HTTP/1.1\r\nHost: a\r\n"
                                   "Proxy-Connection: keep-alive\r\n\r\n".encode())
            blocked = await _send(port, b"GET http://127.0.0.2:9/ HTTP/1.1\r\nHost: b\r\n\r\n")
            return ok, blocked
        finally:
            up.close()
    ok, blocked = asyncio.run(_with_proxy(ssrf, go))
    assert ok.startswith(b"HTTP/1.1 200") and ok.endswith(b"ok")
    assert seen and seen[0].startswith(b"GET /x?y=1 HTTP/1.1") and b"Proxy-Connection" not in seen[0]
    assert b"Connection: close" in seen[0]
    assert blocked.startswith(b"HTTP/1.1 403") and len(seen) == 1


def test_server_launches_chromium_behind_the_proxy():
    src = (BROWSER_DIR / "server.py").read_text()
    assert 'proxy={"server": f"http://127.0.0.1:{proxy_port}"}' in src
    assert "ssrf_proxy.py" in (BROWSER_DIR / "Dockerfile").read_text()


# ── agent-side callers send the token ─────────────────────────────────────

def test_browser_client_sends_token(monkeypatch, tmp_path):
    import integrations.browser_client as bc
    f = tmp_path / "browser-token"
    f.write_text("agent-side-token\n")
    monkeypatch.delenv("SQ_BROWSER_TOKEN", raising=False)
    monkeypatch.setenv("SQ_BROWSER_TOKEN_FILE", str(f))
    monkeypatch.setattr(bc, "BROWSER_URL", "http://browser:8600")
    captured = {}

    class Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"ok": True, "final_url": "https://example.com", "response_status": 200}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured.update(url=url, headers=headers or {})
            return Resp()
    monkeypatch.setattr(bc.httpx, "AsyncClient", Client)
    ev = asyncio.run(bc.visit("https://example.com"))
    assert ev.ok and captured["headers"] == {"Authorization": "Bearer agent-side-token"}
    asyncio.run(bc.run_scenario(start_url="https://example.com", steps=[]))
    assert captured["url"].endswith("/scenario") and captured["headers"]["Authorization"].endswith("agent-side-token")


def test_link_guard_extract_sends_token(monkeypatch):
    import httpx

    import v2.link_guard as lg
    monkeypatch.setenv("BROWSER_URL", "http://browser:8600")
    monkeypatch.setenv("SQ_BROWSER_TOKEN", "env-token")
    captured = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "text": "x" * 500}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured.update(url=url, headers=headers or {})
            return Resp()
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    asyncio.run(lg._render_via_browser("https://example.com/page"))
    assert captured["url"].endswith("/extract")
    assert captured["headers"] == {"Authorization": "Bearer env-token"}
