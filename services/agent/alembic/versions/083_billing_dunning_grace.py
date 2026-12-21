"""083_billing_dunning_grace — a grace window on payment failure (Phase 4)

Before this, the enforcement gate blocked a tenant the instant Stripe marked their
subscription `past_due` — a single transient card decline locked them out for the
whole cycle (fable Phase-1 note: "no dunning/grace"). This adds `grace_until`: on
`invoice.payment_failed` we set it to NOW()+N days; the gate ALLOWS a past_due
tenant while NOW() < grace_until (Stripe keeps retrying the card in that window),
and only blocks once the grace expires. A successful payment / subscription sync
clears it.

Additive, idempotent, metadata-only.

Revision ID: 083
Revises: 082
"""
from alembic import op

revision = "083"
down_revision = "082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS grace_until TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS grace_until")
