"""058_contracts_and_loop_traces — durable contracts + loop timeline (2026-06-13)

Three additive changes, all backward-compatible:

1. **specs.contracts** (JSONB) — contracts were only ever held in
   `session.data.spec.contracts`, which expires with the session. The
   cross-todo verifier (`v2/contracts/verifier.py:verify_spec_finalize`)
   therefore found 0 contracts in 201 specs. This column gives contracts
   a durable home alongside `acceptance_criteria`, so the verifier (and
   any later audit / strict-mode flip) can read them after the session
   is gone.

2. **loop_runs** — one row per retry-loop episode (a chain-walk across
   the model fallback chain, OR a preflight build self-heal loop). The
   loops already run; nothing persisted them. Operator-only "Loop
   Timeline". Keyed `(spec_id, project_id, todo_idx)` because a spec
   runs todos across MULTIPLE projects — the same todo_id can run on
   different projects within one spec.

3. **loop_iterations** — N rows per loop_run, one per attempt
   ("model A failed → model B passed", "build red TS2304 → fixed →
   green"). Append-only telemetry, BIGSERIAL like `llm_decisions`.

Both loop tables are written only when loop-trace-enabled is on
(default off); the tables existing is harmless when the flag is off.
"""
from alembic import op

revision = "058"
down_revision = "057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Durable contracts on specs (mirrors acceptance_criteria JSONB).
    op.execute(
        "ALTER TABLE specs ADD COLUMN IF NOT EXISTS "
        "contracts JSONB NOT NULL DEFAULT '[]'::jsonb"
    )

    # 2. loop_runs — TEXT pk (a parent entity, like specs).
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS loop_runs (
            id              TEXT PRIMARY KEY,
            spec_id         TEXT NOT NULL DEFAULT '',
            todo_id         TEXT NOT NULL DEFAULT '',
            todo_idx        INTEGER,
            project_id      TEXT NOT NULL DEFAULT '',
            tenant_id       TEXT NOT NULL DEFAULT '',
            loop_type       TEXT NOT NULL,
            stage           TEXT NOT NULL DEFAULT '',
            outcome         TEXT NOT NULL DEFAULT 'running',
            iteration_count INTEGER NOT NULL DEFAULT 0,
            detail          JSONB NOT NULL DEFAULT '{}'::jsonb,
            started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            ended_at        TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_spec "
        "ON loop_runs(spec_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_tenant "
        "ON loop_runs(tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_spec_todo "
        "ON loop_runs(spec_id, project_id, todo_idx)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_started "
        "ON loop_runs(started_at DESC)"
    )

    # 3. loop_iterations — BIGSERIAL (append-only telemetry, like
    # llm_decisions). tenant_id/spec_id denormalized for fast timeline
    # queries without a join.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS loop_iterations (
            id               BIGSERIAL PRIMARY KEY,
            loop_run_id      TEXT NOT NULL
                             REFERENCES loop_runs(id) ON DELETE CASCADE,
            iteration_number INTEGER NOT NULL,
            passed           BOOLEAN NOT NULL DEFAULT FALSE,
            model            TEXT NOT NULL DEFAULT '',
            provider         TEXT NOT NULL DEFAULT '',
            latency_ms       INTEGER NOT NULL DEFAULT 0,
            summary          TEXT NOT NULL DEFAULT '',
            spec_id          TEXT NOT NULL DEFAULT '',
            tenant_id        TEXT NOT NULL DEFAULT '',
            detail           JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_iterations_run "
        "ON loop_iterations(loop_run_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_iterations_spec "
        "ON loop_iterations(spec_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_iterations_created "
        "ON loop_iterations(created_at DESC)"
    )


def downgrade() -> None:
    # Child first (FK), then parent, then the additive column.
    op.execute("DROP INDEX IF EXISTS idx_loop_iterations_created")
    op.execute("DROP INDEX IF EXISTS idx_loop_iterations_spec")
    op.execute("DROP INDEX IF EXISTS idx_loop_iterations_run")
    op.execute("DROP TABLE IF EXISTS loop_iterations")

    op.execute("DROP INDEX IF EXISTS idx_loop_runs_started")
    op.execute("DROP INDEX IF EXISTS idx_loop_runs_spec_todo")
    op.execute("DROP INDEX IF EXISTS idx_loop_runs_tenant")
    op.execute("DROP INDEX IF EXISTS idx_loop_runs_spec")
    op.execute("DROP TABLE IF EXISTS loop_runs")

    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS contracts")
