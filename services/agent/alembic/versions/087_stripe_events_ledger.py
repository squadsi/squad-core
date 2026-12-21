"""087_stripe_events_ledger — durable, retryable Stripe webhook event ledger (W1)

Audit B2: the Stripe webhook acked every processing error with HTTP 200 (so
Stripe never retried and the event was lost), and the stripe_events row was
written only AFTER a successful handler (so a failed event left no trace).

billing/stripe_client.handle_webhook now CLAIMS the event id in stripe_events
before any side effect (status=processing), marks it processed on success or
failed (+ error) on an exception and returns 500 so Stripe retries; duplicates
of a processed event are a 200 no-op.

The table already exists (alembic 002). Columns are only ADDED — nothing is
renamed or dropped: received_at, status (default 'processed', which is right for
every pre-existing row: rows were only ever written after success), error,
attempts, plus a partial index over unsettled rows for ops/reconcile.
The single source of truth for this DDL is billing/stripe_events.py
(db.init_schema runs the same statements at boot).

Revision ID: 087
Revises: 086
"""
from alembic import op

revision = "087"
down_revision = "086"
branch_labels = None
depends_on = None

# Inlined (not imported from billing.stripe_events) so this migration stays
# frozen even if the app module changes later. Must equal
# billing.stripe_events.STRIPE_EVENTS_DDL — a unit test pins that.
_UPGRADE = (
    "CREATE TABLE IF NOT EXISTS stripe_events ("
    "stripe_event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, tenant_id TEXT, "
    "processed_at TIMESTAMPTZ DEFAULT NOW(), payload JSONB)",
    "ALTER TABLE stripe_events ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ DEFAULT NOW()",
    "ALTER TABLE stripe_events ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'processed'",
    "ALTER TABLE stripe_events ADD COLUMN IF NOT EXISTS error TEXT",
    "ALTER TABLE stripe_events ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1",
    "CREATE INDEX IF NOT EXISTS idx_stripe_events_unsettled "
    "ON stripe_events(status, received_at) WHERE status <> 'processed'",
)


def upgrade() -> None:
    for stmt in _UPGRADE:
        op.execute(stmt)


def downgrade() -> None:
    # Unsettled rows would read as "processed" to the pre-087 code (it only
    # checks existence) — delete them so Stripe's retries get re-processed.
    op.execute("DELETE FROM stripe_events WHERE status <> 'processed'")
    op.execute("DROP INDEX IF EXISTS idx_stripe_events_unsettled")
    for col in ("attempts", "error", "status", "received_at"):
        op.execute(f"ALTER TABLE stripe_events DROP COLUMN IF EXISTS {col}")
