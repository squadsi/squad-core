"""044_milestone_claim — container fingerprint + heartbeat for milestones

Founder rule 2026-05-15 (eliminate Stuck #1 & #5): when a container
dies mid-execute, milestones.status='executing' survives but the
executor is gone. Recovery today sees the row, prints "auto-kill
disabled — user must cancel manually", and the customer's task sits
forever.

This migration adds two columns + an index so recovery can identify
"stranded" milestones cleanly:

  claim_fingerprint TEXT
      The container UUID that wrote `status='executing'` (or
      `status='planning'`). Set when the milestone is claimed, never
      cleared by the same container — only overwritten if reset to
      'planning' by recovery.

  claimed_at TIMESTAMPTZ
      When the claim was made. Useful for "this is a fresh claim,
      don't recover yet" decisions.

  heartbeat_at TIMESTAMPTZ
      Updated every 30s by a background task on the owning container.
      Recovery considers a claim STRANDED when:
          claim_fingerprint != current_container_uuid
          AND heartbeat_at < NOW() - 2 minutes
      Both conditions = previous container is unambiguously gone.

Partial index keeps the recovery-scan tiny — only `planning` and
`executing` rows (~tens at any moment) are scanned.

Idempotent: ADD COLUMN IF NOT EXISTS on all three columns; CREATE
INDEX IF NOT EXISTS on the partial index. Safe to run against a
freshly-bootstrapped or existing DB.
"""
from alembic import op


revision = "044"
down_revision = "043"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE milestones
            ADD COLUMN IF NOT EXISTS claim_fingerprint TEXT,
            ADD COLUMN IF NOT EXISTS claimed_at        TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS heartbeat_at      TIMESTAMPTZ
    """)
    # Partial index: only the rows recovery cares about. Keeps both the
    # index and the recovery scan O(active-claims) instead of
    # O(milestones-ever-existed).
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_milestones_active_claim
        ON milestones (claim_fingerprint, heartbeat_at)
        WHERE status IN ('planning', 'executing')
    """)


def downgrade():
    op.execute("DROP INDEX IF EXISTS idx_milestones_active_claim")
    op.execute("""
        ALTER TABLE milestones
            DROP COLUMN IF EXISTS heartbeat_at,
            DROP COLUMN IF EXISTS claimed_at,
            DROP COLUMN IF EXISTS claim_fingerprint
    """)
