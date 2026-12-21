"""Billing tables — subscriptions, task_runs, stripe_events

Revision ID: 002
Revises: 001
Create Date: 2026-03-28
"""
from typing import Sequence, Union
from alembic import op

revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""

    -- ── Subscriptions ────────────────────────────────────────────────────
    -- One row per tenant. Upserted on Stripe webhook events.
    CREATE TABLE IF NOT EXISTS subscriptions (
        id                     SERIAL PRIMARY KEY,
        tenant_id              TEXT NOT NULL UNIQUE REFERENCES tenants(id) ON DELETE CASCADE,
        plan                   TEXT NOT NULL DEFAULT 'free',
        tasks_limit            INTEGER NOT NULL DEFAULT 50,
        tasks_used             INTEGER NOT NULL DEFAULT 0,
        period_start           TIMESTAMPTZ,
        period_end             TIMESTAMPTZ,
        stripe_customer_id     TEXT,
        stripe_subscription_id TEXT,
        stripe_price_id        TEXT,
        status                 TEXT NOT NULL DEFAULT 'active',  -- active | past_due | canceled | trialing
        created_at             TIMESTAMPTZ DEFAULT NOW(),
        updated_at             TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE INDEX IF NOT EXISTS idx_subscriptions_tenant ON subscriptions(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_subscriptions_stripe_customer ON subscriptions(stripe_customer_id);
    CREATE INDEX IF NOT EXISTS idx_subscriptions_stripe_sub ON subscriptions(stripe_subscription_id);

    -- ── Task runs (metered usage log) ────────────────────────────────────
    -- One row per task executed. Source of truth for usage counting.
    CREATE TABLE IF NOT EXISTS task_runs (
        id               SERIAL PRIMARY KEY,
        tenant_id        TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
        task_id          TEXT NOT NULL,
        project_id       TEXT,
        phone            TEXT,
        tokens_input     INTEGER DEFAULT 0,
        tokens_output    INTEGER DEFAULT 0,
        cost_usd         NUMERIC(10, 6) DEFAULT 0,
        duration_seconds INTEGER DEFAULT 0,
        status           TEXT DEFAULT 'completed',  -- completed | failed
        created_at       TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE INDEX IF NOT EXISTS idx_task_runs_tenant ON task_runs(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_task_runs_tenant_period
        ON task_runs(tenant_id, created_at);

    -- ── Stripe events log ────────────────────────────────────────────────
    -- Idempotency log — prevents double-processing the same webhook event.
    CREATE TABLE IF NOT EXISTS stripe_events (
        stripe_event_id TEXT PRIMARY KEY,
        event_type      TEXT NOT NULL,
        tenant_id       TEXT,
        processed_at    TIMESTAMPTZ DEFAULT NOW(),
        payload         JSONB
    );

    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE IF EXISTS stripe_events;
        DROP TABLE IF EXISTS task_runs;
        DROP TABLE IF EXISTS subscriptions;
    """)
