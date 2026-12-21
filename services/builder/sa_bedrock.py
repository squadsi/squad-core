"""Single-agent sessions - builder side.

Why here (2026-12-13 hardening): the Claude Code CLI's Bash tool runs whatever
the model decides. In the agent/worker containers that shell (uid squadcode)
can read /run/sq-secrets (EB role creds, GitHub App key) and the CLI's own env.
Claude Code's env scrub needs bubblewrap, and bubblewrap cannot create its
namespaces under Docker's default seccomp profile + masked /proc (verified on
the prod host, docker 25) - enabling it would mean seccomp=unconfined +
systempaths=unconfined on containers that hold the platform's keys. So:

  * the CLI runs HERE as an untrusted /run child: demoted to the workspace
    owner's uid, no supplementary groups (no docker.sock), allowlisted env,
    nothing from the agent's /run/sq-secrets mounted;
  * it gets NO AWS credentials. Its Bedrock calls go to this server
    (ANTHROPIC_BEDROCK_BASE_URL=http://127.0.0.1:8500/sa-bedrock/<grant>,
    CLAUDE_CODE_SKIP_BEDROCK_AUTH=1). The server - root, whose memory and
    /proc/<pid>/environ the demoted child cannot read - SigV4-signs each call
    with the short-lived sq-single-agent-bedrock role credentials the agent
    sent for this one session, and forwards it to bedrock-runtime;
  * a grant is loopback-only, model-allowlisted (invoke / stream / count
    tokens on the Squad models only), call-capped and dies with the session.
    The shell can at most make more model calls through the grant while the
    session lives; it can never read or exfiltrate a credential.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Iterator, Optional

DEFAULT_MODELS = ("global.anthropic.claude-sonnet-5-5", "global.anthropic.claude-haiku-5-5")
_OPS = ("invoke", "invoke-with-response-stream", "count-tokens")
_PATH_RE = re.compile(r"^model/([^/]+)/(" + "|".join(re.escape(o) for o in _OPS) + r")$")
_FWD_HEADERS = ("content-type", "accept")
MAX_CALLS = int(os.getenv("SQ_SA_PROXY_MAX_CALLS", "600"))
MAX_BODY = int(os.getenv("SQ_SA_PROXY_MAX_BODY", str(20 * 1024 * 1024)))
LOOPBACK = ("127.0.0.1", "::1")


def allowed_models() -> tuple[str, ...]:
    raw = os.getenv("SQ_SA_MODELS", "").strip()
    return tuple(m.strip() for m in raw.split(",") if m.strip()) or DEFAULT_MODELS


@dataclass
class Grant:
    access_key: str
    secret_key: str
    session_token: str
    region: str
    models: tuple
    expires_at: float
    calls: int = 0
    denied: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __repr__(self) -> str:  # never print credentials
        return f"Grant(region={self.region}, models={self.models}, calls={self.calls}, denied={self.denied})"


_GRANTS: dict = {}


def open_grant(creds: dict, *, region: str, models: tuple = (), ttl_s: int = 3600) -> str:
    """Register one session's Bedrock credentials; returns the opaque grant id."""
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        if not str(creds.get(k) or "").strip():
            raise ValueError(f"missing {k}")
    if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region or ""):
        raise ValueError("bad region")
    allow = allowed_models()
    models = tuple(m for m in (models or allow) if m in allow)
    if not models:
        raise ValueError("no allowed model")
    gid = secrets.token_urlsafe(32)
    _GRANTS[gid] = Grant(str(creds["AWS_ACCESS_KEY_ID"]), str(creds["AWS_SECRET_ACCESS_KEY"]),
                         str(creds["AWS_SESSION_TOKEN"]), region, models,
                         time.time() + max(60, int(ttl_s)))
    return gid


def close_grant(gid: str):
    return _GRANTS.pop(gid, None)


def _live(gid: str):
    g = _GRANTS.get(gid)
    if g is None:
        return None
    if time.time() > g.expires_at:
        _GRANTS.pop(gid, None)
        return None
    return g


