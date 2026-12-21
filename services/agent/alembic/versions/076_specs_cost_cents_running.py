"""076_specs_cost_cents_running — add the missing per-spec running-cost column

R5 (2026-07-16 incident). `cost/meter.py` back-fills per-spec spend with
`UPDATE specs SET cost_cents_running = COALESCE(cost_cents_running, 0) + %s`
(meter.py:~621, attribute_session_costs_to_spec), but NO migration ever added
`cost_cents_running` to the `specs` table — migration 031 added it only to
`v2_sessions`. So that UPDATE raised `column "cost_cents_running" does not
exist`, was swallowed by the meter's best-effort try/except, and per-spec cost
back-fill silently did nothing (found live in CloudWatch during the incident).

Adds the column with the SAME type as the v2_sessions one (031:
`INTEGER NOT NULL DEFAULT 0`). Additive, metadata-only, idempotent — existing
rows default to 0 and the meter starts accumulating correctly.

Revision ID: 076
Revises: 075
"""
from alembic import op

revision = "076"
down_revision = "075"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE specs ADD COLUMN IF NOT EXISTS "
        "cost_cents_running INTEGER NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS cost_cents_running")
