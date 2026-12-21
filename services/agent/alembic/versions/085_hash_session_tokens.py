"""085_hash_session_tokens — store login-session tokens as sha256 hashes (W1)

Audit S2: `sessions.token` held the RAW cookie value, so anyone able to read
the table (`SELECT token FROM sessions` via the DB console, a backup, a log)
could replay it and take over any account, incl. super-admins.

From now on the DB holds only `token_hash = sha256(raw_token)` (lowercase
hex); api/auth.py hashes the incoming cookie before every lookup / delete.
The single source of truth for the hash + this DDL is
security/session_tokens.py (db.init_schema runs the same statements at boot).

Existing rows: hashed IN PLACE with Postgres-core `sha256()` (PG >= 11, no
pgcrypto needed) and the raw value nulled, so live users are NOT logged out.
Idempotent: only rows with a non-NULL raw `token` are touched and the UPDATE
nulls it, so re-running never double-hashes.

The legacy `token` column stays (nullable, always NULL) so a code rollback
degrades to "re-login" instead of a crash; drop it in a later migration.

Downgrade: a hash cannot be reversed to a cookie value, so downgrade deletes
every session (everyone re-logs in) and drops the hash column/index.

Revision ID: 085
Revises: 084
"""
from alembic import op

revision = "085"
down_revision = "084"
branch_labels = None
depends_on = None

# Inlined (not imported from security.session_tokens) so this migration stays
# frozen even if the app module changes later. Must equal
# security.session_tokens.SESSION_TOKEN_HASH_DDL — a unit test pins that.
_UPGRADE = (
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS token_hash TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_token_hash "
    "ON sessions(token_hash)",
    "UPDATE sessions SET token_hash = encode(sha256(convert_to(token, 'UTF8')), 'hex'), "
    "token = NULL WHERE token IS NOT NULL",
)


def upgrade() -> None:
    for stmt in _UPGRADE:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DELETE FROM sessions")
    op.execute("DROP INDEX IF EXISTS idx_sessions_token_hash")
    op.execute("ALTER TABLE sessions DROP COLUMN IF EXISTS token_hash")
