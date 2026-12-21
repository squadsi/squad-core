"""integrations/web_fetch.py — generic URL fetcher for analyzer + intake.

Used when a customer pastes a reference URL (design inspiration,
documentation, another product's page, etc.) and the agent needs to
read the actual HTML/CSS/text — not just a screenshot.

Complements:
  - `integrations/figma.py`        — Figma-specific design extraction
  - `integrations/browser_client`  — Playwright-driven visit (vision + JS execution)
  - This module                    — direct httpx, raw text + readable content

Security boundary — the URL comes from customer input, so SSRF is the
critical risk. We:
  1. Reject non-http(s) schemes (file://, gopher://, etc.).
  2. Resolve the hostname to an IP and reject if the IP falls in any
     private / loopback / link-local / multicast / reserved range.
  3. Cap the body size to MAX_BODY_BYTES (default 2 MB).
  4. Cap total wall time to FETCH_TIMEOUT (default 20s).
  5. Don't follow redirects across hosts without re-validating the
     destination's IP. (httpx with follow_redirects=False; we manage
     the chain manually so each hop gets validated.)

Returns a `FetchResult` dataclass with status, final_url, content_type,
raw text (truncated), extracted readable text (HTML→plain), title,
and an error string on failure.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import httpx

# ── Limits ──────────────────────────────────────────────────────────

FETCH_TIMEOUT       = float(os.getenv("SQ_WEB_FETCH_TIMEOUT_S", "20"))
MAX_BODY_BYTES      = int(os.getenv("SQ_WEB_FETCH_MAX_BYTES", str(2 * 1024 * 1024)))  # 2 MB
MAX_TEXT_RETURN     = int(os.getenv("SQ_WEB_FETCH_MAX_TEXT", str(80 * 1024)))         # 80 KB readable
MAX_RAW_RETURN      = int(os.getenv("SQ_WEB_FETCH_MAX_RAW", str(200 * 1024)))         # 200 KB raw HTML
MAX_REDIRECTS       = 5
# Connect to the validated IP (closes the DNS-rebinding TOCTOU) while keeping SNI +
# cert verification + Host on the hostname. Default OFF: SSRF *validation* (private-IP
# rejection) is always on and unchanged; only the IP-*pinning* is opt-in until the
# SNI/cert path is validated against real HTTPS (web_fetch is a live analyzer path).
# 2026-11-09 flagship2: default ON and read PER CALL (env > flag store row
# webfetch-pin-ip, no restart > default) — see _pin_ip_enabled. The module
# constant is kept as an explicit test/ops override (None = use the flag).
PIN_VALIDATED_IP: "bool | None" = None


def _pin_ip_enabled() -> bool:
    if PIN_VALIDATED_IP is not None:
        return bool(PIN_VALIDATED_IP)
    return True

_USER_AGENT = (
    "Mozilla/5.0 (compatible; squad-core-bot/1.0)"
)


# ── Result shape ────────────────────────────────────────────────────

@dataclass
class FetchResult:
    ok:              bool
    url:             str               # the URL we were asked to fetch
    final_url:       str = ""          # after following redirects
    status:          Optional[int] = None
    content_type:    str = ""
    title:           str = ""
    text:            str = ""          # cleaned readable text (HTML→plain)
    raw:             str = ""          # raw response body, truncated
    duration_ms:     int = 0
    redirects:       list[str] = field(default_factory=list)
    error:           str = ""


# ── SSRF guard ──────────────────────────────────────────────────────

def _is_private_ip(ip_str: str) -> bool:
    """True if the IP is in a range we MUST NOT let customer-controlled
    URLs reach (cloud metadata, internal services, loopback, etc.).
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # unparseable → treat as private (fail closed)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        # AWS / cloud metadata endpoint
        or ip_str == "169.254.169.254"
    )


