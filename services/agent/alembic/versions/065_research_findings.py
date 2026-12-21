"""external research — durable shadow/apply log of validated research outcomes

Additive only. `research_findings` records every external-grounding run (one row
per spec research invocation): the trigger decision, the validated recommendation
(or fail-closed→ask), surviving findings + dropped reasons, sources, queries,
threshold flags, cost-relevant counters, and the mode (shadow|apply). This is what
we read in shadow to validate classifier precision + citation/entailment integrity
+ cost before flipping apply.

Revision ID: 065
Revises: 064
"""
from alembic import op

revision = "065"
down_revision = "064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_findings (
            id                   BIGSERIAL PRIMARY KEY,
            tenant_id            TEXT,
            spec_ref             TEXT,
            mode                 TEXT NOT NULL DEFAULT 'shadow',
            knowledge_bound      BOOLEAN NOT NULL DEFAULT FALSE,
            trigger_source       TEXT NOT NULL DEFAULT 'none',
            current_vendor       TEXT,
            in_stack             BOOLEAN NOT NULL DEFAULT FALSE,
            recommendation_valid BOOLEAN NOT NULL DEFAULT FALSE,
            recommended_approach TEXT,
            must_ask             BOOLEAN NOT NULL DEFAULT FALSE,
            crosses_threshold    JSONB,
            attempts             INT NOT NULL DEFAULT 0,
            queries              JSONB,
            sources              JSONB,
            findings             JSONB,
            dropped              JSONB,
            notes                TEXT,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_research_findings_spec "
        "ON research_findings (tenant_id, spec_ref)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_research_findings_created "
        "ON research_findings (created_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS research_findings")
