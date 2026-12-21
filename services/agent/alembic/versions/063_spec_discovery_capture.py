"""063_spec_discovery_capture — persist discovery inventory on specs (A+ P0)

Adds a nullable `discovery` JSONB column to `specs`. Discovery's
`component_inventory` (and affected_project_ids) is today read only from
the live v2_session and expires with the session — so for any terminal
spec the discovery context is gone, which blocks the offline eval gym
(P6, replay real specs) and forensic quality analysis.

This migration is ADDITIVE + NULLABLE → existing rows are untouched and
the column defaults to NULL, so it is safe to apply on the live DB with
zero downtime and zero risk to current behavior. The spec-gen write path
populates it going forward (see persist_spec_bundle / spec_orchestrator).

Revision ID: 063
Revises: 062
"""
from alembic import op

revision = "063"
down_revision = "062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS discovery JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS discovery")
