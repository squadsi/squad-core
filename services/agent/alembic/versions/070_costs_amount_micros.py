"""costs.amount_micros — precise (unrounded) per-call cost in micro-dollars

Money-accuracy fix (2026-07-07). `costs.amount_cents` is an INTEGER, so every
sub-cent LLM call rounds to 0. Agentic specs make hundreds of sub-cent calls
(execution/planning/analysis loops), so the ledger's summed `amount_cents`
under-counts real spend ~1.9x — a coupon spec that truly cost $1.36 recorded
$0.73. The exact tokens were always stored, so /cost/calls could recompute
`real_dollars` per row, but the aggregate rollups (/overview, /spec, /models,
/customer) summed the rounded cents and undercounted.

This adds `amount_micros BIGINT` = round(dollars * 1_000_000). The meter writes
it un-rounded at call time (accounting-correct: frozen at the price then in
effect). `_costs_sql` derives cost_usd as
COALESCE(amount_micros/1e6, amount_cents/100) so every rollup is precise for
new rows and falls back to the old rounded cents for pre-migration rows.

Additive + nullable → ADD COLUMN is a metadata-only op (no table rewrite) even
on a large costs table. Historical rows keep amount_micros=NULL and read via
the amount_cents fallback (no worse than today); a backfill script can fill
them from the stored tokens later if desired.

Revision ID: 070
Revises: 069
"""
from alembic import op

revision = "070"
down_revision = "069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE costs ADD COLUMN IF NOT EXISTS amount_micros BIGINT")


def downgrade() -> None:
    op.execute("ALTER TABLE costs DROP COLUMN IF EXISTS amount_micros")
