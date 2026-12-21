"""Tests for integrations.web_fetch — SSRF guard + URL extraction + formatting.

The actual network round-trip against fetch_url is exercised
manually (founder regression: customer pasted a GitHub Pages URL
as a redesign reference, agent has no way to read its HTML) but
the SSRF guard MUST be tested — it's the only thing between
customer-controlled URL input and our cluster's internal network.
"""
from __future__ import annotations

from integrations import web_fetch

# ── SSRF guard ──────────────────────────────────────────────────────


def test_rejects_non_http_scheme():
    for bad in (
        "file:///etc/passwd",
        "gopher://internal:11211/",
        "ftp://internal/secret",
        "data:text/html,<script>",
        "javascript:alert(1)",
    ):
        ok, err = web_fetch._validate_url(bad)
        assert ok is False, f"{bad!r} should be rejected"
        assert "scheme" in err.lower() or "allowed" in err.lower()


def test_rejects_empty_or_too_long_url():
    ok, err = web_fetch._validate_url("")
    assert ok is False
    assert "empty" in err.lower()

    ok, err = web_fetch._validate_url("http://example.com/" + "a" * 5000)
    assert ok is False
    assert "too long" in err.lower()


def test_private_ip_classifier_blocks_all_internal_ranges():
    """Direct test of `_is_private_ip` — must cover every range a
    customer URL could be exploited to reach."""
    must_block = [
        "127.0.0.1",         # loopback
        "127.255.255.255",
        "10.0.0.1",          # RFC1918
        "10.255.255.255",
        "172.16.0.1",        # RFC1918
        "172.31.255.255",
        "192.168.0.1",       # RFC1918
        "192.168.255.255",
        "169.254.0.1",       # link-local
        "169.254.169.254",   # AWS metadata
        "224.0.0.1",         # multicast
        "240.0.0.1",         # reserved
        "0.0.0.0",           # unspecified
        "::1",               # IPv6 loopback
        "fc00::1",           # IPv6 ULA
        "fe80::1",           # IPv6 link-local
    ]
    for ip in must_block:
        assert web_fetch._is_private_ip(ip), f"{ip!r} should be classified private"


def test_private_ip_classifier_allows_public_ips():
    must_allow = [
        "8.8.8.8",           # Google DNS
        "1.1.1.1",           # Cloudflare DNS
        "140.82.114.4",      # github.com
        "2606:4700:4700::1111",  # Cloudflare IPv6
    ]
    for ip in must_allow:
        assert not web_fetch._is_private_ip(ip), f"{ip!r} should be allowed"


def test_url_validation_rejects_private_hostnames(monkeypatch):
    """The validator resolves the hostname and rejects if ANY resolved
    IP is private. Patch socket.getaddrinfo so the test doesn't depend
    on the local DNS resolver."""
    import socket

    def fake_resolve(host, port, *args, **kwargs):
        mapping = {
            "internal.local":  [(socket.AF_INET, None, None, None, ("10.0.0.5", 0))],
            "metadata.aws":    [(socket.AF_INET, None, None, None, ("169.254.169.254", 0))],
            "public.example":  [(socket.AF_INET, None, None, None, ("93.184.216.34", 0))],
        }
        if host in mapping:
            return mapping[host]
        raise socket.gaierror(f"unknown host {host!r}")

    monkeypatch.setattr(socket, "getaddrinfo", fake_resolve)

    ok, err = web_fetch._validate_url("http://internal.local/health")
    assert ok is False
    assert "private" in err.lower() or "blocked" in err.lower()

    ok, err = web_fetch._validate_url("http://metadata.aws/latest/meta-data/")
    assert ok is False
    assert "private" in err.lower() or "blocked" in err.lower()

    ok, err = web_fetch._validate_url("https://public.example/")
    assert ok is True, err


# ── HTML extraction ─────────────────────────────────────────────────


def test_extract_title():
    html = "<html><head><title>Hello World</title></head><body>x</body></html>"
    assert web_fetch._extract_title(html) == "Hello World"


def test_extract_title_strips_nested_tags():
    html = "<title>Hi <strong>there</strong></title>"
    assert web_fetch._extract_title(html) == "Hi there"


def test_extract_title_returns_empty_when_missing():
    assert web_fetch._extract_title("<body>no title</body>") == ""


def test_html_to_text_strips_script_style():
    html = """
    <html><head><style>body{color:red}</style>
    <script>alert(1)</script></head>
    <body><h1>Title</h1><p>Hello world.</p></body></html>
    """
    text = web_fetch._html_to_text(html)
    assert "Title" in text
    assert "Hello world" in text
    assert "alert(1)" not in text
    assert "color:red" not in text


def test_html_to_text_decodes_basic_entities():
    html = "<p>Tom &amp; Jerry &lt;3 &quot;cats&quot;</p>"
    text = web_fetch._html_to_text(html)
    assert 'Tom & Jerry <3 "cats"' in text


# ── URL extraction from free text ───────────────────────────────────


def test_extract_urls_finds_pasted_links():
    text = (
        "Replace the sales page with this one: "
        "https://najlaaouda.github.io/Redesign_Price_Page/ "
        "and also see http://example.com/path?x=1 for backup."
    )
    urls = web_fetch.extract_urls(text)
    assert "https://najlaaouda.github.io/Redesign_Price_Page/" in urls
    assert "http://example.com/path?x=1" in urls


def test_extract_urls_strips_trailing_punctuation():
    text = "See https://example.com/page. And https://other.com/x, thanks."
    urls = web_fetch.extract_urls(text)
    assert "https://example.com/page" in urls
    assert "https://other.com/x" in urls


def test_extract_urls_dedups_preserving_order():
    text = "a https://x.com b https://y.com c https://x.com d"
    urls = web_fetch.extract_urls(text)
    assert urls == ["https://x.com", "https://y.com"]


def test_extract_urls_empty_input():
    assert web_fetch.extract_urls("") == []
    assert web_fetch.extract_urls(None) == []  # type: ignore[arg-type]


# ── format_fetch_context ────────────────────────────────────────────


def test_format_fetch_context_renders_success():
    r = web_fetch.FetchResult(
        ok=True,
        url="https://example.com/",
        final_url="https://example.com/",
        status=200,
        content_type="text/html; charset=utf-8",
        title="Example Domain",
        text="This domain is for use in illustrative examples.",
        raw="<html><head><title>Example Domain</title></head><body>...</body></html>",
    )
    ctx = web_fetch.format_fetch_context(r)
    assert "## Reference URL" in ctx
    assert "https://example.com/" in ctx
    assert "Status: 200" in ctx
    assert "Title: Example Domain" in ctx
    assert "Readable text" in ctx
    assert "This domain is for use" in ctx
    assert "Raw HTML" in ctx


def test_format_fetch_context_renders_failure():
    r = web_fetch.FetchResult(
        ok=False,
        url="http://10.0.0.1/",
        status=None,
        error="target host '10.0.0.1' resolves to a private/reserved IP (10.0.0.1) — blocked",
    )
    ctx = web_fetch.format_fetch_context(r)
    assert "Error: " in ctx
    assert "private" in ctx
    # Failure paths shouldn't emit a readable-text section.
    assert "Readable text" not in ctx
