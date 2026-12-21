"""Brave search client — parse + orchestration with a fake sender (no network)."""
from __future__ import annotations

import asyncio

from integrations.brave_search import BraveResult, _parse_brave_json, brave_search

_SAMPLE = {
    "web": {"results": [
        {"url": "https://docs.aws.amazon.com/acm/limits.html",
         "title": "ACM quotas", "description": "default 25", "page_age": "2025-06-01"},
        {"url": "", "title": "skip me"},                      # no url ⇒ dropped
        {"url": "https://stripe.com/docs/x", "title": "Stripe"},
    ]}
}


def _run(coro):
    return asyncio.run(coro)


def _fake_send(status=200, body=None, capture=None):
    async def _send(url, headers, params):
        if capture is not None:
            capture["url"], capture["headers"], capture["params"] = url, headers, params
        return status, body
    return _send


def test_parse_brave_json_pure():
    hits = _parse_brave_json(_SAMPLE)
    assert [h.url for h in hits] == [
        "https://docs.aws.amazon.com/acm/limits.html", "https://stripe.com/docs/x"]
    assert hits[0].age == "2025-06-01" and hits[0].description == "default 25"


def test_parse_tolerates_garbage():
    assert _parse_brave_json({}) == []
    assert _parse_brave_json({"web": {}}) == []
    assert _parse_brave_json(None) == []


def test_success_path_sends_sanitized_query():
    cap = {}
    r = _run(brave_search("AWS ALB certificate limit", key="k",
                          send=_fake_send(200, _SAMPLE, cap)))
    assert r.ok and len(r.hits) == 2
    assert cap["params"]["q"] == "AWS ALB certificate limit"
    assert cap["headers"]["X-Subscription-Token"] == "k"


def test_egress_strips_secret_then_proceeds():
    cap = {}
    r = _run(brave_search("rate limit for sk_live_ab12cd34ef56gh78ij90 token", key="k",
                          send=_fake_send(200, _SAMPLE, cap)))
    assert r.ok                                   # real text remains ⇒ proceed
    assert "sk_live" not in cap["params"]["q"]    # but the secret never leaves
    assert r.sanitized_reasons                    # and it's flagged for shadow review


def test_egress_blocks_when_nothing_usable_remains():
    r = _run(brave_search("sk_live_ab12cd34ef56gh78ij90", key="k",
                          send=_fake_send(200, _SAMPLE)))
    assert not r.ok and "egress" in r.error       # pure-secret ⇒ blocked outright


def test_no_key_fails_safe():
    r = _run(brave_search("AWS ALB cert limit", key="", send=_fake_send(200, _SAMPLE)))
    assert not r.ok and "BRAVE_SEARCH_API_KEY" in r.error


def test_http_error_fails_safe():
    r = _run(brave_search("AWS ALB cert limit", key="k", send=_fake_send(429, None)))
    assert not r.ok and "429" in r.error


def test_transport_exception_never_raises():
    async def _boom(url, headers, params):
        raise RuntimeError("network down")
    r = _run(brave_search("AWS ALB cert limit", key="k", send=_boom))
    assert isinstance(r, BraveResult) and not r.ok and "transport error" in r.error


def test_count_param_passed():
    cap = {}
    _run(brave_search("AWS ALB cert limit", key="k", count=8, send=_fake_send(200, _SAMPLE, cap)))
    assert cap["params"]["count"] == 8
