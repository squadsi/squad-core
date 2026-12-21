"""security/admin_credentials.py — retire the static ADMIN_WEB_TOKEN (2026-11-09).

Two pieces, one module, used by EVERY admin gate (verify_admin_token,
verify_super_admin — both copies —, api/context, the ops websocket, the
admin-login/admin-token exchanges, the error webhook, github_app callers…):

1. The static-token kill switch — SQ_DISABLE_STATIC_ADMIN_TOKEN, default ON
   (= the static ADMIN_WEB_TOKEN is NOT accepted anywhere). Out-of-band
   rollback without the API: set the env var to ``off`` (EB env / SSM) —
   off / 0 / false / no re-enable the static token. Every gate goes
   through static_token_ok(), so there is one switch, not nine drifting copies.
   A request that still presents the static value while it is disabled logs
   admin_auth.static_token_rejected (where / method / path / user-agent
   family — never the value) so a forgotten caller is named in the logs.

2. Per-tool, scoped, revocable service tokens (admin-service-tokens,
   default on). A token is sqsvc_<random>; only its SHA-256 lives in the
   DB (admin_service_tokens, alembic 111) — the plaintext lives only in the
   caller's secret store (AWS Secrets Manager). Sent like the old token, in
   the x-admin-token header. Scopes:
     * read        — super-admin visibility, safe methods only (GET/HEAD/OPTIONS)
     * super_admin — every admin + super-admin route
     * webhook     — only the generic error webhook (/webhook/errors)
   Revoke = revoked_at set (python -m security.admin_credentials revoke
   --name X, run inside the container via SSM — no HTTP token needed);
   effective within the 30 s lookup cache. Unknown / revoked / expired /
   wrong-scope tokens fail closed and log admin_auth.service_token_rejected.
   DB errors fail closed.

CLI (inside the agent container; never prints a token or a hash):
    python -m security.admin_credentials register --name NAME --scope read --sha256 HEX [--expires-days N]
    python -m security.admin_credentials revoke --name NAME
    python -m security.admin_credentials list
The token itself is generated OUTSIDE the container (ops box), written
straight into Secrets Manager, and only its SHA-256 is passed here.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time

from observability.logging import get_logger

_log = get_logger("security.admin_credentials")

STATIC_FLAG = "SQ_DISABLE_STATIC_ADMIN_TOKEN"
SERVICE_PREFIX = "sqsvc_"
SCOPES = ("read", "super_admin", "webhook")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_OFF = ("off", "0", "false", "no")

_CACHE_TTL_S = 30.0
_LAST_USED_EVERY_S = 300.0
_cache: dict[str, tuple[dict | None, float]] = {}
_last_used_mark: dict[str, float] = {}


# ── 1. static token kill switch ─────────────────────────────────────────────

def static_token_disabled() -> bool:
    """squad-core default OFF: the static ADMIN_WEB_TOKEN (env / file) is
    accepted when set. Set SQ_DISABLE_STATIC_ADMIN_TOKEN=on once you have
    moved scripts to per-tool service tokens."""
    raw = (os.getenv(STATIC_FLAG) or "off").strip().lower()
    return raw not in _OFF


def static_token_matches(tok: str | None) -> bool:
    """Constant-time compare with the static ADMIN_WEB_TOKEN value, ignoring the
    kill switch. The value comes from env ADMIN_WEB_TOKEN or ADMIN_WEB_TOKEN_FILE
    (security/admin_static_secret.py); "" when unset = no match."""
    from security.admin_static_secret import current as _static_value

    expected = _static_value()
    tok = (tok or "").removeprefix("Bearer ").strip()
    return bool(expected and tok and hmac.compare_digest(tok.encode(), expected.encode()))


def _ua_family(request) -> str:
    try:
        ua = (request.headers.get("user-agent") or "") if request is not None else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("admin_auth.ua_unreadable", error=type(e).__name__)
        ua = ""
    m = re.match(r"[A-Za-z][A-Za-z0-9._-]{0,30}", ua)
    return m.group(0) if m else ("none" if not ua else "other")


def _source_class(request) -> str:
    """internal / external — no IP is logged. Behind nginx the real client is the
    first X-Forwarded-For hop; a call without XFF came straight over the docker
    network (worker -> agent, docker exec curl)."""
    import ipaddress

    try:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        host = xff or (getattr(getattr(request, "client", None), "host", "") or "")
        if not host:
            return "internal"
        ip = ipaddress.ip_address(host)
        return "internal" if (ip.is_private or ip.is_loopback) else "external"
    except Exception as e:  # noqa: BLE001
        _log.debug("admin_auth.source_unreadable", error=type(e).__name__)
        return "unknown"


def _req_meta(request) -> dict:
    if request is None:
        return {}
    try:
        return {"method": getattr(request, "method", "") or "WS",
                "path": str(request.url.path)[:120], "ua": _ua_family(request),
                "src": _source_class(request)}
    except Exception as e:  # noqa: BLE001
        _log.debug("admin_auth.meta_unreadable", error=type(e).__name__)
        return {}


def static_token_ok(tok: str | None, request=None, where: str = "") -> bool:
    """THE static-token check for every gate: value matches AND the kill
    switch is off. A matching value while disabled is logged (never the value)."""
    if not static_token_matches(tok):
        return False
    if static_token_disabled():
        _log.warning("admin_auth.static_token_rejected", where=where, **_req_meta(request))
        return False
    _log.info("admin_auth.static_token_used", where=where, **_req_meta(request))
    return True


def token_sha256(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def _lookup(digest: str) -> dict | None:
    """Row for this digest (any state) or None. Raises on DB error."""
    import db

    with db.get_cursor() as cur:
        cur.execute(
            "SELECT name, scope, expires_at, revoked_at FROM admin_service_tokens "
            "WHERE token_sha256 = %s",
            (digest,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def _touch_last_used(name: str) -> None:
    now = time.monotonic()
    if now - _last_used_mark.get(name, -1e9) < _LAST_USED_EVERY_S:
        return
    _last_used_mark[name] = now
    try:
        import db

        with db.get_cursor() as cur:
            cur.execute("UPDATE admin_service_tokens SET last_used_at = now() WHERE name = %s", (name,))
    except Exception as e:  # noqa: BLE001 — bookkeeping only
        _log.debug("admin_auth.last_used_failed", error=type(e).__name__)


def _reject(reason: str, request, name: str = "") -> None:
    _log.warning("admin_auth.service_token_rejected", reason=reason, name=name, **_req_meta(request))


def service_principal(tok: str | None, request=None, need: str = "super_admin") -> dict | None:
    """{"name", "scope"} when tok is a live service token whose scope covers
    need for this request, else None (fails closed).

    need: "admin" (tenant-admin gates), "super_admin", or "webhook"."""
    tok = (tok or "").removeprefix("Bearer ").strip()
    if not tok.startswith(SERVICE_PREFIX) or len(tok) < len(SERVICE_PREFIX) + 32:
        return None
    digest = token_sha256(tok)
    now = time.monotonic()
    hit = _cache.get(digest)
    if hit and hit[1] > now:
        row = hit[0]
    else:
        try:
            row = _lookup(digest)
        except Exception as e:  # noqa: BLE001 — fail closed, say why
            _log.warning("admin_auth.service_token_lookup_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
            return None
        _cache[digest] = (row, now + _CACHE_TTL_S)
    if not row:
        _reject("unknown", request)
        return None
    name = str(row.get("name") or "")
    if row.get("revoked_at"):
        _reject("revoked", request, name)
        return None
    exp = row.get("expires_at")
    if exp is not None:
        import datetime as _dt

        if exp <= _dt.datetime.now(_dt.timezone.utc):
            _reject("expired", request, name)
            return None
    scope = str(row.get("scope") or "")
    method = (getattr(request, "method", None) or "GET").upper() if request is not None else "GET"
    if need == "webhook":
        ok = scope in ("webhook", "super_admin")
    elif scope == "super_admin":
        ok = True
    elif scope == "read":
        ok = method in SAFE_METHODS
    else:  # a webhook-only token on an admin route
        ok = False
    if not ok:
        _reject("scope", request, name)
        return None
    _touch_last_used(name)
    return {"name": name, "scope": scope}


def presented_token(request) -> str:
    """The x-admin-token header value (Bearer prefix tolerated) — audit use only;
    gates read their own x_admin_token parameter."""
    try:
        return (request.headers.get("x-admin-token") or "").removeprefix("Bearer ").strip()
    except Exception as e:  # noqa: BLE001
        _log.debug("admin_auth.header_unreadable", error=type(e).__name__)
        return ""


def service_actor(request) -> str | None:
    """'svc:<name>' for audit rows when the request carries a live service
    token, else None."""
    tok = presented_token(request)
    if not tok.startswith(SERVICE_PREFIX):
        return None
    p = service_principal(tok, request, need="admin")
    return f"svc:{p['name']}" if p else None


def clear_cache() -> None:
    _cache.clear()
    _last_used_mark.clear()


# ── CLI (run inside the container via SSM; never prints secrets) ────────────

def _out(line: str) -> None:
    import sys

    sys.stdout.write(line + "\n")


def _cli(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m security.admin_credentials")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register")
    r.add_argument("--name", required=True)
    r.add_argument("--scope", required=True, choices=SCOPES)
    r.add_argument("--sha256", required=True)
    r.add_argument("--expires-days", type=int, default=0)
    r.add_argument("--created-by", default="ops")
    v = sub.add_parser("revoke")
    v.add_argument("--name", required=True)
    sub.add_parser("list")
    a = ap.parse_args(argv)

    import db

    if a.cmd == "register":
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,62}", a.name):
            _out("bad name")
            return 2
        if not re.fullmatch(r"[0-9a-f]{64}", a.sha256):
            _out("bad sha256")
            return 2
        with db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO admin_service_tokens (name, scope, token_sha256, created_by, expires_at) "
                "VALUES (%s, %s, %s, %s, CASE WHEN %s > 0 THEN now() + make_interval(days => %s) END) "
                "ON CONFLICT (name) DO UPDATE SET scope = EXCLUDED.scope, token_sha256 = EXCLUDED.token_sha256, "
                "created_by = EXCLUDED.created_by, created_at = now(), expires_at = EXCLUDED.expires_at, "
                "revoked_at = NULL, last_used_at = NULL",
                (a.name, a.scope, a.sha256, a.created_by[:60], a.expires_days, a.expires_days),
            )
        _out(f"registered {a.name} scope={a.scope}")
        return 0
    if a.cmd == "revoke":
        with db.get_cursor() as cur:
            cur.execute("UPDATE admin_service_tokens SET revoked_at = now() WHERE name = %s AND revoked_at IS NULL",
                        (a.name,))
            n = cur.rowcount
        _out(f"revoked {a.name} rows={n}")
        return 0
    with db.get_cursor() as cur:
        cur.execute("SELECT name, scope, created_by, created_at, expires_at, revoked_at, last_used_at "
                    "FROM admin_service_tokens ORDER BY name")
        for row in cur.fetchall():
            row = dict(row)
            _out(" ".join(f"{k}={row.get(k)}" for k in
                           ("name", "scope", "created_by", "created_at", "expires_at", "revoked_at", "last_used_at")))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())
