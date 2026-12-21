"""
identity/github_app_key.py — resolve the GitHub App private key from either
AWS Secrets Manager or a legacy env var.

Context: `GITHUB_APP_PRIVATE_KEY` is a ~1.7 KB PEM. Storing it as an EB env
var eats ~42% of CloudFormation's 4096-char template-parameter budget, which
was blocking deploys once other env vars accumulated. The proper home is
AWS Secrets Manager (same account as Squad — simple, IAM-scoped).

Resolution order (first non-empty wins, then cached for process lifetime):
  0. `GITHUB_APP_PRIVATE_KEY_FILE` → a PEM file on a read-only mount. In prod
     the EB platform hook (.platform/hooks/prebuild/00-sq-host-guard.sh)
     fetches the secret ON THE HOST with the instance role and writes it to
     /var/app/secrets/agent/github_app_key.pem (root:999 0440), mounted at
     /run/sq-secrets. This is what lets the containers run with IMDS blocked.
  1. `GITHUB_APP_PRIVATE_KEY` env var (backwards-compat during migration)
  2. `GITHUB_APP_PRIVATE_KEY_SECRET_ARN` env var → fetch secret from Secrets Manager
  3. SecretId `squadcode/github-app/private-key` (convention; same AWS account)
     — steps 2/3 need the EC2 instance role via IMDS, which is BLOCKED for
     containers once the host guard is active; they remain for dev/laptops
     and as a fallback when the key file is missing.

The value is escaped with literal "\\n" in some deploy paths; we normalise
that to real newlines before returning so callers get a PEM that jwt.encode
will actually accept.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Optional

_log = logging.getLogger(__name__)

_cached_pem: Optional[str] = None
_cache_lock = threading.Lock()

DEFAULT_SECRET_ID = "squadcode/github-app/private-key"


def get_github_app_private_key() -> str:
    """Return the PEM, fetching from Secrets Manager on first call. Returns
    empty string if the key is not configured anywhere — callers already
    handle that case with a 503 / "App not configured" branch.

    Thread-safe. The PEM is cached for the lifetime of the process; if you
    rotate the key you must restart the container (same semantics as the
    old env-var approach)."""
    global _cached_pem
    if _cached_pem is not None:
        return _cached_pem

    with _cache_lock:
        if _cached_pem is not None:
            return _cached_pem
        pem = _resolve()
        _cached_pem = pem
        return pem


_PEM_MARKER = "-----BEGIN"


def _read_key_file() -> str:
    """Return the PEM from GITHUB_APP_PRIVATE_KEY_FILE, or "" when unset,
    missing, unreadable or not PEM-shaped (the chain then continues)."""
    path = os.getenv("GITHUB_APP_PRIVATE_KEY_FILE", "").strip()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read(64 * 1024)
    except FileNotFoundError:
        _log.warning("GITHUB_APP_PRIVATE_KEY_FILE=%s does not exist; trying other sources", path)
        return ""
    except OSError as e:
        _log.warning("GITHUB_APP_PRIVATE_KEY_FILE=%s unreadable (%s); trying other sources",
                     path, type(e).__name__)
        return ""
    pem = raw.replace("\\n", "\n")
    if _PEM_MARKER not in pem:
        _log.warning("GITHUB_APP_PRIVATE_KEY_FILE=%s is not a PEM (len=%d); trying other sources",
                     path, len(pem))
        return ""
    _log.info("GitHub App private key loaded from file %s", path)
    # Byte-faithful (no strip/append): the host hook writes the exact secret
    # value, so the key — and anything HMAC'd with it — matches what Secrets
    # Manager returns.
    return pem


def _resolve() -> str:
    # 0) Host-provisioned key file (prod) — no AWS / IMDS call at all.
    pem = _read_key_file()
    if pem:
        return pem

    # 1) Legacy env var — keep working during the migration window.
    raw = os.getenv("GITHUB_APP_PRIVATE_KEY", "")
    if raw:
        return raw.replace("\\n", "\n")

    # 2) Explicit Secrets Manager ARN (preferred for multi-env setups).
    arn = os.getenv("GITHUB_APP_PRIVATE_KEY_SECRET_ARN", "").strip()
    if arn:
        pem = _fetch_from_secrets_manager(arn)
        if pem:
            return pem
        _log.warning("GITHUB_APP_PRIVATE_KEY_SECRET_ARN set but fetch failed")

    # squad-core: no implicit cloud secret-store lookup. AWS Secrets Manager is
    # used only when GITHUB_APP_PRIVATE_KEY_SECRET_ARN is set explicitly (above).
    _log.warning(
        "GitHub App private key is not configured — set GITHUB_APP_PRIVATE_KEY_FILE "
        "(recommended) or GITHUB_APP_PRIVATE_KEY"
    )
    return ""


def _fetch_from_secrets_manager(secret_id: str) -> str:
    """Fetch + normalise a PEM from AWS Secrets Manager. Returns empty string
    on any failure (missing permissions, secret doesn't exist, etc.) so the
    fallback chain can continue.

    On EB the agent container has `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY`
    env vars pointing at a user in a DIFFERENT account (used for Bedrock).
    Those env-var creds do not have permission to read this secret, which
    lives in the account the EC2 instance itself runs in. We try two sessions
    in order:
      1. Instance metadata (the EB EC2 role — which IS granted access)
      2. Default chain (env vars / shared config) — for laptop/dev
    Whichever loads real credentials first wins.
    """
    try:
        import boto3
        from botocore.credentials import (
            InstanceMetadataFetcher,
            InstanceMetadataProvider,
        )
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        _log.warning("boto3 not installed — cannot fetch %s from Secrets Manager", secret_id)
        return ""

    region = os.getenv("AWS_REGION", "us-east-1")
    sessions_to_try = []

    # 1) Instance metadata provider — reads from IMDS on EC2. On EB the
    # instance has the `aws-elasticbeanstalk-ec2-role` role which owns
    # permission to read this secret.
    try:
        provider = InstanceMetadataProvider(
            iam_role_fetcher=InstanceMetadataFetcher(timeout=3, num_attempts=2)
        )
        creds = provider.load()
        if creds:
            frozen = creds.get_frozen_credentials()
            sessions_to_try.append(
                boto3.Session(
                    aws_access_key_id=frozen.access_key,
                    aws_secret_access_key=frozen.secret_key,
                    aws_session_token=frozen.token,
                    region_name=region,
                )
            )
    except Exception as e:
        _log.debug("IMDS credential load skipped: %s", e)

    # 2) Default chain — env vars, shared config, etc. Dev laptops.
    sessions_to_try.append(boto3.Session(region_name=region))

    resp = None
    last_err: Exception | None = None
    for session in sessions_to_try:
        try:
            client = session.client("secretsmanager")
            resp = client.get_secret_value(SecretId=secret_id)
            last_err = None
            break
        except ClientError as e:
            last_err = e
            code = e.response.get("Error", {}).get("Code", "")
            _log.debug("Secrets Manager %s via this session failed: %s (%s)", secret_id, code, e)
            continue
        except BotoCoreError as e:
            last_err = e
            _log.debug("Secrets Manager %s network error on this session: %s", secret_id, e)
            continue

    if resp is None:
        if isinstance(last_err, ClientError):
            code = last_err.response.get("Error", {}).get("Code", "")
            if code in ("ResourceNotFoundException", "AccessDeniedException"):
                _log.info("Secrets Manager %s not available on any session: %s", secret_id, code)
                return ""
            _log.error("Secrets Manager %s fetch error on all sessions: %s", secret_id, last_err)
        elif isinstance(last_err, BotoCoreError):
            _log.error("Secrets Manager %s network error on all sessions: %s", secret_id, last_err)
        else:
            _log.error("Secrets Manager %s: no credential provider succeeded", secret_id)
        return ""

    # Secrets can be stored as either a plain string or a JSON dict. Try both.
    raw = resp.get("SecretString", "")
    if not raw:
        return ""
    raw = raw.strip()
    pem = raw
    if raw.startswith("{"):
        try:
            import json
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                # Conventions we accept: {"private_key": "..."}, {"pem": "..."},
                # {"GITHUB_APP_PRIVATE_KEY": "..."}, or the single value.
                pem = (
                    parsed.get("private_key")
                    or parsed.get("pem")
                    or parsed.get("GITHUB_APP_PRIVATE_KEY")
                    or next(iter(parsed.values()), "")
                )
        except (ValueError, TypeError) as e:
            _log.warning("Secrets Manager %s JSON parse failed, using raw: %s", secret_id, e)
            pem = raw

    if not isinstance(pem, str) or not pem.strip():
        return ""
    return pem.replace("\\n", "\n")


def clear_cache() -> None:
    """Clear the in-memory PEM cache. Call this if you rotate the key +
    want to pick up the new value without restarting the process."""
    global _cached_pem
    with _cache_lock:
        _cached_pem = None
