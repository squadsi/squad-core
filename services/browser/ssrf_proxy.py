"""
services/browser/ssrf_proxy.py — egress guard for the browser service.

Chromium is launched with --proxy-server pointing at this in-process proxy
(127.0.0.1, loopback forced through the proxy), so EVERY network request the
page makes — top-level navigation, every redirect hop, iframes, images,
fetch/XHR, websockets — is resolved and checked HERE before a socket is
opened:

  * the host must resolve, and EVERY resolved address must be globally
    routable (no loopback, RFC1918, CGNAT, link-local / cloud metadata
    169.254.169.254, reserved, multicast, unspecified, IPv4-mapped forms);
  * the upstream connection goes to the exact IP that was checked (no DNS
    rebinding window between check and connect).

A URL-level pre-check (url_is_public) is not enough on its own: Playwright's
route() does not see redirect hops (verified with Playwright 1.48: a 302 to a
private host is followed without the route handler being called).

SQ_BROWSER_ALLOW_PRIVATE=true disables the address check (local dev against
a localhost preview only — never in production).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from urllib.parse import urlsplit

_log = logging.getLogger("sq_browser.ssrf")

_HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive"}
STATS = {"allowed": 0, "blocked": 0}


def allow_private() -> bool:
    return (os.getenv("SQ_BROWSER_ALLOW_PRIVATE") or "").strip().lower() in ("1", "true", "yes", "on")


def ip_is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6 and ip.sixtofour is not None:
        ip = ip.sixtofour
    return bool(ip.is_global) and not (ip.is_multicast or ip.is_loopback or ip.is_link_local
                                       or ip.is_private or ip.is_reserved or ip.is_unspecified)


async def resolve_public(host: str, port: int) -> str | None:
    """First public address for host (IPv4 preferred) when ALL resolved
    addresses are public, else None."""
    if not host:
        return None
    host = host.strip("[]")
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return None
    addrs = [i[4][0] for i in infos]
    if not addrs:
        return None
    if allow_private():
        return addrs[0]
    if not all(ip_is_public(a) for a in addrs):
        return None
    v4 = [a for a in addrs if ":" not in a]
    return (v4 or addrs)[0]


def url_is_public(url: str) -> bool:
    """Synchronous pre-check for entry URLs (http/https + public host)."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if allow_private():
            return True
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        addrs = {i[4][0] for i in infos}
        return bool(addrs) and all(ip_is_public(a) for a in addrs)
    except (socket.gaierror, UnicodeError, OSError, ValueError):
        return False


def _split_hostport(target: str, default_port: int) -> tuple[str, int]:
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, _, port = target.rpartition(":") if target.count(":") == 1 else (target, "", "")
    return host, int(port) if port.isdigit() else default_port


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            writer.close()
        except (ConnectionError, OSError, RuntimeError):
            pass


async def _deny(writer: asyncio.StreamWriter, host: str, why: str) -> None:
    STATS["blocked"] += 1
    _log.warning("ssrf: blocked %s (%s)", host[:120], why)
    body = f"blocked by Squad browser egress guard: {why}\n".encode()
    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                 + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    try:
        await writer.drain()
    finally:
        writer.close()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    lines = head.decode("latin-1").split("\r\n")
    try:
        method, target, version = lines[0].split(" ", 2)
    except ValueError:
        writer.close()
        return
    if method.upper() == "CONNECT":
        host, port = _split_hostport(target, 443)
        ip = await resolve_public(host, port)
        if not ip:
            await _deny(writer, host, "non-public or unresolvable target")
            return
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
        except (OSError, asyncio.TimeoutError):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            writer.close()
            return
        STATS["allowed"] += 1
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, uw), _pipe(ur, writer))
        return
    u = urlsplit(target)
    if u.scheme != "http" or not u.hostname:
        await _deny(writer, target, "only absolute http:// URLs are proxied")
        return
    port = u.port or 80
    ip = await resolve_public(u.hostname, port)
    if not ip:
        await _deny(writer, u.hostname, "non-public or unresolvable target")
        return
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    hdrs = [ln for ln in lines[1:] if ln and ln.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
    try:
        ur, uw = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
    except (OSError, asyncio.TimeoutError):
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        writer.close()
        return
    STATS["allowed"] += 1
    # One request per proxy connection (Connection: close) so a reused client
    # connection can never carry a second, unchecked target.
    uw.write((f"{method} {path} {version}\r\n" + "\r\n".join(hdrs)
              + "\r\nConnection: close\r\n\r\n").encode("latin-1"))
    await uw.drain()
    up = asyncio.ensure_future(_pipe(reader, uw))
    await _pipe(ur, writer)
    up.cancel()


async def start(host: str = "127.0.0.1", port: int = 0) -> tuple[asyncio.AbstractServer, int]:
    server = await asyncio.start_server(_handle, host, port, limit=1 << 16)
    bound = server.sockets[0].getsockname()[1]
    _log.info("ssrf egress proxy listening on %s:%s (allow_private=%s)", host, bound, allow_private())
    return server, bound
