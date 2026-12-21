"""089_projects_foundations — SquadCode "Projects" Phase 0 schema (additive)

PROJECTS-GAP-MAP.md §3 "Build" + §4 Phase 0. A Project (DB name
`initiatives`, UI "Project / مشروع") is a LOGICAL capability that can
span many repos of one tenant; Feature = epics, Milestone = epic_phases
(NEVER the legacy per-todo milestones table — R2.5), planned spec = epic_specs.

New tables (all CREATE ... IF NOT EXISTS, empty at creation):
  * initiatives              — the project row (kind new|continuation, charter)
  * initiative_repos         — project <-> repo (SquadCode projects row) links
  * initiative_code_links    — M:N project <-> code item, keyed by a STABLE atlas
                               key (atlas ids are regenerated on reindex)
  * decision_log             — every project decision (RACI snapshot, Jev
                               verdict/confidence/evidence, lifecycle status)
  * raci_templates           — fixed templates (seeded in Phase 1)
  * raci_assignments         — (level, scope, decision_type, role) -> user;
                               at most ONE A per cell is a DB invariant
  * jev_calls                — durable log of every jev.decide() call (R7.6)

New NULLABLE columns, no defaults (metadata-only ALTERs, no table rewrite):
  * epics.initiative_id
  * epic_phases.outcome / checkin_state / checkin_at
    (acceptance already exists as epic_phases.acceptance_json — migration 080)
  * epic_specs.detail_level
  * specs.initiative_id / feature_id / milestone_id
         started_at / finished_at / pr_opened_at / merged_at

Lock safety (prod sizes 2026-10-24: specs ~1k rows / 6 MB, epics* 0 rows):
every ALTER runs with lock_timeout 3s + retries in an autocommit block; the
indexes on existing tables are built CONCURRENTLY. Foreign keys are NOT added
to specs (FK validation would scan + lock it and couple the hot spec path to
the new tables); specs.milestone_id references epic_phases.id and
specs.feature_id references epics.id — enforced in code (projects/) and
pinned by tests (R2.5: never the legacy milestones table).

Everything is (default off): with the flag off nothing
reads or writes these tables (R9.2), except the spec lifecycle timestamps
(R5.5), which are stamped for every spec. Old code ignores the new columns.

Revision ID: 089
Revises: 088
"""
import time

from alembic import op

revision = "089"
down_revision = "088"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
_CIC_STATEMENT_TIMEOUT = "180s"

