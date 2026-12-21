"""026_specs_todos_shadow_schema — spec-first architecture (Phase 1)

Introduces the shadow schema for the spec→todos→milestones rewrite
(see project_spec_architecture memory). Dual-write lands in Phase 2
behind a SPEC_DUAL_WRITE_PHONES allowlist so current bug/task/story/
feature traffic is untouched until Phase 4's canary cutover.

Three changes, all additive:

  1. specs — one row per session, holds the LLM-produced understanding
     of the user's request (intent + per-project analysis + acceptance
     criteria + scope_hint). Replaces the upfront bug-vs-feature
     classification that's been mis-routing cross-project asks.

  2. todos — N rows per spec. Each todo is a concrete change
     description. Scope becomes emergent: 1 todo × 1 project behaves
     like the old "bug", N todos × M projects behaves like the old
     "feature".

  3. milestones.todo_id — additive FK. Old milestones keep pointing
     at bugs/tasks via (parent_kind, parent_id); new milestones also
     stamp todo_id. The column is nullable so no backfill is needed.

Safety: IF NOT EXISTS everywhere. Runs cleanly on diverged
environments. No data migration. Rollback drops the new tables +
column — existing entity-based sessions are unaffected.

Revision ID: 026
Revises: 025
"""
from alembic import op

revision = "026"
down_revision = "025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ═══════════════════════════════════════════════════════════════
    # specs — one per session, 1:1
    # ═══════════════════════════════════════════════════════════════
    # Why 1:1 and not M:M: each inbound user turn is a new session
    # (session_manager rule). Re-opening a closed session is the
    # legacy flow; in the spec world, a "follow-up" message creates a
    # new session whose spec references the prior spec via
    # data.continues_spec_id. No FK — sessions can be migrated between
    # tenants and a hard FK would fight that.
    op.execute("""
        CREATE TABLE IF NOT EXISTS specs (
            id                    TEXT PRIMARY KEY,
            session_id            TEXT NOT NULL,
            tenant_id             TEXT NOT NULL DEFAULT '',
            workspace_id          TEXT NOT NULL DEFAULT '',
            phone                 TEXT NOT NULL DEFAULT '',
            channel               TEXT NOT NULL DEFAULT '',
            user_message          TEXT NOT NULL DEFAULT '',
            analysis              JSONB NOT NULL DEFAULT '{}'::jsonb,
            acceptance_criteria   JSONB NOT NULL DEFAULT '[]'::jsonb,
            scope_hint            TEXT NOT NULL DEFAULT 'unknown',
            state                 TEXT NOT NULL DEFAULT 'generating',
            generator_model       TEXT NOT NULL DEFAULT '',
            generator_provider    TEXT NOT NULL DEFAULT '',
            generator_tokens_in   INTEGER NOT NULL DEFAULT 0,
            generator_tokens_out  INTEGER NOT NULL DEFAULT 0,
            generator_latency_ms  INTEGER NOT NULL DEFAULT 0,
            generator_error       TEXT NOT NULL DEFAULT '',
            approved_at           TIMESTAMPTZ,
            approved_by           TEXT NOT NULL DEFAULT '',
            created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT specs_scope_hint_valid CHECK (scope_hint IN (
                'minimal', 'targeted', 'sprint', 'question', 'chat', 'unknown'
            )),
            CONSTRAINT specs_state_valid CHECK (state IN (
                'generating', 'generation_failed',
                'pending_approval', 'approved', 'revising',
                'rejected', 'executing',
                'completed', 'partial_success', 'failed',
                'cancelled', 'expired'
            ))
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_specs_session   ON specs(session_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_specs_tenant    ON specs(tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_specs_workspace ON specs(workspace_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_specs_phone     ON specs(phone)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_specs_state     ON specs(state)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_specs_created ON specs(created_at DESC)"
    )

    # ═══════════════════════════════════════════════════════════════
    # todos — N per spec
    # ═══════════════════════════════════════════════════════════════
    # projects is a JSONB array (not a junction table) because todos
    # are always fetched together with their spec — a junction would
    # add a join without any query benefit, and keeping project_ids
    # inline lets the spec_generator LLM emit todos in one JSON blob
    # without a second write.
    op.execute("""
        CREATE TABLE IF NOT EXISTS todos (
            id                  TEXT PRIMARY KEY,
            spec_id             TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE,
            order_idx           INTEGER NOT NULL DEFAULT 0,
            description         TEXT NOT NULL DEFAULT '',
            acceptance          TEXT NOT NULL DEFAULT '',
            project_ids         JSONB NOT NULL DEFAULT '[]'::jsonb,
            depends_on_todo_id  TEXT REFERENCES todos(id),
            state               TEXT NOT NULL DEFAULT 'pending',
            data                JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT todos_state_valid CHECK (state IN (
                'pending', 'executing', 'completed',
                'failed', 'cancelled', 'skipped'
            ))
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_todos_spec  ON todos(spec_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_todos_state ON todos(state)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_todos_deps ON todos(depends_on_todo_id) "
        "WHERE depends_on_todo_id IS NOT NULL"
    )

    # ═══════════════════════════════════════════════════════════════
    # milestones.todo_id — additive FK
    # ═══════════════════════════════════════════════════════════════
    # Legacy milestones keep parent_kind='bug'|'task' + parent_id.
    # Spec-flow milestones additionally stamp todo_id so the
    # milestone executor can find its parent in either world during
    # the dual-write window. After Phase 8 retirement the
    # (parent_kind, parent_id) columns become NULL-allowed.
    op.execute(
        "ALTER TABLE milestones ADD COLUMN IF NOT EXISTS todo_id TEXT "
        "REFERENCES todos(id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_milestones_todo ON milestones(todo_id) "
        "WHERE todo_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_milestones_todo")
    op.execute("ALTER TABLE milestones DROP COLUMN IF EXISTS todo_id")

    op.execute("DROP INDEX IF EXISTS idx_todos_deps")
    op.execute("DROP INDEX IF EXISTS idx_todos_state")
    op.execute("DROP INDEX IF EXISTS idx_todos_spec")
    op.execute("DROP TABLE IF EXISTS todos")

    op.execute("DROP INDEX IF EXISTS idx_specs_created")
    op.execute("DROP INDEX IF EXISTS idx_specs_state")
    op.execute("DROP INDEX IF EXISTS idx_specs_phone")
    op.execute("DROP INDEX IF EXISTS idx_specs_workspace")
    op.execute("DROP INDEX IF EXISTS idx_specs_tenant")
    op.execute("DROP INDEX IF EXISTS idx_specs_session")
    op.execute("DROP TABLE IF EXISTS specs")
