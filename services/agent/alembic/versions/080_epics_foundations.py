"""080_epics_foundations — schema for the Epics layer (M0)

Epics = a top-level orchestration layer ABOVE specs (EPICS_DESIGN_2026-08-12):
a large external brief (Drive folder / PRD pack) → ingest → deep analysis →
decompose into phases→specs → orchestrate by reusing the spec pipeline →
complete rollup → remember. This migration lands ONLY the M0 foundation: the
tables. No intelligence, no execution — those arrive in M1-M4.

Ops-scoped only. Nothing here is customer-facing; no column joins into cost
views. Additive + idempotent (every CREATE has IF NOT EXISTS), reversible
(downgrade drops in reverse dependency order).

Revision ID: 080
Revises: 079
"""
from alembic import op

revision = "080"
down_revision = "079"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── epics — one row per program of work ─────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS epics (
            id                 SERIAL PRIMARY KEY,
            slug               TEXT NOT NULL UNIQUE,
            title              TEXT NOT NULL,
            source_kind        TEXT NOT NULL DEFAULT 'drive'
                                 CHECK (source_kind IN ('drive', 'prd', 'upload')),
            source_ref         TEXT,
            tenant_id          TEXT,
            repos              JSONB NOT NULL DEFAULT '[]'::jsonb,
            status             TEXT NOT NULL DEFAULT 'ingesting'
                                 CHECK (status IN ('ingesting','analyzing','decomposed',
                                        'awaiting_approval','executing','blocked',
                                        'complete','abandoned')),
            understanding_json JSONB,
            acceptance_json    JSONB,
            budget_cents       INTEGER,
            spent_cents        INTEGER NOT NULL DEFAULT 0,
            created_by         TEXT,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_epics_status ON epics(status)")

    # ── epic_documents — the ingested, injection-fenced corpus ──────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS epic_documents (
            id          SERIAL PRIMARY KEY,
            epic_id     INTEGER NOT NULL REFERENCES epics(id) ON DELETE CASCADE,
            name        TEXT NOT NULL,
            mime        TEXT,
            order_idx   INTEGER NOT NULL DEFAULT 0,
            text        TEXT NOT NULL DEFAULT '',
            sha256      TEXT,
            bytes       INTEGER,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (epic_id, name)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_documents_epic ON epic_documents(epic_id)")

    # ── epic_phases — ordered stages of the epic ────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS epic_phases (
            id              SERIAL PRIMARY KEY,
            epic_id         INTEGER NOT NULL REFERENCES epics(id) ON DELETE CASCADE,
            order_idx       INTEGER NOT NULL DEFAULT 0,
            title           TEXT NOT NULL,
            goal            TEXT,
            status          TEXT NOT NULL DEFAULT 'planned'
                              CHECK (status IN ('planned','active','complete','blocked')),
            acceptance_json JSONB,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (epic_id, order_idx)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_phases_epic ON epic_phases(epic_id)")

    # ── epic_specs — the decomposed specs, linked to the real specs row ──
    op.execute("""
        CREATE TABLE IF NOT EXISTS epic_specs (
            id           SERIAL PRIMARY KEY,
            epic_id      INTEGER NOT NULL REFERENCES epics(id) ON DELETE CASCADE,
            phase_id     INTEGER REFERENCES epic_phases(id) ON DELETE SET NULL,
            order_idx    INTEGER NOT NULL DEFAULT 0,
            title        TEXT NOT NULL,
            repo         TEXT,
            brief        TEXT NOT NULL DEFAULT '',
            depends_on   JSONB NOT NULL DEFAULT '[]'::jsonb,
            file_scopes  JSONB NOT NULL DEFAULT '[]'::jsonb,
            spec_id      TEXT,
            -- one spec can open one PR PER PROJECT (multi-repo) → track them all;
            -- the spec is "merged" only when every PR in pr_urls is merged.
            pr_urls      JSONB NOT NULL DEFAULT '[]'::jsonb,
            status       TEXT NOT NULL DEFAULT 'planned'
                          CHECK (status IN ('planned','dispatched','executing',
                                 'pr_open','merged','partial_success','failed','blocked')),
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_specs_epic ON epic_specs(epic_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_specs_phase ON epic_specs(phase_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_specs_spec ON epic_specs(spec_id)")

    # ── epic_events — the audit spine (alongside pipeline_events) ────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS epic_events (
            id        SERIAL PRIMARY KEY,
            epic_id   INTEGER NOT NULL REFERENCES epics(id) ON DELETE CASCADE,
            kind      TEXT NOT NULL,
            data_json JSONB,
            ts        TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_epic_events_epic ON epic_events(epic_id, ts)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS epic_events")
    op.execute("DROP TABLE IF EXISTS epic_specs")
    op.execute("DROP TABLE IF EXISTS epic_phases")
    op.execute("DROP TABLE IF EXISTS epic_documents")
    op.execute("DROP TABLE IF EXISTS epics")
