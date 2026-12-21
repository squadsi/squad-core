"""SSRF resolve-and-pin guard (web_fetch). The module imports httpx at top, so we
SOURCE-EXTRACT the pure guard fns and exec them with a fake `socket` — no httpx,
no network. Verifies the TOCTOU fix: one resolution, pin the validated IP, reject
any private/metadata address (incl. DNS-rebinding multi-answer).
"""
from __future__ import annotations

import ast
import ipaddress
import pathlib
from urllib.parse import urlparse

_SRC = (pathlib.Path(__file__).resolve().parents[1] / "integrations/web_fetch.py").read_text()


def _load(getaddrinfo):
    tree = ast.parse(_SRC)
    want = {"_is_private_ip", "_resolve_validated_ip", "_safe_target", "_validate_url"}
    segs = [ast.get_source_segment(_SRC, n) for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name in want]

    class _FakeSocket:
        gaierror = OSError

        @staticmethod
        def getaddrinfo(host, *a, **k):
            return getaddrinfo(host)

    ns = {"socket": _FakeSocket, "ipaddress": ipaddress, "urlparse": urlparse,
          "Optional": object}
    exec("\n".join(segs), ns)
    return ns


def _ai(*ips):
    return lambda host: [(2, 1, 6, "", (ip, 0)) for ip in ips]


def test_public_host_resolves_and_pins():
    ns = _load(_ai("93.184.216.34"))
    ip, err = ns["_resolve_validated_ip"]("example.com")
    assert ip == "93.184.216.34" and err == ""


def test_private_ip_blocked():
    ns = _load(_ai("10.0.0.5"))
    ip, err = ns["_resolve_validated_ip"]("internal.example.com")
    assert ip is None and "private" in err


def test_metadata_ip_blocked():
    ns = _load(_ai("169.254.169.254"))
    ip, err = ns["_resolve_validated_ip"]("metadata.example")
    assert ip is None and "private" in err


def test_rebinding_multi_answer_fails_closed():
    # one public + one metadata answer ⇒ reject (we check ALL, pin none)
    ns = _load(_ai("93.184.216.34", "169.254.169.254"))
    ip, err = ns["_resolve_validated_ip"]("rebind.example")
    assert ip is None and "private" in err


def test_safe_target_returns_pinned_ip_and_hostname():
    ns = _load(_ai("93.184.216.34"))
    ok, err, ip, parsed = ns["_safe_target"]("https://docs.aws.amazon.com/acm/x")
    assert ok and ip == "93.184.216.34" and parsed.hostname == "docs.aws.amazon.com"


def test_safe_target_rejects_bad_scheme():
    ns = _load(_ai("93.184.216.34"))
    ok, err, ip, parsed = ns["_safe_target"]("ftp://example.com/x")
    assert not ok and "scheme" in err


def test_safe_target_dns_failure():
    def _boom(host):
        raise OSError("nxdomain")
    ns = _load(_boom)
    ok, err, ip, parsed = ns["_safe_target"]("https://nope.example/x")
    assert not ok and "DNS resolution failed" in err


def test_validate_url_backcompat():
    assert _load(_ai("93.184.216.34"))["_validate_url"]("https://example.com") == (True, "")
    assert _load(_ai("127.0.0.1"))["_validate_url"]("https://x.example")[0] is False
