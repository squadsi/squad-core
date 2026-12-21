"""
security/session_tokens.py — hash login-session tokens at rest (W1).

The `session` cookie (and the `X-Session-Token` header / the portal's
`?session=` hand-off) carries a RAW random token. The `sessions` table must
never hold that raw value: anyone who can read the table (DB console, a
backup, a log of a `SELECT *`) could otherwise replay it as a cookie and take
over the account — audit finding S2 (`SELECT token FROM sessions`).

So the DB stores only `sha256(raw_token)` as lowercase hex in
`sessions.token_hash`; every lookup / delete hashes the incoming raw token
first. A random 256-bit token needs no salt or slow KDF: it has full entropy,
so sha256 is not brute-forceable, and an indexed equality lookup on the hash
is fine (no constant-time compare needed — an attacker never sees the hash
of a guess).

The legacy `sessions.token` column is kept (nullable, always NULL for new
rows) only so a rollback to pre-W1 code degrades to "everyone re-logs in"
instead of crashing; it can be dropped in a later migration.

Migration of existing rows is IN PLACE (users stay logged in): the raw token
is hashed with Postgres-core `sha256()` (PG >= 11) and the raw value nulled.
`hash_session_token()` below MUST stay byte-identical to that SQL expression:
    encode(sha256(convert_to(token, 'UTF8')), 'hex')
The same statements run from Alembic 085 and from boot-time `db.init_schema`
(`ensure_session_token_schema`). They are idempotent: only rows that still
hold a raw `token` are touched, and that token is nulled in the same UPDATE,
so a second boot hashes nothing (never double-hashes).
"""
from __future__ import annotations

import hashlib
from typing import Optional

# Postgres expression that mirrors hash_session_token() — keep in sync.
SQL_HASH_EXPR = "encode(sha256(convert_to(token, 'UTF8')), 'hex')"

# Idempotent DDL/DML shared by Alembic 085 and db.init_schema's boot path.
SESSION_TOKEN_HASH_DDL: tuple[str, ...] = (
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS token_hash TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_token_hash "
    "ON sessions(token_hash)",
    # Hash any raw token still present (pre-W1 rows, or rows written by an
    # old instance during a rolling deploy) and wipe the raw value.
    f"UPDATE sessions SET token_hash = {SQL_HASH_EXPR}, token = NULL "
    "WHERE token IS NOT NULL",
)


def hash_session_token(token: Optional[str]) -> str:
    """Return the at-rest form of a raw session token: sha256 hex (64 chars).

    Raises ValueError on an empty token so a caller can never accidentally
    look up / store the hash of "" (which would be a shared, guessable key).
    """
    if not token:
        raise ValueError("empty session token")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_row_for_insert(data: dict) -> dict:
    """Copy of a `sessions` row dict with any raw `token` replaced by
    `token_hash` — the raw value never reaches the INSERT."""
    row = dict(data)
    raw = row.pop("token", None)
    if raw:
        row["token_hash"] = hash_session_token(raw)
    return row


def ensure_session_token_schema() -> None:
    """Boot-time mirror of Alembic 085 (called from db.init_schema under the
    schema advisory lock). Each statement runs in its own transaction so one
    failure can't poison the rest; failures are logged, never raised (boot
    must stay best-effort, like the rest of init_schema)."""
    import db
    from observability.logging import get_logger

    log = get_logger("security.session_tokens")
    for stmt in SESSION_TOKEN_HASH_DDL:
        try:
            with db.get_cursor() as cur:
                cur.execute(stmt)
        except Exception as e:  # noqa: BLE001 — logged, boot continues
            log.error("session token-hash boot DDL failed (%s): %s", stmt[:60], e)
