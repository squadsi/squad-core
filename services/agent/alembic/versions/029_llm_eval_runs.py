"""029_llm_eval_runs — model bake-off storage for human evaluation

Introduces a single table `eval_runs` that stores one row per
(fixture × model) call so operators can compare model outputs
side-by-side for each pipeline stage (spec_generation, analysis,
planning, classification, routing, validation, escalation, …).

Every LLM call in the bake-off goes via Bedrock Converse API so we
can compare outputs on equal terms: same input shape, same sampling
params, same auth. The table stores:

  - raw_input / raw_output: verbatim for reproduction + diffing
  - parsed_output: best-effort JSON parse where applicable
  - tokens_in / tokens_out / latency_ms: cost + speed signals
  - human_rating (1-5) + human_notes: operator evaluation
  - error / timed_out: failure bookkeeping (no silent drops)

Revision ID: 029
Revises: 028
"""
from alembic import op

revision = "029"
down_revision = "028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS eval_runs (
            id SERIAL PRIMARY KEY,
            batch_id TEXT,
            fixture_id TEXT NOT NULL,
            task_type TEXT NOT NULL,
            model_id TEXT NOT NULL,
            provider TEXT,
            raw_input JSONB NOT NULL,
            raw_output TEXT,
            parsed_output JSONB,
            tokens_in INTEGER,
            tokens_out INTEGER,
            latency_ms INTEGER,
            timed_out BOOLEAN NOT NULL DEFAULT FALSE,
            error TEXT,
            human_rating INTEGER,
            human_notes TEXT,
            ran_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            rated_at TIMESTAMPTZ,
            CONSTRAINT eval_runs_rating_range
                CHECK (human_rating IS NULL OR human_rating BETWEEN 1 AND 5)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_eval_runs_fixture ON eval_runs (fixture_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_eval_runs_task_type ON eval_runs (task_type)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_eval_runs_batch ON eval_runs (batch_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_eval_runs_unrated "
        "ON eval_runs (task_type, fixture_id) WHERE human_rating IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS eval_runs")
