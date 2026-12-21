"""031_roadmap_1m_foundations — schema for the $1M roadmap

Adds the foundation tables and columns needed by the new pipeline:
  - clarification_questions  (week 1: clarification gate)
  - revisions                (week 4: bounded revision loop)
  - costs                    (week 0: internal cost meter — admin-only)
  - spec_templates           (week 6: spec library + remix)
  - acceptance_signals       (cross-cutting: signal log for analytics)
  - feature_flags            (week 0: flag-gated rollout for every feature)
  - session_events           (week 5: graph state machine audit log)
  - v2_sessions extra cols   (paused_at, branch_name, pr_url, etc.)
  - tenants extra cols       (cost caps, auto_approve config)
  - todos extra cols         (commit_sha, revision_round, regression_detected, ...)
  - preview_deployments cols (single-env-per-spec lifecycle)

Hard rules embedded in this schema:
  - Customer NEVER sees costs in cents — `costs` is admin-only. No tenant-
    facing query should ever join into it. (Admin route is the only consumer.)
  - Smoke-suite results land in `todos.smoke_failures_json` — never exposed
    via customer endpoints.

Idempotent: every CREATE has IF NOT EXISTS, every ADD COLUMN has IF NOT EXISTS.
Reversible: downgrade() drops everything in reverse dependency order.

Revision ID: 031
Revises: 030
"""
from alembic import op


