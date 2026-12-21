"""Live Studio M0 — live activity page + SSE feed (api/live_stream.py).

Contract pinned here:
  * tokens are HMAC(secret, spec_ref)-derived, deterministic, and fail
    CLOSED (no secret / wrong token → 403);
  * the SSE frame carries `id: <seq>` (Last-Event-ID resume) + the
    CustomerEvent JSON;
  * the page embeds an EventSource consumer and never leaks beyond the
    curated log (it renders CustomerEvents only);
  * emit.mode() prefers the runtime `stream_curate` ops flag over the
    SQ_STREAM_CURATE env (flip shadow live, no redeploy).
"""
import asyncio

import pytest
from fastapi import HTTPException


def _set_secret(monkeypatch, value="test-secret-123"):
    monkeypatch.setenv("SQ_STREAM_SECRET", value)


def test_token_deterministic_and_spec_scoped(monkeypatch):
    from api import live_stream as ls
    _set_secret(monkeypatch)
    t1 = ls.stream_token("S-AAAA11")
    t2 = ls.stream_token("S-AAAA11")
    t3 = ls.stream_token("S-BBBB22")
    assert t1 and t1 == t2
    assert t1 != t3
    assert len(t1) == 32


def test_no_secret_fails_closed(monkeypatch):
    from api import live_stream as ls
    monkeypatch.delenv("SQ_STREAM_SECRET", raising=False)
    monkeypatch.delenv("INTERNAL_WA_SECRET", raising=False)
    assert ls.stream_token("S-AAAA11") == ""
    with pytest.raises(HTTPException) as e:
        ls._check_token("S-AAAA11", "anything")
    assert e.value.status_code == 403


def test_wrong_token_rejected(monkeypatch):
    from api import live_stream as ls
    _set_secret(monkeypatch)
    with pytest.raises(HTTPException):
        ls._check_token("S-AAAA11", ls.stream_token("S-BBBB22"))
    # correct token passes
    ls._check_token("S-AAAA11", ls.stream_token("S-AAAA11"))


def test_sse_frame_shape():
    from api.live_stream import _sse_line
    from v2.streaming.curate import CustomerEvent
    ev = CustomerEvent(
        spec_ref="S-AAAA11", phase="building", label="ضفت خانة الكوبون",
        level="milestone", step={"i": 2, "n": 5}, seq=7, at="2026-07-20T18:00:00Z",
    )
    frame = _sse_line(ev)
    assert frame.startswith("id: 7\n")
    assert '"phase": "building"' in frame
    assert "ضفت خانة الكوبون" in frame        # ensure_ascii=False
    assert frame.endswith("\n\n")


def test_page_gated_and_contains_consumer(monkeypatch):
    from api import live_stream as ls
    _set_secret(monkeypatch)
    monkeypatch.setattr(ls, "_spec_tenant", lambda ref: "tenant_x")
    resp = asyncio.run(ls.live_page("S-AAAA11", t=ls.stream_token("S-AAAA11")))
    body = resp.body.decode()
    assert "EventSource" in body
    assert "S-AAAA11" in body
    assert 'name="robots" content="noindex' in body
    with pytest.raises(HTTPException):
        asyncio.run(ls.live_page("S-AAAA11", t="bad"))


def test_page_unknown_spec_404(monkeypatch):
    from api import live_stream as ls
    _set_secret(monkeypatch)
    monkeypatch.setattr(ls, "_spec_tenant", lambda ref: "")
    with pytest.raises(HTTPException) as e:
        asyncio.run(ls.live_page("S-NOPE", t=ls.stream_token("S-NOPE")))
    assert e.value.status_code == 404


def test_emit_mode_prefers_runtime_flag(monkeypatch):
    import v2.streaming.emit as em
    monkeypatch.setenv("SQ_STREAM_CURATE", "off")

    class _FakeFlags:
        @staticmethod
        def get(key, **kw):
            return "shadow" if key == "stream_curate" else None

    import sys
    monkeypatch.setitem(sys.modules, "flags", _FakeFlags())
    assert em.mode() == "shadow"


def test_emit_mode_env_fallback(monkeypatch):
    import v2.streaming.emit as em

    class _FakeFlags:
        @staticmethod
        def get(key, **kw):
            return None  # unset flag → fall through to env

    import sys
    monkeypatch.setitem(sys.modules, "flags", _FakeFlags())
    monkeypatch.setenv("SQ_STREAM_CURATE", "shadow")
    assert em.mode() == "shadow"
    monkeypatch.setenv("SQ_STREAM_CURATE", "off")
    assert em.mode() == "off"


def test_router_registered_in_main():
    """Mounted through router_registry (squad-core: main.py mounts every core router from it)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "router_registry.py").read_text(encoding="utf-8")
    assert "api.live_stream:router" in src
