"""pipeline event spine — one queryable log for gate/failure/substitution/stage

Additive only. `pipeline_events` is the durable, queryable record of the four
load-bearing pipeline events that today only reach rotating container stdout:
gate decisions, terminal failure causes, model substitutions, and stage
outcomes (harvest W0 — RUFLO_HARVEST_PLAN). Written best-effort + flag-gated
 from observability/pipeline_events.py; this closes the
observability hole behind the zombie-spec epidemic and is the shared spine
W1c / W3 / W5 read from.

Revision ID: 068
Revises: 067
"""
from alembic import op

revision = "068"
down_revision = "067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS pipeline_events (
            id          BIGSERIAL PRIMARY KEY,
            ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
            tenant_id   TEXT,
            spec_id     TEXT,
            session_id  TEXT,
            stage       TEXT,
            kind        TEXT NOT NULL,
            model       TEXT,
            ok          BOOLEAN,
            detail      JSONB
        )
        """
    )
    # Kind + time: the "four kinds visible in one SQL query" gate + digests.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pipeline_events_kind_ts "
        "ON pipeline_events (kind, ts)"
    )
    # Spec join: the per-spec forensic timeline (zombie post-mortems).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pipeline_events_spec "
        "ON pipeline_events (spec_id, ts)"
    )
    # Tenant slice for per-tenant reports.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pipeline_events_tenant "
        "ON pipeline_events (tenant_id, ts)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pipeline_events")
