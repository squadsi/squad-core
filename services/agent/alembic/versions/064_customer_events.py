"""customer streaming — durable curated-event log + per-spec seq state

Additive only. `customer_events` is the durable, replayable log of
customer-safe CustomerEvents (powers chat catch-up after a deploy + the
future web SSE + zombie visibility). `spec_stream_state` holds the reducer
state and the per-spec monotonic `seq`, allocated ATOMICALLY (an in-memory
counter races under parallel todos + multi-worker).

Revision ID: 064
Revises: 063
"""
from alembic import op

revision = "064"
down_revision = "063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS spec_stream_state (
            spec_ref    TEXT PRIMARY KEY,
            tenant_id   TEXT NOT NULL,
            next_seq    BIGINT NOT NULL DEFAULT 0,
            last_phase  TEXT NOT NULL DEFAULT '',
            last_step_i INT,
            last_step_n INT,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_events (
            id         BIGSERIAL PRIMARY KEY,
            tenant_id  TEXT NOT NULL,
            spec_ref   TEXT NOT NULL,
            seq        BIGINT NOT NULL,
            phase      TEXT NOT NULL,
            label      TEXT NOT NULL,
            level      TEXT NOT NULL DEFAULT 'info',
            pct        INT,
            step_i     INT,
            step_n     INT,
            at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (spec_ref, seq)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_customer_events_ref_seq "
        "ON customer_events (tenant_id, spec_ref, seq)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS customer_events")
    op.execute("DROP TABLE IF EXISTS spec_stream_state")
