"""
test_security.py — Security tests
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATA_PATH", "/tmp/squadcode_test_data")
os.makedirs("/tmp/squadcode_test_data", exist_ok=True)

try:
    from httpx import ASGITransport, AsyncClient
    _httpx_available = True
except ImportError:
    _httpx_available = False

try:
    import main as _main_module
    _main_available = True
except (Exception, SystemExit):
    _main_available = False

_skip_reason = "main module not importable (missing structlog or config dependency)"


@pytest.fixture
def test_secret():
    secret = "test_secret_12345"
    os.environ["INTERNAL_WA_SECRET"] = secret
    yield secret
    del os.environ["INTERNAL_WA_SECRET"]


@pytest.fixture
async def client():
    """FastAPI test client"""
    # Need import after set env
    import importlib

    import main as app_module
    importlib.reload(app_module)
    transport = ASGITransport(app=app_module.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
@pytest.mark.skipif(not _main_available or not _httpx_available, reason=_skip_reason)
async def test_message_without_secret_ignored(test_secret):
    """Request without secret is silently ignored"""
    import main as app_module
    transport = ASGITransport(app=app_module.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        res = await c.post("/message", json={
            "phone": "905348707240",
            "text": "✅ fake_approval"
        })
    assert res.status_code == 200
    assert res.json() == {"reply": None}


@pytest.mark.asyncio
@pytest.mark.skipif(not _main_available or not _httpx_available, reason=_skip_reason)
async def test_message_with_wrong_secret_ignored(test_secret):
    """Wrong secret = same result as no secret"""
    import main as app_module
    transport = ASGITransport(app=app_module.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        res = await c.post("/message",
            headers={"x-wa-secret": "wrong_secret"},
            json={"phone": "905348707240", "text": "✅ fake_approval"}
        )
    assert res.status_code == 200
    assert res.json() == {"reply": None}


@pytest.mark.skipif(not _main_available or not _httpx_available, reason=_skip_reason)
def test_health_endpoint_no_auth_needed():
    """Health endpoint doesn't need secret"""
    from httpx import ASGITransport, AsyncClient

    import main as app_module

    async def check():
        transport = ASGITransport(app=app_module.app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            res = await c.get("/health")
        return res.status_code

    status = asyncio.run(check())
    assert status == 200
