"""082_coupons — coupons + discounts (percent / fixed / free-builds / free-month)

Billing Phase 2 (2026-08-23). Comprehensive coupon model:
  * `coupons` — one row per code. kind ∈ {percent, fixed, free_builds, free_month}.
    value = percent (0–100) | fixed USD off | N free builds | N free months.
    Guarded by expires_at, max_redemptions (global), per_tenant_limit, active.
    stripe_coupon_id / stripe_promotion_code_id mirror to Stripe so a RETAINER
    subscription applies the discount natively at checkout; `free_builds` are
    granted in-app (added to trial). (A pay-per-build per-charge discount is a
    planned follow-up — not wired into the charge path yet.)
  * `coupon_redemptions` — audit + per-tenant-limit enforcement. One row per use.

Additive, idempotent. No existing behavior changes until a coupon is created + used.

Revision ID: 082
Revises: 081
"""
from alembic import op

revision = "082"
down_revision = "081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons (
            id                        SERIAL PRIMARY KEY,
            code                      TEXT NOT NULL UNIQUE,   -- stored UPPER-cased
            kind                      TEXT NOT NULL,          -- percent|fixed|free_builds|free_month
            value                     NUMERIC(10,2) NOT NULL, -- pct 0-100 | USD | N builds | N months
            currency                  TEXT NOT NULL DEFAULT 'usd',
            description               TEXT,
            expires_at                TIMESTAMPTZ,
            max_redemptions           INTEGER,                -- NULL = unlimited (global)
            redeemed_count            INTEGER NOT NULL DEFAULT 0,
            per_tenant_limit          INTEGER NOT NULL DEFAULT 1,
            applies_to_plans          TEXT,                   -- CSV of plan keys, NULL = any
            active                    BOOLEAN NOT NULL DEFAULT TRUE,
            stripe_coupon_id          TEXT,
            stripe_promotion_code_id  TEXT,
            created_at                TIMESTAMPTZ DEFAULT NOW(),
            updated_at                TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_coupons_code ON coupons(UPPER(code));

        CREATE TABLE IF NOT EXISTS coupon_redemptions (
            id                  SERIAL PRIMARY KEY,
            coupon_id           INTEGER NOT NULL REFERENCES coupons(id) ON DELETE CASCADE,
            tenant_id           TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            context             TEXT NOT NULL DEFAULT 'checkout', -- checkout|pay_per_build|trial
            amount_applied_usd  NUMERIC(10,2) NOT NULL DEFAULT 0,
            redeemed_at         TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_coupon_redemptions_coupon
            ON coupon_redemptions(coupon_id);
        CREATE INDEX IF NOT EXISTS idx_coupon_redemptions_tenant
            ON coupon_redemptions(tenant_id, coupon_id);
        """
    )
    # A redeemed percent/fixed/free_month coupon is parked here and applied
    # (Stripe-native) at the tenant's NEXT checkout — so the checkout call site in
    # the frozen api/admin.py doesn't have to change; create_checkout_session reads
    # it by tenant_id and clears it on checkout.session.completed.
    op.execute(
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS "
        "pending_coupon_code TEXT"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS pending_coupon_code")
    op.execute("DROP TABLE IF EXISTS coupon_redemptions")
    op.execute("DROP TABLE IF EXISTS coupons")
