"""024_waitlist_funnel_columns — add company/team_size/use_case to waitlist

Problem: migration 017 was retroactively edited on 2026-04-09 (commit
949ec8e) to add company, team_size, and use_case columns to the waitlist
table. Environments that had already applied revision 017 before that
edit (e.g. prod, now at rev 023) never received those columns — alembic
tracks revision IDs, not content. The /api/waitlist endpoint then
crashes with UndefinedColumn on every submission because the INSERT
references columns that don't exist on older DBs.

Fix: additive migration that adds the three missing columns with
IF NOT EXISTS so it is a no-op on DBs that already have them (e.g. a
fresh DB created after the 017 edit landed).

Revision ID: 024
Revises: 023
"""
from alembic import op

revision = "024"
down_revision = "023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS company TEXT")
    op.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS team_size TEXT")
    op.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS use_case TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE waitlist DROP COLUMN IF EXISTS use_case")
    op.execute("ALTER TABLE waitlist DROP COLUMN IF EXISTS team_size")
    op.execute("ALTER TABLE waitlist DROP COLUMN IF EXISTS company")
