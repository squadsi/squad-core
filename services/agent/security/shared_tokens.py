"""security/shared_tokens.py - constant-time checks for shared-secret callers
(monitoring webhooks, scrapers) that cannot hold a session or HMAC-sign.

Every check FAILS CLOSED: an unset env var means nobody is accepted.
"""
from __future__ import annotations

import hmac
import os

from fastapi import HTTPException
from starlette.requests import HTTPConnection


def presented_token(conn: HTTPConnection, header: str = "") -> str:
    """`Authorization: Bearer <t>`, else the optional custom header."""
    auth = conn.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not token and header:
        token = conn.headers.get(header, "").strip()
    return token


def token_matches(presented: str, env_name: str) -> bool:
    """True only when env_name is set and equals presented (compare_digest)."""
    expected = os.getenv(env_name, "").strip()
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def verify_metrics_token(conn: HTTPConnection) -> None:
    """Gate for GET /metrics: `Authorization: Bearer <SQ_METRICS_TOKEN>`.
    401 when the env var is unset or the token is missing/wrong."""
    if not token_matches(presented_token(conn), "SQ_METRICS_TOKEN"):
        raise HTTPException(status_code=401, detail="Unauthorized")


def verify_grafana_token(conn: HTTPConnection) -> None:
    """Gate for POST /webhook/grafana/{project_id}.

    The Grafana contact point sends `Authorization: Bearer <token>` (or
    `X-Grafana-Token`); it must equal SQ_GRAFANA_WEBHOOK_TOKEN. 401 when the
    env var is unset or the token is missing/wrong."""
    if not token_matches(presented_token(conn, "x-grafana-token"), "SQ_GRAFANA_WEBHOOK_TOKEN"):
        raise HTTPException(status_code=401, detail="Unauthorized")
