"""spec lifecycle honesty — 'completed_unverified' terminal state

2026-08-11 (line audit): the REPRODUCE+VERIFY gate (reproduce-verify apply)
downgrades a bug fix it applied but could NOT prove resolves the diagnosed
failure to an honest terminal state `completed_unverified` (see
spec_pipeline_v2._finalize + v2/reproduce_verify.py). That state was never
added to the specs_state_valid CHECK, so the DAY the flag is flipped to
`apply`, every gated-unverified spec's terminal write would be rejected by the
constraint and the spec would strand non-terminal (a 24h zombie). Add it BEFORE
the flip. Additive only — mirrors 067's no_changes_needed relax; the prod path
applies the same relax idempotently in db.py::_run_init_schema_locked.

Revision ID: 079
Revises: 078
"""
from alembic import op

revision = "079"
down_revision = "078"
branch_labels = None
depends_on = None

_STATES = (
    "'generating', 'generation_failed', "
    "'pending_approval', 'approved', 'revising', "
    "'rejected', 'executing', "
    "'completed', 'partial_success', 'failed', "
    "'cancelled', 'expired', 'no_changes_needed', "
    "'completed_unverified'"
)


def upgrade() -> None:
    op.execute("ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_state_valid")
    op.execute(
        f"ALTER TABLE specs ADD CONSTRAINT specs_state_valid "
        f"CHECK (state IN ({_STATES}))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_state_valid")
