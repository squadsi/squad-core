"""111_admin_service_tokens — per-tool, scoped, revocable admin service tokens

Retiring the static ADMIN_WEB_TOKEN (owner-approved 2026-11-09): callers that
still need the HTTP admin API get a per-tool token instead
(security/admin_credentials.py). Only the SHA-256 of a token is stored; the
plaintext lives in the caller's secret store (AWS Secrets Manager).
Revocation = revoked_at set. New table, no tenant data, no locks on existing
tables.

Revision ID: 111
Revises: 110
"""
from alembic import op

revision = "111"
down_revision = "110"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_service_tokens (
            id            BIGSERIAL PRIMARY KEY,
            name          TEXT NOT NULL UNIQUE,
            scope         TEXT NOT NULL CHECK (scope IN ('read', 'super_admin', 'webhook')),
            token_sha256  CHAR(64) NOT NULL UNIQUE,
            created_by    TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at    TIMESTAMPTZ,
            revoked_at    TIMESTAMPTZ,
            last_used_at  TIMESTAMPTZ
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS admin_service_tokens")
