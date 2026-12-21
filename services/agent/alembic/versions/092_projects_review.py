"""092_projects_review — Projects Phase 2b (corrections, code map, touch alerts), additive.

PROJECTS-REQUIREMENTS.md R4.6 / R4.7 / R1.6 / R1.7.

  * initiative_code_links (Phase 0/2a, tiny) gets NULLABLE columns:
      human_set        true once a human decided the row (owner correction or
                       the end-of-review acceptance) — reruns never touch status,
                       health_override or note of such a row, and never delete it
      health_override  the owner's alive/dead verdict (wins over the computed health)
      note             the owner's words for this item
      atlas_state      live | stale — re-resolved after every atlas reindex of the
                       repo; an item that vanished is marked stale, never deleted
      atlas_checked_at / stale_since
  * decision_log (Phase 0, tiny) gets subject_kind / subject_key: the item
    (code_link atlas key, conflict key, provider) a correction is about (R4.6
    "linked to the item") + a partial index.
  * initiative_touch_alerts (NEW, empty): one row per (project, spec, code item)
    that a spec of the tenant touched while the project is active — the dedupe
    ledger + delivery record of the cross-project touch alert (R1.7).

Lock safety: all touched tables are new/tiny Projects tables (shadow only);
every statement runs under lock_timeout 3s with retries. No hot table changes.
Everything stays (default off).

Revision ID: 092
Revises: 091
"""
import time

from alembic import op

revision = "092"
down_revision = "091"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
HEALTH = ("working", "partial", "dead", "uncertain")
ATLAS_STATES = ("live", "stale")

NEW_TABLES = (
    ("initiative_touch_alerts", """
        CREATE TABLE IF NOT EXISTS initiative_touch_alerts (
            id             BIGSERIAL PRIMARY KEY,
            tenant_id      TEXT NOT NULL CHECK (tenant_id <> ''),
            initiative_id  TEXT NOT NULL REFERENCES initiatives(id) ON DELETE CASCADE,
            spec_id        TEXT NOT NULL,
            atlas_key      TEXT NOT NULL,
            project_id     TEXT,
            file_path      TEXT,
            source         TEXT NOT NULL DEFAULT 'pr'
                             CHECK (source IN ('pr', 'plan', 'manual')),
            ref            TEXT,
            batch_id       TEXT,
            delivery_json  JSONB,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (initiative_id, spec_id, atlas_key)
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_touch_alerts_tenant "
    "ON initiative_touch_alerts (tenant_id, initiative_id, created_at DESC)",
)


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


ALTERS = (
    ("initiative_code_links",
     "ALTER TABLE initiative_code_links "
     "ADD COLUMN IF NOT EXISTS human_set BOOLEAN, "
     "ADD COLUMN IF NOT EXISTS health_override TEXT, "
     "ADD COLUMN IF NOT EXISTS note TEXT, "
     "ADD COLUMN IF NOT EXISTS atlas_state TEXT, "
     "ADD COLUMN IF NOT EXISTS atlas_checked_at TIMESTAMPTZ, "
     "ADD COLUMN IF NOT EXISTS stale_since TIMESTAMPTZ"),
    ("decision_log",
     "ALTER TABLE decision_log "
     "ADD COLUMN IF NOT EXISTS subject_kind TEXT, "
     "ADD COLUMN IF NOT EXISTS subject_key TEXT"),
)

CONSTRAINTS = (
    ("initiative_code_links", "initiative_code_links_health_override_check",
     f"health_override IS NULL OR health_override IN ({_in(HEALTH)})"),
    ("initiative_code_links", "initiative_code_links_atlas_state_check",
     f"atlas_state IS NULL OR atlas_state IN ({_in(ATLAS_STATES)})"),
)

# decision_log / initiative_code_links are Projects tables (shadow, < 10k rows):
# a plain CREATE INDEX is a sub-second lock.
SMALL_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_decision_log_subject "
    "ON decision_log (tenant_id, initiative_id, subject_key) WHERE subject_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_code_links_tenant_project_file "
    "ON initiative_code_links (tenant_id, project_id, file_path)",
)


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout -> back off and retry
            last = e
            print(f"[092] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _has_constraint(name: str) -> bool:
    row = _exec(f"SELECT 1 FROM pg_constraint WHERE conname = '{name}'").fetchone()
    return row is not None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _name, ddl in NEW_TABLES:
            _retry(ddl)
        for ddl in NEW_TABLE_INDEXES:
            _retry(ddl)
        for _table, ddl in ALTERS:
            _retry(ddl)
        for table, name, body in CONSTRAINTS:
            if not _has_constraint(name):
                _retry(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({body})")
        for ddl in SMALL_TABLE_INDEXES:
            _retry(ddl)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DROP INDEX IF EXISTS ix_code_links_tenant_project_file")
        _retry("DROP INDEX IF EXISTS ix_decision_log_subject")
        for table, name, _body in CONSTRAINTS:
            _retry(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        _retry("ALTER TABLE decision_log DROP COLUMN IF EXISTS subject_kind, "
               "DROP COLUMN IF EXISTS subject_key")
        _retry("ALTER TABLE initiative_code_links DROP COLUMN IF EXISTS human_set, "
               "DROP COLUMN IF EXISTS health_override, DROP COLUMN IF EXISTS note, "
               "DROP COLUMN IF EXISTS atlas_state, DROP COLUMN IF EXISTS atlas_checked_at, "
               "DROP COLUMN IF EXISTS stale_since")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
