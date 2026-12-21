"""Live probe (2026-08-07) — the root fix: let Squad OBSERVE the running system.

Squad reads code but never runs the live system, so it's blind to bugs that only
manifest in the request flow (routing, iframe/asset loads, prod-only 404s,
same-origin/CDN/auth). This gives diagnosis a read-only, SSRF-guarded HTTP probe:
hit the failing URL + the suspected backend, see status/shape (SPA-shell vs API
vs error) — exactly what localized the SCORM "iframe shows the dashboard" bug
(the proxy URL returned the SPA index.html).

SAFETY (enforced here in Python, never by prompt): read-only methods only;
target host must be a REGISTERED workspace domain (or subdomain); private/
link-local/loopback/metadata IPs are hard-denied (SSRF); bounded timeout +
body size + redirects. Flag `live_probe` default off.

Design: workspace/SQUAD_LIVE_VERIFICATION_DESIGN_2026-08-07.md
"""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse

from observability.logging import get_logger

_log = get_logger("squadcode.live_probe")

_READ_ONLY = {"GET", "HEAD"}
_MAX_BODY = 8192          # bytes of body we keep
_TIMEOUT = 10            # seconds
_SPA_MARKERS = re.compile(
    r"<app-root|ng-version|__NEXT_DATA__|<div id=\"root\"|window\.__NUXT__", re.I)


def _host_is_private(host: str) -> bool:
    """True if the host resolves to a private/loopback/link-local/metadata IP —
    the SSRF deny set. Resolution failure → treat as private (fail-closed)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        _log.debug("host resolve failed for %s (fail-closed → private): %s", host, e)
        return True
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError as e:
            _log.debug("unparseable IP %s for host %s (fail-closed): %s", ip, host, e)
            return True
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast
                or str(addr) == "169.254.169.254"):
            return True
    return False


def _domain_allowed(host: str, allowed_domains) -> bool:
    """The host must equal, or be a subdomain of, a registered workspace domain.
    Pure; case-insensitive; ignores ports."""
    if not host or not allowed_domains:
        return False
    h = host.split(":")[0].strip().lower().rstrip(".")
    for d in allowed_domains:
        dd = (d or "").split("//")[-1].split("/")[0].split(":")[0].strip().lower().rstrip(".")
        if not dd:
            continue
        if h == dd or h.endswith("." + dd):
            return True
    return False


def url_is_safe(url: str, allowed_domains) -> tuple[bool, str]:
    """(ok, reason). Enforces https(s) scheme, registered domain, non-private IP.
    Pure except the DNS resolve in _host_is_private. Never raises."""
    try:
        p = urlparse(url or "")
        if p.scheme not in ("http", "https"):
            return False, f"scheme not http(s): {p.scheme!r}"
        host = p.hostname or ""
        if not host:
            return False, "no host"
        if not _domain_allowed(host, allowed_domains):
            return False, f"host {host!r} not a registered workspace domain"
        if _host_is_private(host):
            return False, f"host {host!r} resolves to a private/blocked IP"
        return True, "ok"
    except Exception as e:
        _log.debug("url_is_safe parse error for %s: %s", url, e)
        return False, f"parse error: {e}"


def classify_response(status: int, content_type: str, body_head: str) -> str:
    """The load-bearing signal: what did the URL actually return?
    spa_shell | api_json | backend_error | redirect | asset | ok_html. Pure."""
    ct = (content_type or "").lower()
    if 300 <= status < 400:
        return "redirect"
    if status >= 400:
        return "backend_error"
    if "json" in ct:
        return "api_json"
    if "html" in ct:
        return "spa_shell" if _SPA_MARKERS.search(body_head or "") else "ok_html"
    if any(t in ct for t in ("javascript", "css", "image", "font", "octet-stream")):
        return "asset"
    return "ok_other"


def probe(url: str, allowed_domains, *, method: str = "GET",
          headers: dict | None = None) -> dict:
    """Read-only, SSRF-guarded HTTP probe. Returns a structured observation:
    {ok, url, status, content_type, size, classification, headers, body_head,
    error}. Never raises; a blocked/failed probe returns ok=False + reason."""
    method = (method or "GET").upper()
    if method not in _READ_ONLY:
        return {"ok": False, "url": url, "error": f"method {method} not read-only"}
    safe, reason = url_is_safe(url, allowed_domains)
    if not safe:
        _log.warning("live_probe BLOCKED %s: %s", url, reason)
        return {"ok": False, "url": url, "error": f"blocked: {reason}"}
    try:
        import requests  # noqa: PLC0415
        r = requests.request(
            method, url, headers=headers or {}, timeout=_TIMEOUT,
            allow_redirects=False, stream=True)
        body = "" if method == "HEAD" else r.raw.read(_MAX_BODY, decode_content=True)
        body_head = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)
        ct = r.headers.get("content-type", "")
        cls = classify_response(r.status_code, ct, body_head)
        keep = {k: v for k, v in r.headers.items()
                if k.lower() in ("content-type", "location", "server", "x-cache",
                                 "via", "cache-control", "www-authenticate")}
        _log.info("live_probe %s → %s %s [%s]", url, r.status_code, ct[:40], cls)
        return {"ok": True, "url": url, "status": r.status_code,
                "content_type": ct, "size": len(body_head), "classification": cls,
                "headers": keep, "body_head": body_head[:600]}
    except Exception as e:
        _log.debug("live_probe error %s: %s", url, e)
        return {"ok": False, "url": url, "error": f"{type(e).__name__}: {str(e)[:160]}"}