def check(gid: str, path: str, client_host: str):
    """(grant, model_id, op) or (None, reason, '') - pure policy, no I/O."""
    g = _GRANTS.get(gid)
    if client_host not in LOOPBACK:
        if g is not None:
            g.denied += 1
        return None, "not loopback", ""
    g = _live(gid)
    if g is None:
        return None, "no grant", ""
    m = _PATH_RE.match(urllib.parse.unquote(path or "").lstrip("/"))
    if not m or m.group(1) not in g.models:
        g.denied += 1
        return None, ("model not allowed" if m else "path not allowed"), ""
    with g.lock:
        if g.calls >= MAX_CALLS:
            g.denied += 1
            return None, "call cap", ""
        g.calls += 1
    return g, m.group(1), m.group(2)


# -- SigV4 (service "bedrock"; stdlib only - the builder lock has no botocore) --
def _h(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign(method: str, host: str, path: str, body: bytes, headers: dict, *, access_key: str,
         secret_key: str, session_token: str, region: str, service: str = "bedrock",
         now: Optional[_dt.datetime] = None) -> dict:
    """Return headers plus host, x-amz-date, x-amz-security-token, authorization.
    path is the already-encoded request path; non-S3 services sign each segment
    URI-encoded once more."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    out = {k.lower(): v for k, v in headers.items()}
    out.update({"host": host, "x-amz-date": amz_date})
    if session_token:
        out["x-amz-security-token"] = session_token
    names = sorted(out)
    canonical_headers = "".join(f"{k}:{' '.join(str(out[k]).strip().split())}\n" for k in names)
    signed = ";".join(names)
    canonical_uri = "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in path.split("/"))
    req = "\n".join([method, canonical_uri, "", canonical_headers, signed,
                     hashlib.sha256(body).hexdigest()])
    scope = f"{day}/{region}/{service}/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(req.encode()).hexdigest()])
    k = _h(_h(_h(_h(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    out["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={signed}, Signature={sig}")
    return out


def forward(g: Grant, model: str, op: str, body: bytes, in_headers: dict):
    """Signed call to bedrock-runtime. Returns (status, content_type, byte iterator)."""
    host = f"bedrock-runtime.{g.region}.amazonaws.com"
    path = f"/model/{urllib.parse.quote(model, safe='')}/{op}"
    hdrs = {k.lower(): v for k, v in in_headers.items() if k.lower() in _FWD_HEADERS}
    hdrs.setdefault("content-type", "application/json")
    signed = sign("POST", host, path, body, hdrs, access_key=g.access_key, secret_key=g.secret_key,
                  session_token=g.session_token, region=g.region)
    req = urllib.request.Request(f"https://{host}{path}", data=body, method="POST", headers=signed)
    try:
        resp = urllib.request.urlopen(req, timeout=900)  # noqa: S310 - fixed https host
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", "application/json"), iter([e.read()])
    return resp.status, resp.headers.get("content-type", "application/json"), _chunks(resp)


def _chunks(resp) -> Iterator[bytes]:
    try:
        while True:
            b = resp.read1(65536)
            if not b:
                break
            yield b
    finally:
        resp.close()


def session_env(gid: str, *, region: str, port: int) -> dict:
    """Env the CLI child gets for Bedrock - no credential in it."""
    return {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "ANTHROPIC_BEDROCK_BASE_URL": f"http://127.0.0.1:{port}/sa-bedrock/{gid}",
        "AWS_REGION": region,
    }


CALLER_ENV_DENY = re.compile(
    r"^(AWS_|ANTHROPIC_BEDROCK_BASE_URL$|CLAUDE_CODE_SKIP_BEDROCK_AUTH$|CLAUDE_CODE_USE_BEDROCK$"
    r"|ANTHROPIC_API_KEY$|ANTHROPIC_AUTH_TOKEN$)")


def caller_env(env) -> dict:
    """The agent's extra env for the CLI, minus anything credential/endpoint-shaped."""
    return {str(k): str(v) for k, v in (env or {}).items() if not CALLER_ENV_DENY.match(str(k))}
