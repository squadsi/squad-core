"""116_session_cost_micros_running — precise running spend for the per-request cost cap

The cap (`tenants.cost_cap_cents_per_spec`, cost/meter.cap_status) read
`v2_sessions.cost_cents_running`, which adds every model call rounded to whole
cents. A cheap model (DeepSeek v4-flash: every call under half a cent) added 0
per call, so a 1-cent cap never fired (judges' page acceptance, 25 Dec 2026:
66 calls, 0 cents in the running total, 1.953 cents in the precise ledger).

Adds `v2_sessions.cost_micros_running` (micro-dollars, the unit of
`costs.amount_micros`). NULL = a row from before this migration: readers use
`cost_cents_running * 10000` for it, and the first charge seeds it from the
cents, so nothing already spent is forgotten. Additive, metadata-only,
idempotent; `cost_cents_running` keeps being written for older readers.

Revision ID: 116
Revises: 115
"""
from alembic import op

revision = "116"
down_revision = "115"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS cost_micros_running BIGINT")


def downgrade() -> None:
    op.execute("ALTER TABLE v2_sessions DROP COLUMN IF EXISTS cost_micros_running")