revision = "031"
down_revision = "030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── feature_flags — keyed by (key, scope, scope_id) ─────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS feature_flags (
            id          SERIAL PRIMARY KEY,
            key         TEXT NOT NULL,
            value       TEXT NOT NULL DEFAULT 'false',
            scope       TEXT NOT NULL DEFAULT 'global'
                          CHECK (scope IN ('global', 'tenant', 'user')),
            scope_id    TEXT NOT NULL DEFAULT '',
            expires_at  TIMESTAMPTZ,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (key, scope, scope_id)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_feature_flags_key ON feature_flags(key)")
    # Postgres won't allow now() in a partial-index predicate (must be
    # IMMUTABLE). Index covers key+scope+scope_id; reader filters expires_at
    # at query time.
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_feature_flags_lookup
        ON feature_flags(key, scope, scope_id)
    """)

    # ── clarification_questions — pre-spec dialogue rounds ──────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS clarification_questions (
            id                    SERIAL PRIMARY KEY,
            session_id            TEXT NOT NULL,
            round_number          INTEGER NOT NULL DEFAULT 1,
            question              TEXT NOT NULL,
            answer                TEXT,
            confidence_before     REAL,
            confidence_after      REAL,
            asked_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            answered_at           TIMESTAMPTZ,
            ttl_at                TIMESTAMPTZ,
            CHECK (round_number BETWEEN 1 AND 3)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_clarif_session ON clarification_questions(session_id)")
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_clarif_pending
        ON clarification_questions(session_id, asked_at)
        WHERE answered_at IS NULL
    """)

    # ── revisions — feedback rounds against a todo ──────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS revisions (
            id              SERIAL PRIMARY KEY,
            todo_id         TEXT NOT NULL,
            spec_id         TEXT NOT NULL,
            project_id      TEXT,
            round_number    INTEGER NOT NULL DEFAULT 1,
            feedback_text   TEXT NOT NULL DEFAULT '',
            model_used      TEXT,
            cost_cents      INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending','executing','completed','failed','abandoned')),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            completed_at    TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_revisions_todo ON revisions(todo_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_revisions_spec ON revisions(spec_id)")
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_revisions_active
        ON revisions(todo_id, round_number)
        WHERE status IN ('pending','executing')
    """)

    # ── costs — INTERNAL ONLY, never customer-facing ────────────────────
    # Schema kept narrow + indexed for fast aggregation in admin views.
    op.execute("""
        CREATE TABLE IF NOT EXISTS costs (
            id              BIGSERIAL PRIMARY KEY,
            spec_id         TEXT,
            todo_id         TEXT,
            project_id      TEXT,
            tenant_id       TEXT,
            kind            TEXT NOT NULL
                              CHECK (kind IN ('tokens','preview_hours','build_minutes','smoke_runs','misc')),
            model           TEXT,
            amount_cents    INTEGER NOT NULL DEFAULT 0,
            input_tokens    INTEGER,
            output_tokens   INTEGER,
            cache_read_tokens   INTEGER,
            cache_write_tokens  INTEGER,
            ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
            metadata        JSONB NOT NULL DEFAULT '{}'::jsonb
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_costs_spec_ts ON costs(spec_id, ts)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_costs_tenant_ts ON costs(tenant_id, ts)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_costs_kind ON costs(kind, ts)")

    # ── spec_templates — reusable specs (week 6 remix library) ──────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS spec_templates (
            id              TEXT PRIMARY KEY,
            source_spec_id  TEXT,
            tenant_id       TEXT,
            project_id      TEXT,
            kind            TEXT NOT NULL
                              CHECK (kind IN ('public','customer_shared','private')),
            title           TEXT NOT NULL DEFAULT '',
            description     TEXT NOT NULL DEFAULT '',
            scope_summary   TEXT NOT NULL DEFAULT '',
            todos_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
            success_signal  JSONB NOT NULL DEFAULT '{}'::jsonb,
            share_count     INTEGER NOT NULL DEFAULT 0,
            fork_count      INTEGER NOT NULL DEFAULT 0,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            archived_at     TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_templates_kind ON spec_templates(kind)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_templates_tenant ON spec_templates(tenant_id)")
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_templates_active
        ON spec_templates(kind, created_at DESC)
        WHERE archived_at IS NULL
    """)

    # ── acceptance_signals — every accept/reject/auto-merge for analytics
    op.execute("""
        CREATE TABLE IF NOT EXISTS acceptance_signals (
            id                  BIGSERIAL PRIMARY KEY,
            spec_id             TEXT,
            todo_id             TEXT,
            tenant_id           TEXT,
            signal              TEXT NOT NULL
                                  CHECK (signal IN ('auto_approved','user_approved','user_revised','user_rejected','timeout_merged','abandoned','skipped')),
            lead_time_seconds   INTEGER,
            ts                  TIMESTAMPTZ NOT NULL DEFAULT now(),
            metadata            JSONB NOT NULL DEFAULT '{}'::jsonb
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_accept_spec ON acceptance_signals(spec_id, ts)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_accept_tenant_ts ON acceptance_signals(tenant_id, ts)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_accept_signal ON acceptance_signals(signal, ts)")

    # ── session_events — audit log for the graph state machine ──────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS session_events (
            id              BIGSERIAL PRIMARY KEY,
            session_id      TEXT NOT NULL,
            todo_id         TEXT,
            event_type      TEXT NOT NULL,
            actor           TEXT NOT NULL DEFAULT 'system'
                              CHECK (actor IN ('user','agent','system','admin')),
            actor_id        TEXT,
            payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
            ts              TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_sevents_session ON session_events(session_id, ts)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_sevents_type ON session_events(event_type, ts)")

    # ── v2_sessions extra columns ───────────────────────────────────────
    _add_col("v2_sessions", "paused_at",            "TIMESTAMPTZ")
    _add_col("v2_sessions", "cancel_reason",        "TEXT")
    _add_col("v2_sessions", "branch_name",          "TEXT")
    _add_col("v2_sessions", "pr_url",               "TEXT")
    _add_col("v2_sessions", "pr_number",            "INTEGER")
    _add_col("v2_sessions", "cost_cents_running",   "INTEGER NOT NULL DEFAULT 0")
    _add_col("v2_sessions", "clarification_round",  "INTEGER NOT NULL DEFAULT 0")
    _add_col("v2_sessions", "schema_version",       "INTEGER NOT NULL DEFAULT 1")

    # ── tenants extra columns ───────────────────────────────────────────
    _add_col("tenants", "cost_cap_cents_per_spec",      "INTEGER")
    _add_col("tenants", "cost_cap_cents_per_month",     "INTEGER")
    _add_col("tenants", "auto_approve_default",         "TEXT NOT NULL DEFAULT 'disabled' "
                                                        "CHECK (auto_approve_default IN ('disabled','low_risk','all'))")
    _add_col("tenants", "auto_approve_window_seconds",  "INTEGER NOT NULL DEFAULT 1800")
    _add_col("tenants", "auto_approve_paused_until",    "TIMESTAMPTZ")
    _add_col("tenants", "schema_version",               "INTEGER NOT NULL DEFAULT 1")

    # ── todos extra columns ─────────────────────────────────────────────
    _add_col("todos", "commit_sha",             "TEXT")
    _add_col("todos", "revision_round",         "INTEGER NOT NULL DEFAULT 0")
    _add_col("todos", "regression_detected",    "BOOLEAN NOT NULL DEFAULT FALSE")
    _add_col("todos", "smoke_failures_json",    "JSONB NOT NULL DEFAULT '[]'::jsonb")
    _add_col("todos", "auto_approve_armed_at",  "TIMESTAMPTZ")
    _add_col("todos", "accepted_via",           "TEXT "
                                                "CHECK (accepted_via IS NULL OR accepted_via IN ('explicit','timer','admin'))")
    _add_col("todos", "preview_url",            "TEXT")  # spec-level preview redeployed per todo

    # ── preview_deployments extra columns (single-env-per-spec lifecycle)
    _add_col("preview_deployments", "ttl_at",                "TIMESTAMPTZ")
    _add_col("preview_deployments", "last_redeployed_at",    "TIMESTAMPTZ")
    _add_col("preview_deployments", "last_verified_at",      "TIMESTAMPTZ")
    _add_col("preview_deployments", "regression_detected",   "BOOLEAN NOT NULL DEFAULT FALSE")


def downgrade() -> None:
    # Reverse-dependency order: drop columns before tables they reference.
    _drop_col("preview_deployments", "regression_detected")
    _drop_col("preview_deployments", "last_verified_at")
    _drop_col("preview_deployments", "last_redeployed_at")
    _drop_col("preview_deployments", "ttl_at")

    _drop_col("todos", "preview_url")
    _drop_col("todos", "accepted_via")
    _drop_col("todos", "auto_approve_armed_at")
    _drop_col("todos", "smoke_failures_json")
    _drop_col("todos", "regression_detected")
    _drop_col("todos", "revision_round")
    _drop_col("todos", "commit_sha")

    _drop_col("tenants", "schema_version")
    _drop_col("tenants", "auto_approve_paused_until")
    _drop_col("tenants", "auto_approve_window_seconds")
    _drop_col("tenants", "auto_approve_default")
    _drop_col("tenants", "cost_cap_cents_per_month")
    _drop_col("tenants", "cost_cap_cents_per_spec")

    _drop_col("v2_sessions", "schema_version")
    _drop_col("v2_sessions", "clarification_round")
    _drop_col("v2_sessions", "cost_cents_running")
    _drop_col("v2_sessions", "pr_number")
    _drop_col("v2_sessions", "pr_url")
    _drop_col("v2_sessions", "branch_name")
    _drop_col("v2_sessions", "cancel_reason")
    _drop_col("v2_sessions", "paused_at")

    op.execute("DROP TABLE IF EXISTS session_events")
    op.execute("DROP TABLE IF EXISTS acceptance_signals")
    op.execute("DROP TABLE IF EXISTS spec_templates")
    op.execute("DROP TABLE IF EXISTS costs")
    op.execute("DROP TABLE IF EXISTS revisions")
    op.execute("DROP TABLE IF EXISTS clarification_questions")
    op.execute("DROP TABLE IF EXISTS feature_flags")


def _add_col(table: str, column: str, type_clause: str) -> None:
    """Idempotent column add: skip if already present."""
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {type_clause}")


def _drop_col(table: str, column: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
