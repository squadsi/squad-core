"""Fix-based billing — replace task counters with fix credits and fix_events table

Revision ID: 003
Revises: 002
Create Date: 2026-03-28
"""
from typing import Sequence, Union
from alembic import op

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""

    -- ── Migrate subscriptions to fix-based columns ───────────────────────
    -- Rename task columns → fix columns. Keep old columns as backup during
    -- transition; they will be dropped in a future migration.
    ALTER TABLE subscriptions
        ADD COLUMN IF NOT EXISTS fixes_included   INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS fixes_used       INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS overage_price_usd NUMERIC(8,2) NOT NULL DEFAULT 20.00,
        ADD COLUMN IF NOT EXISTS is_retainer      BOOLEAN NOT NULL DEFAULT FALSE;

    -- Back-fill from old task columns for existing rows
    UPDATE subscriptions SET
        fixes_included    = tasks_limit,
        fixes_used        = tasks_used,
        is_retainer       = (plan NOT IN ('free', 'pay_per_fix'));

    -- ── fix_events — one row per PR opened (the billable event) ──────────
    -- Only created when claude_runner.py returns a non-null pr_url.
    -- If the task ran but made no changes → no row here → no charge.
    CREATE TABLE IF NOT EXISTS fix_events (
        id                  SERIAL PRIMARY KEY,
        tenant_id           TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
        task_id             TEXT NOT NULL,
        project_id          TEXT,
        phone               TEXT,
        pr_url              TEXT NOT NULL,
        repo                TEXT,
        branch              TEXT,
        files_changed       INTEGER DEFAULT 0,
        tokens_input        INTEGER DEFAULT 0,
        tokens_output       INTEGER DEFAULT 0,
        -- Billing outcome
        charged_from        TEXT NOT NULL DEFAULT 'included',
                                -- 'included'   = deducted from retainer quota
                                -- 'overage'    = above quota, charged separately
                                -- 'pay_per_fix'= pay-per-fix plan, charged per event
                                -- 'enterprise' = unlimited, no charge
        overage_price_usd   NUMERIC(8,2),   -- actual price charged for overage/ppf
        stripe_payment_intent_id TEXT,       -- set when overage/ppf is charged
        created_at          TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE INDEX IF NOT EXISTS idx_fix_events_tenant ON fix_events(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_fix_events_tenant_period ON fix_events(tenant_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_fix_events_task ON fix_events(task_id);

    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE IF EXISTS fix_events;
        ALTER TABLE subscriptions
            DROP COLUMN IF EXISTS fixes_included,
            DROP COLUMN IF EXISTS fixes_used,
            DROP COLUMN IF EXISTS overage_price_usd,
            DROP COLUMN IF EXISTS is_retainer;
    """)
