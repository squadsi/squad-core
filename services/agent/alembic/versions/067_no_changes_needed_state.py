"""spec lifecycle honesty — 'no_changes_needed' terminal state

2026-07-02 (spec_447d1987): a spec whose only todo completed WITHOUT
touching any file was stamped 'failed' by the 0-PRs honest-end-state rule
(2026-05-16). That rule stops "completed with nothing shipped" lies, but
it lies in the OTHER direction when the request was already satisfied —
the customer asked to enable Apple/Google Pay, it was already enabled,
and Squad reported failure. New terminal state: no_changes_needed.

Relaxes the specs_state_valid CHECK to include it. Additive only.

Revision ID: 067
Revises: 066
"""
from alembic import op

revision = "067"
down_revision = "066"
branch_labels = None
depends_on = None

_STATES = (
    "'generating', 'generation_failed', "
    "'pending_approval', 'approved', 'revising', "
    "'rejected', 'executing', "
    "'completed', 'partial_success', 'failed', "
    "'cancelled', 'expired', 'no_changes_needed'"
)


def upgrade() -> None:
    op.execute("ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_state_valid")
    op.execute(
        f"ALTER TABLE specs ADD CONSTRAINT specs_state_valid "
        f"CHECK (state IN ({_STATES}))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_state_valid")
