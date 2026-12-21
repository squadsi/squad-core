"""052_schema_polish — index + comment + PK + FK fixes from Phase F audit

Bundles four small, safe schema additions discovered in the 2026-05-18
audit. Each is independently scoped; the migration runs them in one
transaction so a partial-failure rollback leaves the schema in a known
state.

F3 — `v2_sessions((data->>'spec_id'))` expression index. Every
`cost.meter.charge()` runs `UPDATE v2_sessions ... WHERE data->>'spec_id'
= %s` and every `cap_status` runs the same predicate as a SELECT. As
v2_sessions grows, those queries full-scan. The index is partial (only
rows that actually have a spec_id) to keep the index small.

F10 — Foreign keys for specs + milestones → tenants(id). Migration
034 added FKs for costs/acceptance_signals/revisions/clarification_
questions but explicitly skipped specs/todos/milestones. Tenant
deletion via the 001 cascade chain doesn't cascade through them, so
orphans pile up. Add FKs with ON DELETE CASCADE after backfilling
empty-string tenant_id rows to NULL so the constraint can apply.

NOTE: `todos` has no `tenant_id` column (migration 026 schema). Its
`spec_id REFERENCES specs(id) ON DELETE CASCADE` already cascades a
tenant-delete through `specs → todos` (and through to milestones via
the legacy chain), so adding a tenant_id column + FK here would be
extra work for no isolation benefit.

F12 — `v2_sessions.state` COMMENT was added in migration 043 with a
7-state list; the live pipeline writes 12+ values (planning,
analyzing, spec_executing_parallel, awaiting_approval, etc). Refresh
the COMMENT so future readers don't design state machines against a
stale enumeration.

F13 — `index_meta` PRIMARY KEY widened to include tenant_id.
Pre-fix PK = (project_id, repo_name); if two tenants ever share a
project_id+repo_name combo (shouldn't happen with UUIDs but contract
not enforced), one tenant clobbers the other's metadata. Widening
the PK to (tenant_id, project_id, repo_name) makes the isolation
explicit at the schema level.

Revision ID: 052
Revises: 051
"""
from alembic import op

revision = "052"
down_revision = "051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── F3: v2_sessions expression index on data->>'spec_id' ────────
    # CREATE INDEX CONCURRENTLY can't run in a transaction, so use a
    # plain CREATE INDEX. The table is small enough (low thousands of
    # rows) that the brief lock is acceptable; if this PR ever runs on
    # a much larger DB, switch to CONCURRENTLY in a separate one-off
    # migration outside alembic's transaction.
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_v2_sessions_data_spec_id
            ON v2_sessions ((data->>'spec_id'))
            WHERE data->>'spec_id' IS NOT NULL
    """)

    # ── F12: v2_sessions.state COMMENT refresh ──────────────────────
    op.execute("""
        COMMENT ON COLUMN v2_sessions.state IS
        'Pipeline lifecycle state. Known writers: '
        'intake, analyzing, planning, classifying, '
        'spec_pending_approval, spec_todos_pending_approval, '
        'spec_executing_parallel, awaiting_approval, '
        'executing, paused, '
        'completed, failed, cancelled, expired. '
        'Update this comment when adding new states; see '
        'feedback_state_machine_documentation. Last refreshed 2026-05-18.'
    """)

    # ── F13: index_meta primary key widened to include tenant_id ────
    # Drop existing PK + recreate with tenant_id leading. Safe under
    # the assumption no rows currently have NULL tenant_id (migration
    # 041 set NOT NULL on this column).
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'index_meta'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE index_meta DROP CONSTRAINT index_meta_pkey;
            END IF;
            -- Re-add with tenant_id leading.
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'index_meta'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE index_meta
                ADD CONSTRAINT index_meta_pkey
                PRIMARY KEY (tenant_id, project_id, repo_name);
            END IF;
        END $$
    """)

    # ── F10: tenant FKs on specs + milestones ──────────────────────
    # NOTE: `todos` is intentionally NOT in this list. The todos
    # schema (migration 026) has no `tenant_id` column at all —
    # `todos.spec_id REFERENCES specs(id) ON DELETE CASCADE` already
    # cascades a tenant-delete through `specs → todos`. Adding a
    # direct FK would require a new column + backfill, which is more
    # work than the audit benefit warrants (the cascade chain works
    # today).
    #
    # `milestones` includes tenant_id via the `_COMMON_COLUMNS`
    # template from migration 021. `specs` defines tenant_id directly
    # in migration 026.
    for tbl in ("specs", "milestones"):
        # Backfill empty-string tenant_ids to NULL first so the FK can
        # apply.
        op.execute(f"""
            UPDATE {tbl} SET tenant_id = NULL
             WHERE tenant_id = ''
        """)
        # Drop any duplicate FK we may have added in a prior partial run.
        op.execute(
            f"ALTER TABLE {tbl} "
            f"DROP CONSTRAINT IF EXISTS fk_{tbl}_tenant"
        )
        op.execute(f"""
            ALTER TABLE {tbl}
            ADD CONSTRAINT fk_{tbl}_tenant
            FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            ON DELETE CASCADE
            NOT VALID
        """)
        # NOT VALID means the constraint applies to FUTURE rows
        # immediately. Validating against existing rows is the slow
        # part — schedule it separately so the migration finishes fast.
        op.execute(
            f"ALTER TABLE {tbl} "
            f"VALIDATE CONSTRAINT fk_{tbl}_tenant"
        )


def downgrade() -> None:
    # Reverse in opposite order: drop FKs, restore old PK, drop the
    # spec_id index, leave the COMMENT alone (overwriting it back to
    # the stale 7-state list would re-introduce the drift).
    for tbl in ("milestones", "specs"):
        op.execute(
            f"ALTER TABLE {tbl} DROP CONSTRAINT IF EXISTS fk_{tbl}_tenant"
        )

    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'index_meta'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE index_meta DROP CONSTRAINT index_meta_pkey;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'index_meta'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE index_meta
                ADD CONSTRAINT index_meta_pkey
                PRIMARY KEY (project_id, repo_name);
            END IF;
        END $$
    """)

    op.execute("DROP INDEX IF EXISTS ix_v2_sessions_data_spec_id")
