"""security/github_install_state.py — signed, single-use, short-lived `state`
for the GitHub App installation flow.

Why: GitHub redirects the browser to our Setup URL with
?installation_id=N&setup_action=install&state=S. installation_id is plain
query-string data — anyone can type any number, and GitHub's docs warn about
exactly that. state is the half of the binding we control:

  * minted by GET /api/github/install for the logged-in (tenant_id, user_id),
  * HMAC-SHA256 signed with a key derived from an existing server secret,
  * expires after STATE_TTL_SECONDS (15 min default),
  * single-use: its nonce is burned (Redis SET NX, shared across uvicorn
    workers / instances; in-process fallback when Redis is down).

The token is self-contained, so it survives the 3-worker uvicorn layout (the
previous in-process dict only matched roughly 1/3 of callbacks).

NOTE: state proves the callback belongs to an install flow THIS user started.
It does not, on its own, prove the installation_id in the same URL came from
that flow — see api/github_app.py _bind_installation for the ownership check
that sits on top (user-to-server /user/installations, or a fresh-install
check).

Format: base64url(json payload) "." base64url(hmac)   payload keys:
  v=1, t=tenant_id, u=user_id, n=nonce, iat, exp, r=post-install redirect

Other OAuth flows reuse this with a `purpose` (e.g. "slack-install" in
api/slack_oauth.py): each purpose derives its own HMAC key and nonce
namespace, so a state minted for one flow never verifies in another. The
default purpose keeps the GitHub key/namespace byte-identical.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.github_install_state")

STATE_TTL_SECONDS = int(os.getenv("SQ_GITHUB_INSTALL_STATE_TTL", "900"))
_KDF_LABEL = b"squadcode/github-app-install-state/v1"
_NONCE_KEY_PREFIX = "sq:gh_install_state:"
GITHUB_PURPOSE = "github-install"
# Secrets tried in order; the first non-empty one is used (domain-separated
# through _KDF_LABEL, so the raw secret is never the HMAC key itself).
_SECRET_ENV_ORDER = ("SQ_GITHUB_INSTALL_STATE_SECRET", "ADMIN_JWT_SECRET", "SESSION_SECRET")


class InstallStateError(Exception):
    """Rejected state. code is a short machine string (used as the portal's
    ?github_error=), status the HTTP status to answer with."""

    def __init__(self, code: str, status: int, detail: str = ""):
        self.code = code
        self.status = status
        self.detail = detail or code
        super().__init__(f"{code} ({status}): {self.detail}")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _kdf_label(purpose: str) -> bytes:
    if purpose == GITHUB_PURPOSE:
        return _KDF_LABEL
    return f"squadcode/oauth-state/{purpose}/v1".encode()


def _nonce_prefix(purpose: str) -> str:
    if purpose == GITHUB_PURPOSE:
        return _NONCE_KEY_PREFIX
    return f"sq:oauth_state:{purpose}:"


def _signing_key(purpose: str = GITHUB_PURPOSE) -> Optional[bytes]:
    """Key = HMAC(server_secret, label). Server secret: an explicit
    SQ_GITHUB_INSTALL_STATE_SECRET, else ADMIN_JWT_SECRET (required in prod by
    security/admin_jwt.py), else an explicitly-set SESSION_SECRET, else the
    GitHub App private key (always present when the install flow can work at
    all, identical on every worker/instance). None -> nothing to sign with."""
    for name in _SECRET_ENV_ORDER:
        value = os.getenv(name, "").strip()
        if value:
            return hmac.new(value.encode(), _kdf_label(purpose), hashlib.sha256).digest()
    try:
        from identity.github_app_key import get_github_app_private_key
        pem = (get_github_app_private_key() or "").strip()
    except Exception as e:
        _log.warning("github_install_state.private_key_unavailable", error=str(e)[:200])
        pem = ""
    if pem:
        return hmac.new(pem.encode(), _kdf_label(purpose), hashlib.sha256).digest()
    return None


def _sign(key: bytes, body: str) -> str:
    return _b64e(hmac.new(key, body.encode("ascii"), hashlib.sha256).digest())


def mint_state(tenant_id: str, user_id: str, redirect: str = "/integrations",
               now: Optional[float] = None, purpose: str = GITHUB_PURPOSE) -> str:
    """Return a signed state for (tenant_id, user_id). Raises
    InstallStateError(503) when no signing secret is configured."""
    if not tenant_id or not user_id:
        raise InstallStateError("no_session", 401, "tenant and user are required")
    key = _signing_key(purpose)
    if key is None:
        raise InstallStateError("state_unavailable", 503, "no server secret to sign install state")
    issued = int(now if now is not None else time.time())
    payload = {
        "v": 1,
        "t": str(tenant_id),
        "u": str(user_id),
        "n": secrets.token_urlsafe(18),
        "iat": issued,
        "exp": issued + STATE_TTL_SECONDS,
        "r": redirect or "/integrations",
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return f"{body}.{_sign(key, body)}"


def peek_state(state: Optional[str], purpose: str = GITHUB_PURPOSE) -> Optional[dict]:
    """Signature-checked payload WITHOUT expiry / binding / nonce checks.
    Only for cosmetic use (picking the post-install redirect for an error
    page). Never authorise anything off this."""
    if not state or "." not in state:
        return None
    key = _signing_key(purpose)
    if key is None:
        return None
    body, _, sig = state.partition(".")
    if not hmac.compare_digest(_sign(key, body), sig):
        return None
    try:
        payload = json.loads(_b64d(body))
    except Exception as e:
        _log.warning("github_install_state.payload_undecodable", error=str(e)[:200])
        return None
    return payload if isinstance(payload, dict) else None


def verify_state(state: Optional[str], tenant_id: str, user_id: str,
                 now: Optional[float] = None, purpose: str = GITHUB_PURPOSE) -> dict:
    """Validate signature, expiry and the (tenant_id, user_id) binding.
    Does NOT burn the nonce — call consume_nonce() right before acting on
    it. Raises InstallStateError on any failure."""
    if not state:
        raise InstallStateError("missing_state", 400,
                                "install was not started from Squad (no state)")
    if _signing_key(purpose) is None:
        raise InstallStateError("state_unavailable", 503, "no server secret to verify install state")
    payload = peek_state(state, purpose)
    if payload is None or payload.get("v") != 1:
        raise InstallStateError("invalid_state", 403, "state signature invalid")
    current = int(now if now is not None else time.time())
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        raise InstallStateError("invalid_state", 403, "state expiry malformed") from None
    if current > exp:
        raise InstallStateError("expired_state", 400, "install state expired; start again")
    tenant_ok = hmac.compare_digest(str(payload.get("t") or ""), str(tenant_id or ""))
    user_ok = hmac.compare_digest(str(payload.get("u") or ""), str(user_id or ""))
    if not (tenant_ok and user_ok):
        raise InstallStateError("state_mismatch", 403,
                                "install state belongs to a different tenant/user")
    if not payload.get("n"):
        raise InstallStateError("invalid_state", 403, "state nonce missing")
    return payload


# ── single-use nonce store ────────────────────────────────────────────────
_local_used: dict[str, float] = {}
_local_lock = threading.Lock()


def _redis():
    """Shared Redis client (None when unavailable). Seam for tests."""
    try:
        from identity.resolver import _get_redis
        return _get_redis()
    except Exception as e:
        _log.warning("github_install_state.redis_unavailable", error=str(e)[:200])
        return None


def consume_nonce(nonce: str, ttl: int = STATE_TTL_SECONDS + 60, purpose: str = GITHUB_PURPOSE) -> bool:
    """Burn nonce. True the first time, False on any replay. Redis SET NX
    when available (shared across workers/instances); otherwise an
    in-process map (cross-worker replays are then still bounded by the
    state's expiry and its tenant/user binding)."""
    if not nonce:
        return False
    client = _redis()
    if client is not None:
        try:
            return bool(client.set(f"{_nonce_prefix(purpose)}{nonce}", "1", nx=True, ex=int(ttl)))
        except Exception as e:
            _log.warning("github_install_state.redis_nonce_failed", error=str(e)[:200])
    now = time.time()
    with _local_lock:
        for key, expires in list(_local_used.items()):
            if expires < now:
                _local_used.pop(key, None)
        local_key = f"{_nonce_prefix(purpose)}{nonce}"
        if local_key in _local_used:
            return False
        _local_used[local_key] = now + ttl
        return True
