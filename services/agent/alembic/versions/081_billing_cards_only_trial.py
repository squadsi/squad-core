"""081_billing_cards_only_trial — arm billing: card-on-file + free-build trial

Billing was wired but never ARMED: every tenant defaults to pay_per_fix with no
card, nothing requires a card, and the post-PR charge_fix() failure was swallowed
(claude_runner `# non-fatal`) → all usage ran free (founder review 2026-08-23).

This adds the two columns the cards-only gate needs on `subscriptions`:
  * card_on_file            — set True by the Stripe setup/checkout webhook once a
                              payment method is saved; the enforcement gate blocks a
                              card-requiring plan that has no card AND no trial left.
  * trial_builds_remaining  — free builds a tenant may ship before a card is
                              mandatory (default 3, the A3-memo trial). Decremented
                              per shipped PR while no card is on file.

Additive, idempotent, metadata-only. Existing rows: card_on_file=false,
trial_builds_remaining=3 (they get the standard trial retroactively — safe, since
the gate only blocks AFTER the trial is spent). Internal/enterprise plans are
exempt from the gate in code (billing.plans.requires_card).

Revision ID: 081
Revises: 080
"""
from alembic import op

revision = "081"
down_revision = "080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS "
        "card_on_file BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute(
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS "
        "trial_builds_remaining INTEGER NOT NULL DEFAULT 3"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS trial_builds_remaining")
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS card_on_file")
