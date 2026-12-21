"""
test_live_probe.py — the live-probe root fix (observe the running system).

Covers the load-bearing signal (classify: is the URL returning the SPA shell?)
and the SSRF/domain safety surface. The real HTTP call is not unit-tested.
"""
from __future__ import annotations

from v2.live_probe import _domain_allowed, classify_response, probe, url_is_safe

_SCORM_SPA = '<!doctype html><html lang="ar"><head><title>Student Portal</title></head><body><app-root></app-root></body></html>'


def test_classify_spa_shell_is_the_scorm_signal():
    # the exact SCORM bug: the proxy URL returns the SPA index.html
    assert classify_response(200, "text/html", _SCORM_SPA) == "spa_shell"


def test_classify_variants():
    assert classify_response(200, "application/json", '{"error":"x"}') == "api_json"
    assert classify_response(401, "application/json", '{"error":"User not authenticated"}') == "backend_error"
    assert classify_response(404, "text/html", "") == "backend_error"
    assert classify_response(302, "text/html", "") == "redirect"
    assert classify_response(200, "application/javascript", "console.log(1)") == "asset"
    assert classify_response(200, "text/html", "<html><body>real page</body></html>") == "ok_html"


def test_domain_allowed_registered_and_subdomain():
    allowed = ["v1.example-academy.test", "https://if.example-academy.test/"]
    assert _domain_allowed("v1.example-academy.test", allowed) is True
    assert _domain_allowed("if.example-academy.test", allowed) is True
    assert _domain_allowed("cdn.v1.example-academy.test", allowed) is True  # subdomain
    assert _domain_allowed("v1.example-academy.test:443", allowed) is True  # port ignored


def test_domain_denied_unregistered():
    allowed = ["v1.example-academy.test"]
    assert _domain_allowed("evil.com", allowed) is False
    assert _domain_allowed("example-academy.test.evil.com", allowed) is False
    assert _domain_allowed("v1.example-academy.test.evil.com", allowed) is False
    assert _domain_allowed("", allowed) is False
    assert _domain_allowed("v1.example-academy.test", []) is False


def test_url_is_safe_rejects_scheme_and_unregistered():
    allowed = ["v1.example-academy.test"]
    ok, _ = url_is_safe("ftp://v1.example-academy.test/x", allowed)
    assert ok is False
    ok, _ = url_is_safe("https://evil.com/x", allowed)
    assert ok is False
    ok, why = url_is_safe("file:///etc/passwd", allowed)
    assert ok is False


def test_probe_blocks_mutating_method_and_bad_domain():
    r = probe("https://v1.example-academy.test/x", ["v1.example-academy.test"], method="POST")
    assert r["ok"] is False and "read-only" in r["error"]
    r = probe("https://evil.com/x", ["v1.example-academy.test"])
    assert r["ok"] is False and "blocked" in r["error"]