# ── new tables ────────────────────────────────────────────────────────────
NEW_TABLES = (
    ("initiatives", """
        CREATE TABLE IF NOT EXISTS initiatives (
            id               TEXT PRIMARY KEY,
            tenant_id        TEXT NOT NULL CHECK (tenant_id <> ''),
            name             TEXT NOT NULL,
            goal             TEXT,
            description      TEXT,
            kind             TEXT NOT NULL
                               CHECK (kind IN ('new', 'continuation')),
            status           TEXT NOT NULL DEFAULT 'draft'
                               CHECK (status IN ('draft', 'kickoff', 'inventory',
                                      'correction', 'planning', 'executing',
                                      'paused', 'done', 'archived')),
            charter_json     JSONB,
            charter_version  INTEGER NOT NULL DEFAULT 0,
            created_by       TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("initiative_repos", """
        CREATE TABLE IF NOT EXISTS initiative_repos (
            id             BIGSERIAL PRIMARY KEY,
            initiative_id  TEXT NOT NULL REFERENCES initiatives(id) ON DELETE CASCADE,
            tenant_id      TEXT NOT NULL CHECK (tenant_id <> ''),
            project_id     TEXT NOT NULL,
            repo_name      TEXT,
            added_by       TEXT,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (initiative_id, project_id)
        )
    """),
    ("initiative_code_links", """
        CREATE TABLE IF NOT EXISTS initiative_code_links (
            id             BIGSERIAL PRIMARY KEY,
            initiative_id  TEXT NOT NULL REFERENCES initiatives(id) ON DELETE CASCADE,
            tenant_id      TEXT NOT NULL CHECK (tenant_id <> ''),
            atlas_key      TEXT NOT NULL,
            project_id     TEXT NOT NULL,
            repo_name      TEXT,
            item_kind      TEXT NOT NULL,
            item_name      TEXT NOT NULL,
            file_path      TEXT NOT NULL DEFAULT '',
            source         TEXT NOT NULL
                             CHECK (source IN ('inventory', 'manual', 'spec')),
            status         TEXT NOT NULL DEFAULT 'proposed'
                             CHECK (status IN ('proposed', 'confirmed', 'rejected')),
            confidence     REAL CHECK (confidence IS NULL
                                       OR (confidence >= 0 AND confidence <= 1)),
            evidence_json  JSONB,
            decision_id    BIGINT,
            decided_by     TEXT,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (initiative_id, atlas_key)
        )
    """),
    ("decision_log", """
        CREATE TABLE IF NOT EXISTS decision_log (
            id              BIGSERIAL PRIMARY KEY,
            tenant_id       TEXT NOT NULL CHECK (tenant_id <> ''),
            decision_type   TEXT NOT NULL,
            level           TEXT NOT NULL
                              CHECK (level IN ('initiative', 'feature',
                                     'milestone', 'spec')),
            initiative_id   TEXT REFERENCES initiatives(id) ON DELETE CASCADE,
            feature_id      INTEGER,
            milestone_id    INTEGER,
            spec_id         TEXT,
            title           TEXT NOT NULL DEFAULT '',
            body            TEXT,
            source          TEXT,
            raci_snapshot   JSONB,
            jev_call_id     BIGINT,
            jev_verdict     TEXT,
            jev_confidence  REAL,
            jev_evidence    JSONB,
            irreversible    BOOLEAN NOT NULL DEFAULT false,
            status          TEXT NOT NULL DEFAULT 'proposed'
                              CHECK (status IN ('proposed', 'active',
                                     'superseded', 'stale', 'rejected')),
            supersedes_id   BIGINT REFERENCES decision_log(id) ON DELETE SET NULL,
            decided_by      TEXT,
            decided_at      TIMESTAMPTZ,
            outcome         TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("raci_templates", """
        CREATE TABLE IF NOT EXISTS raci_templates (
            id          SERIAL PRIMARY KEY,
            key         TEXT NOT NULL,
            tenant_id   TEXT,
            name        TEXT NOT NULL,
            cells_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
            version     INTEGER NOT NULL DEFAULT 1,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("raci_assignments", """
        CREATE TABLE IF NOT EXISTS raci_assignments (
            id              BIGSERIAL PRIMARY KEY,
            tenant_id       TEXT NOT NULL CHECK (tenant_id <> ''),
            level           TEXT NOT NULL
                              CHECK (level IN ('initiative', 'feature', 'milestone')),
            scope_id        TEXT NOT NULL,
            decision_type   TEXT NOT NULL DEFAULT '*',
            role            TEXT NOT NULL CHECK (role IN ('R', 'A', 'C', 'I')),
            user_id         TEXT NOT NULL,
            principal_kind  TEXT NOT NULL DEFAULT 'human'
                              CHECK (principal_kind IN ('human', 'agent')),
            template_key    TEXT,
            created_by      TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (role <> 'A' OR principal_kind = 'human'),
            UNIQUE (level, scope_id, decision_type, role, user_id)
        )
    """),
    ("jev_calls", """
        CREATE TABLE IF NOT EXISTS jev_calls (
            id              BIGSERIAL PRIMARY KEY,
            tenant_id       TEXT,
            decision_type   TEXT NOT NULL,
            seam            TEXT,
            mode            TEXT NOT NULL
                              CHECK (mode IN ('off', 'shadow', 'enforce')),
            question_kind   TEXT,
            state_digest    TEXT,
            verdict         TEXT,
            value           REAL,
            confidence      REAL,
            threshold       REAL,
            outcome         TEXT NOT NULL,
            evidence_json   JSONB,
            tokens_in       INTEGER,
            tokens_out      INTEGER,
            latency_ms      INTEGER,
            model           TEXT,
            error           TEXT,
            initiative_id   TEXT,
            spec_id         TEXT,
            decision_id     BIGINT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
)

# Indexes on the NEW (empty) tables — plain CREATE INDEX is instant.
NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_initiatives_tenant ON initiatives (tenant_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_initiative_repos_tenant_project "
    "ON initiative_repos (tenant_id, project_id)",
    "CREATE INDEX IF NOT EXISTS ix_initiative_code_links_tenant_key "
    "ON initiative_code_links (tenant_id, atlas_key)",
    "CREATE INDEX IF NOT EXISTS ix_decision_log_scope "
    "ON decision_log (tenant_id, initiative_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_decision_log_spec "
    "ON decision_log (spec_id) WHERE spec_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_raci_templates_key "
    "ON raci_templates (key, COALESCE(tenant_id, ''))",
    "CREATE INDEX IF NOT EXISTS ix_raci_assignments_scope "
    "ON raci_assignments (tenant_id, level, scope_id)",
    # R8.2 exactly-one-A: the DB guarantees AT MOST one A per
    # (level, scope, decision_type); "at least one" is validated in code.
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_raci_single_a "
    "ON raci_assignments (level, scope_id, decision_type) WHERE role = 'A'",
    "CREATE INDEX IF NOT EXISTS ix_jev_calls_type_ts ON jev_calls (decision_type, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_jev_calls_tenant_ts ON jev_calls (tenant_id, created_at)",
)

# ── nullable columns on existing tables (metadata-only, no default) ───────
ALTERS = (
    ("epics", "ALTER TABLE epics ADD COLUMN IF NOT EXISTS initiative_id TEXT"),
    ("epic_phases",
     "ALTER TABLE epic_phases "
     "ADD COLUMN IF NOT EXISTS outcome TEXT, "
     "ADD COLUMN IF NOT EXISTS checkin_state TEXT, "
     "ADD COLUMN IF NOT EXISTS checkin_at TIMESTAMPTZ"),
    ("epic_specs", "ALTER TABLE epic_specs ADD COLUMN IF NOT EXISTS detail_level TEXT"),
    ("specs",
     "ALTER TABLE specs "
     "ADD COLUMN IF NOT EXISTS initiative_id TEXT, "
     "ADD COLUMN IF NOT EXISTS feature_id INTEGER, "
     "ADD COLUMN IF NOT EXISTS milestone_id INTEGER, "
     "ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ, "
     "ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ, "
     "ADD COLUMN IF NOT EXISTS pr_opened_at TIMESTAMPTZ, "
     "ADD COLUMN IF NOT EXISTS merged_at TIMESTAMPTZ"),
)

# Indexes on EXISTING tables → CONCURRENTLY (never blocks spec writes).
CONCURRENT_INDEXES = (
    ("ix_specs_initiative",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_specs_initiative "
     "ON specs (initiative_id) WHERE initiative_id IS NOT NULL"),
    ("ix_epics_initiative",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_epics_initiative "
     "ON epics (initiative_id) WHERE initiative_id IS NOT NULL"),
)


def _conn():
    return op.get_bind()


def _exec(sql: str):
    return _conn().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout → back off and retry
            last = e
            print(f"[089] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _drop_if_invalid(name: str) -> None:
    row = _exec(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        f"WHERE c.relname = '{name}'"
    ).fetchone()
    if row is not None and not row[0]:
        print(f"[089] dropping INVALID leftover index {name}", flush=True)
        _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _name, ddl in NEW_TABLES:
            _retry(ddl)
        for ddl in NEW_TABLE_INDEXES:
            _retry(ddl)
        for _table, ddl in ALTERS:
            _retry(ddl)
        _exec(f"SET statement_timeout = '{_CIC_STATEMENT_TIMEOUT}'")
        for name, ddl in CONCURRENT_INDEXES:
            _drop_if_invalid(name)
            _exec(ddl)
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _ddl in CONCURRENT_INDEXES:
            _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(
            "ALTER TABLE specs "
            "DROP COLUMN IF EXISTS initiative_id, DROP COLUMN IF EXISTS feature_id, "
            "DROP COLUMN IF EXISTS milestone_id, DROP COLUMN IF EXISTS started_at, "
            "DROP COLUMN IF EXISTS finished_at, DROP COLUMN IF EXISTS pr_opened_at, "
            "DROP COLUMN IF EXISTS merged_at"
        )
        _retry("ALTER TABLE epic_specs DROP COLUMN IF EXISTS detail_level")
        _retry(
            "ALTER TABLE epic_phases DROP COLUMN IF EXISTS outcome, "
            "DROP COLUMN IF EXISTS checkin_state, DROP COLUMN IF EXISTS checkin_at"
        )
        _retry("ALTER TABLE epics DROP COLUMN IF EXISTS initiative_id")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