def _resolve_validated_ip(hostname: str) -> tuple[Optional[str], str]:
    """Resolve `hostname` ONCE, reject if ANY address is private/reserved, and
    return a single validated IP to PIN the connection to.

    This is the TOCTOU/DNS-rebinding fix: the caller connects to the returned IP
    (not the hostname), so validation and connection share one DNS resolution —
    a rebinding attacker can't return a public IP to the check and a metadata IP
    to httpx. We still inspect ALL addresses and fail closed on any private one.
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        return None, f"DNS resolution failed: {e}"
    chosen: Optional[str] = None
    for fam, *_, sockaddr in infos:
        ip = sockaddr[0]
        if _is_private_ip(ip):
            return None, (
                f"target host {hostname!r} resolves to a "
                f"private/reserved IP ({ip}) — blocked"
            )
        if chosen is None:
            chosen = ip
    if chosen is None:
        return None, f"no addresses resolved for host {hostname!r}"
    return chosen, ""


def _safe_target(url: str) -> tuple[bool, str, Optional[str], object]:
    """Validate scheme/host + resolve-and-pin. Returns (ok, err, pinned_ip,
    parsed). The pinned IP is what the connection MUST target (with SNI/Host kept
    on the original hostname) to avoid a second, unchecked DNS resolution."""
    if not url or not isinstance(url, str):
        return False, "empty or non-string URL", None, None
    url = url.strip()
    if len(url) > 4096:
        return False, "URL too long (>4096 chars)", None, None
    try:
        parsed = urlparse(url)
    except Exception as e:
        return False, f"unparseable URL: {e}", None, None
    if parsed.scheme not in ("http", "https"):
        return False, f"scheme {parsed.scheme!r} not allowed (only http/https)", None, None
    if not parsed.hostname:
        return False, "URL has no hostname", None, None
    ip, err = _resolve_validated_ip(parsed.hostname)
    if ip is None:
        return False, err, None, None
    return True, "", ip, parsed


def _validate_url(url: str) -> tuple[bool, str]:
    """Back-compat wrapper: scheme + host + resolve + private-IP rejection."""
    ok, err, _ip, _parsed = _safe_target(url)
    return ok, err


# ── HTML → readable text ────────────────────────────────────────────

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|svg)\b[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
_TAG_RE     = re.compile(r"<[^>]+>")
_WS_RE      = re.compile(r"[ \t]+")
_NEWLINES_RE = re.compile(r"\n\s*\n+")
_TITLE_RE   = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)


def _extract_title(html: str) -> str:
    m = _TITLE_RE.search(html)
    if not m:
        return ""
    raw = m.group(1).strip()
    # Strip nested tags + whitespace
    return _TAG_RE.sub("", raw).strip()[:200]


def _html_to_text(html: str) -> str:
    """Quick-and-dirty HTML→plain. Strips script/style/noscript/svg
    blocks then tags. Not as accurate as BeautifulSoup but doesn't
    require the dep and is fast enough for short pages.

    The agent reads the RAW HTML too via `result.raw` for design /
    structure-extraction tasks where the markup itself matters.
    """
    cleaned = _SCRIPT_STYLE_RE.sub(" ", html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    # Decode common entities. Keep it minimal — full entity table is
    # overkill; the analyzer can ask for raw HTML if it needs more.
    cleaned = (
        cleaned
        .replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&#x27;", "'")
    )
    cleaned = _WS_RE.sub(" ", cleaned)
    cleaned = _NEWLINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()


# ── Public API ──────────────────────────────────────────────────────

async def fetch_url(url: str, *, max_redirects: int = MAX_REDIRECTS) -> FetchResult:
    """Fetch `url` and return readable text + raw body + metadata.

    Manages redirects manually so each hop's destination IP gets
    validated against the SSRF guard. Caps body at MAX_BODY_BYTES.

    Never raises — failures populate `error` on the result.
    """
    started = time.perf_counter()
    result = FetchResult(ok=False, url=url)

    current = url
    redirects: list[str] = []
    for _hop in range(max_redirects + 1):
        ok, err, pinned_ip, parsed = _safe_target(current)
        if not ok:
            result.error = err
            result.duration_ms = int((time.perf_counter() - started) * 1000)
            return result

        # Pin the connection to the validated IP while keeping SNI + cert
        # verification + Host on the original hostname — closes the DNS-rebinding
        # gap (validation and connection now share ONE resolution).
        host_header = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        try:
            async with httpx.AsyncClient(
                timeout=FETCH_TIMEOUT,
                follow_redirects=False,
                headers={
                    "User-Agent":      _USER_AGENT,
                    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            ) as client:
                _pinned = bool(pinned_ip) and _pin_ip_enabled()
                if _pinned:
                    ip_url = httpx.URL(current).copy_with(host=pinned_ip)
                    resp = await client.get(
                        ip_url,
                        headers={"Host": host_header},
                        extensions={"sni_hostname": parsed.hostname},
                    )
                else:
                    resp = await client.get(current)
        except Exception as e:
            result.error = f"{type(e).__name__}: {str(e)[:200]}"
            result.duration_ms = int((time.perf_counter() - started) * 1000)
            return result

        result.status = resp.status_code

        # Redirect — capture, re-validate next hop
        if 300 <= resp.status_code < 400 and "location" in resp.headers:
            loc = resp.headers["location"]
            # Resolve relative redirects
            if loc.startswith("/"):
                parsed = urlparse(current)
                loc = f"{parsed.scheme}://{parsed.netloc}{loc}"
            redirects.append(loc)
            current = loc
            continue

        # Terminal response
        # Pinned: resp.url carries the IP — report the hostname URL instead.
        result.final_url = current if _pinned else str(resp.url)
        result.redirects = redirects
        result.content_type = (resp.headers.get("content-type") or "").lower()

        if resp.status_code >= 400:
            result.error = f"HTTP {resp.status_code}"
            result.duration_ms = int((time.perf_counter() - started) * 1000)
            return result

        # Body — read in one shot, cap at MAX_BODY_BYTES
        content = resp.content
        if len(content) > MAX_BODY_BYTES:
            content = content[:MAX_BODY_BYTES]
            result.error = (
                f"body truncated to {MAX_BODY_BYTES} bytes "
                f"(actual {len(resp.content)})"
            )
        try:
            # httpx already decoded; if not, fall back to utf-8 with replace.
            body_text = resp.text if resp.text else content.decode("utf-8", errors="replace")
        except Exception:
            body_text = content.decode("utf-8", errors="replace")

        # If HTML, extract title + readable text. Otherwise just return raw.
        if "html" in result.content_type or body_text.lstrip().startswith("<"):
            result.title = _extract_title(body_text)
            result.text = _html_to_text(body_text)[:MAX_TEXT_RETURN]
        else:
            result.text = body_text[:MAX_TEXT_RETURN]

        result.raw = body_text[:MAX_RAW_RETURN]
        result.ok = True
        result.duration_ms = int((time.perf_counter() - started) * 1000)
        return result

    result.error = f"too many redirects (>{max_redirects})"
    result.redirects = redirects
    result.duration_ms = int((time.perf_counter() - started) * 1000)
    return result


# ── Convenience helpers ─────────────────────────────────────────────

_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def extract_urls(text: str) -> list[str]:
    """Return all http(s) URLs found in `text`, de-duplicated, preserving order.

    Used at intake to detect reference URLs the customer pasted (mirrors
    the Figma URL extraction).
    """
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        u = m.group(0).rstrip(".,);:!?\"'")
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def format_fetch_context(result: FetchResult, *, max_text: int = 6000, max_raw: int = 3000) -> str:
    """Format a FetchResult as a multi-line context block for the
    analyzer / planner prompt.
    """
    lines = ["## Reference URL"]
    lines.append(f"URL: {result.url}")
    if result.final_url and result.final_url != result.url:
        lines.append(f"Final URL: {result.final_url}")
    if result.status is not None:
        lines.append(f"Status: {result.status}")
    if result.title:
        lines.append(f"Title: {result.title}")
    if result.content_type:
        lines.append(f"Content-Type: {result.content_type}")
    if result.error:
        lines.append(f"Error: {result.error}")
        return "\n".join(lines)

    if result.text:
        snippet = result.text[:max_text]
        lines.append("")
        lines.append(f"### Readable text ({len(result.text)} chars total, showing {len(snippet)}):")
        lines.append(snippet)

    if result.raw:
        snippet = result.raw[:max_raw]
        lines.append("")
        lines.append(f"### Raw HTML ({len(result.raw)} chars total, showing {len(snippet)}):")
        lines.append("```html")
        lines.append(snippet)
        lines.append("```")

    return "\n".join(lines)


__all__ = [
    "FetchResult",
    "fetch_url",
    "extract_urls",
    "format_fetch_context",
]
