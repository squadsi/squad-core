"""075_costs_session_id — attribute pre-spec LLM spend by session

The meter-vs-bill audit (2026-07-14) found ~49% of Sonnet 5 OUTPUT tokens
unattributed to any spec: spec-gen + discovery + intake run BEFORE a spec
row exists (spec-gen CREATES the spec), so their charges land in `costs`
with spec_id=NULL and never appear in any spec's per-spec rollup — the
biggest single driver of the meter's ~35% undercount vs the AWS invoice.

`costs` had no session_id, so there was no key to recover them by. This
adds it, indexed. The write path (cost/context, cost/meter, cost/
litellm_hook) now tags every charge with the session, and spec-gen
back-fills spec_id onto the session's earlier NULL-spec rows the moment
the spec row is created — so a session→spec join recovers full per-spec
output.

Additive, metadata-only ADD COLUMN + one index. No rewrite, no data loss.

Revision ID: 075
Revises: 074
"""
from alembic import op

revision = "075"
down_revision = "074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE costs ADD COLUMN IF NOT EXISTS session_id TEXT")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_costs_session_ts ON costs(session_id, ts)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_costs_session_ts")
    op.execute("ALTER TABLE costs DROP COLUMN IF EXISTS session_id")
