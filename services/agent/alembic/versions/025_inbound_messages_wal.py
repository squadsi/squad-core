"""025_inbound_messages_wal — write-ahead log for /message ingress

Closes the ingress black hole (gap #3 from 2026-04-18 audit): if the
agent container dies after Slack/WhatsApp POSTs to /message but before
any session/bug/milestone is committed, the message is gone. The user
sees "Received — processing..." and then silence.

Every message that passes basic validation is persisted here BEFORE
any downstream processing. The row stays with processed_at=NULL
until the handler completes, so a recovery sweep on startup can
replay anything left unprocessed.

Idempotency: replay routes through the same handler. Since
get_active_v2_session finds any session that was already created by
the crashed first attempt, and session creation is atomic per-phone,
replay converges on the existing session rather than duplicating it.

Revision ID: 025
Revises: 024
"""
from alembic import op

revision = "025"
down_revision = "024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS inbound_messages (
            id            BIGSERIAL PRIMARY KEY,
            phone         TEXT NOT NULL,
            text          TEXT NOT NULL,
            channel       TEXT NOT NULL DEFAULT 'whatsapp',
            chat_id       TEXT,
            received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            processed_at  TIMESTAMPTZ,
            attempts      INTEGER NOT NULL DEFAULT 0,
            last_error    TEXT
        )
    """)
    # Partial index for the recovery query — most rows are processed,
    # only the tail of unprocessed matters.
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_inbound_unprocessed
        ON inbound_messages(received_at)
        WHERE processed_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_inbound_unprocessed")
    op.execute("DROP TABLE IF EXISTS inbound_messages")
