"""050_milestones_pending_status — add 'pending' to milestones_status_valid

`/retry` (commands/bootstrap.py:254) writes `status='pending'` on a
milestone to flag it for the resumer cron (v2/orchestration/resumer.py
filters `WHERE m.status = 'pending'`). But migration 021's
`milestones_status_valid` CHECK constraint locks status to a 14-name
list that does NOT include 'pending'. Result: every `/retry` raises
IntegrityError, and the resumer's filter matches zero rows so retries
silently never fire.

Fix: drop the existing CHECK constraint and recreate it with 'pending'
added. Same pattern as migration 048 used for the stage_model_config
enum.

Pure schema change — no data backfill needed because the constraint
was rejecting writes, so no 'pending' rows exist to validate.

Revision ID: 050
Revises: 049
"""
from alembic import op

revision = "050"
down_revision = "049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE milestones "
        "DROP CONSTRAINT IF EXISTS milestones_status_valid"
    )
    op.execute("""
        ALTER TABLE milestones
        ADD CONSTRAINT milestones_status_valid CHECK (status IN (
            'intake', 'analyzing', 'analysis_ready', 'analysis_approved',
            'analysis_revised', 'planning', 'plan_ready', 'plan_approved',
            'plan_revised', 'executing',
            'pending',
            'complete', 'cancelled', 'skipped', 'failed'
        ))
    """)


def downgrade() -> None:
    # Clear any 'pending' rows first so the narrower constraint succeeds.
    op.execute("UPDATE milestones SET status = 'failed' WHERE status = 'pending'")
    op.execute(
        "ALTER TABLE milestones "
        "DROP CONSTRAINT IF EXISTS milestones_status_valid"
    )
    op.execute("""
        ALTER TABLE milestones
        ADD CONSTRAINT milestones_status_valid CHECK (status IN (
            'intake', 'analyzing', 'analysis_ready', 'analysis_approved',
            'analysis_revised', 'planning', 'plan_ready', 'plan_approved',
            'plan_revised', 'executing',
            'complete', 'cancelled', 'skipped', 'failed'
        ))
    """)
