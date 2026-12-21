"""099_inbound_events — durable inbound inbox (no lost inbound messages).

Sabaa incident fix #2 (2026-10-26, PHASE2B-REPORT §7): every inbound chat
delivery (Slack events / actions / DM slash commands, WhatsApp via the
whatsapp service, plus the Telegram v2 inbox that already lives in
telegram_updates) is persisted with ONE INSERT before the provider is acked;
a background worker replays rows a restart interrupted.

  * inbound_events — one row per delivery, UNIQUE (provider, dedupe_key)
      provider   slack | whatsapp
      kind       event | action | command | message
      dedupe_key Slack event_id / trigger_id key, WhatsApp message id
      tenant_ref Slack team_id (never a user id)
      chat_key   sha256 prefix of the chat (per-chat ordering; no raw ids)
      status     received → processing → done | failed
      payload    Fernet ciphertext (security/secret_box, "sqenc:v1:");
                 NULL once done / failed (PII-minimal)

Lock safety: a NEW table + indexes on it only (no existing table is touched,
so no lock on any hot table); lock_timeout 3s + retries in an autocommit
block, IF NOT EXISTS everywhere (idempotent re-run).

Revision ID: 099
Revises: 098
"""
import time

from alembic import op

revision = "099"
down_revision = "098"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

DDL = (
    """
    CREATE TABLE IF NOT EXISTS inbound_events (
        id            BIGSERIAL PRIMARY KEY,
        provider      TEXT NOT NULL,
        kind          TEXT NOT NULL,
        dedupe_key    TEXT NOT NULL,
        tenant_ref    TEXT,
        chat_key      TEXT,
        status        TEXT NOT NULL DEFAULT 'received',
        payload       TEXT,
        attempts      INTEGER NOT NULL DEFAULT 0,
        last_error    TEXT,
        received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        claimed_at    TIMESTAMPTZ,
        processed_at  TIMESTAMPTZ,
        CONSTRAINT inbound_events_status_valid
            CHECK (status IN ('received', 'processing', 'done', 'failed'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_inbound_events_dedupe "
    "ON inbound_events (provider, dedupe_key)",
    "CREATE INDEX IF NOT EXISTS ix_inbound_events_pending ON inbound_events (received_at) "
    "WHERE status IN ('received', 'processing')",
    "CREATE INDEX IF NOT EXISTS ix_inbound_events_chat_pending ON inbound_events (chat_key, id) "
    "WHERE status IN ('received', 'processing')",
    "CREATE INDEX IF NOT EXISTS ix_inbound_events_received_at ON inbound_events (received_at)",
)


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout -> back off and retry
            last = e
            print(f"[099] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for ddl in DDL:
            _retry(ddl)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DROP TABLE IF EXISTS inbound_events")
        _exec("RESET lock_timeout")
