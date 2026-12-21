"""spec reopen-reason — capture WHY a spec was revised (QUALITY_PLAN P0.1)

Additive only. When a shipped/approved spec is revised, record a coarse
`reopen_reason` + the customer's raw `reopen_feedback` so the quality substrate
(the gold set + FP measurement for the spec-vs-request judge, A1) has
ground-truth material: was the spec reopened because it misread intent, the
customer changed scope, or an execution bug forced a redo? `reopened_at` (on
milestones) already told us THAT a thing was reopened; the REASON did not exist.

Revision ID: 069
Revises: 068
"""
from alembic import op

revision = "069"
down_revision = "068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS reopen_reason TEXT")
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS reopen_feedback TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS reopen_feedback")
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS reopen_reason")
