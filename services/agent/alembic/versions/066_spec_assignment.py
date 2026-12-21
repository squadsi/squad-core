"""human-supervision routing — spec assignee (P1, additive only)

`assignee_user_id` records the human technician a spec is routed to for plan
approval + PR review (HUMAN_SUPERVISION_PLAN.md). Nullable — specs from
technical openers keep the current flow and never set it. The partial index
backs the availability rule ("no active assigned task"): counting a user's
non-terminal assigned specs must not scan terminal history.

Revision ID: 066
Revises: 065
"""
from alembic import op

revision = "066"
down_revision = "065"
branch_labels = None
depends_on = None

_TERMINAL = ("('completed','partial_success','failed','cancelled','expired',"
             "'generation_failed','rejected')")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE specs ADD COLUMN IF NOT EXISTS assignee_user_id TEXT"
    )
    op.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_specs_assignee_active
        ON specs (assignee_user_id)
        WHERE assignee_user_id IS NOT NULL
          AND state NOT IN {_TERMINAL}
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_specs_assignee_active")
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS assignee_user_id")
