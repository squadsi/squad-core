"""091_projects_inventory — Projects Phase 2a (inventory sweep) schema, additive.

PROJECTS-GAP-MAP.md §4 Phase 2a / PROJECTS-REQUIREMENTS.md R4.1–R4.8.

  * initiative_inventory_runs (NEW, empty) — one VERSIONED inventory report per
    run of the durable job initiative.inventory: params, repos scanned + atlas
    index dates, items (evidence / confidence / health signals), conflicts, the
    diff against the previous version, cost + latency stats.
  * initiative_code_links (Phase 0, still tiny) gets NULLABLE columns:
      health           working | partial | dead | uncertain (alive/dead verdict,
                       NEVER from Jev alone; "dead" needs >= 2 independent signals)
      health_signals   the signals behind health (git recency, reachability ...)
      line_start       first line of the item (file:line in the appendix)
      inventory_run_id the run that last wrote the row
    status keeps its 089 lifecycle (proposed -> confirmed | rejected): owner
    corrections are Phase 2b (R4.6).
  * initiatives.status CHECK gains 'inventory_review' (inventory done, waiting
    for the second discussion). The table is tiny (Phase 1, shadow only): the
    constraint swap is one short lock under lock_timeout 3s with retries; the
    new CHECK is a superset of the old one.

No change to any hot table. Everything stays (default off).

Revision ID: 091
Revises: 090
"""
import time

from alembic import op

revision = "091"
down_revision = "090"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

STATUSES = ("draft", "kickoff", "inventory", "inventory_review", "correction", "planning",
            "executing", "paused", "done", "archived")
OLD_STATUSES = tuple(s for s in STATUSES if s != "inventory_review")
HEALTH = ("working", "partial", "dead", "uncertain")

NEW_TABLES = (
    ("initiative_inventory_runs", """
        CREATE TABLE IF NOT EXISTS initiative_inventory_runs (
            id             BIGSERIAL PRIMARY KEY,
            initiative_id  TEXT NOT NULL REFERENCES initiatives(id) ON DELETE CASCADE,
            tenant_id      TEXT NOT NULL CHECK (tenant_id <> ''),
            version        INTEGER NOT NULL,
            status         TEXT NOT NULL DEFAULT 'running'
                             CHECK (status IN ('running', 'done', 'partial', 'failed')),
            trigger        TEXT NOT NULL DEFAULT 'auto'
                             CHECK (trigger IN ('auto', 'manual', 'rerun', 'eval')),
            job_id         TEXT,
            requested_by   TEXT,
            params_json    JSONB,
            repos_json     JSONB,
            summary_json   JSONB,
            report_json    JSONB,
            diff_json      JSONB,
            stats_json     JSONB,
            error          TEXT,
            started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at    TIMESTAMPTZ,
            UNIQUE (initiative_id, version)
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_inventory_runs_tenant "
    "ON initiative_inventory_runs (tenant_id, initiative_id, version DESC)",
)

ALTERS = (
    ("initiative_code_links",
     "ALTER TABLE initiative_code_links "
     "ADD COLUMN IF NOT EXISTS health TEXT, "
     "ADD COLUMN IF NOT EXISTS health_signals JSONB, "
     "ADD COLUMN IF NOT EXISTS line_start INTEGER, "
     "ADD COLUMN IF NOT EXISTS inventory_run_id BIGINT"),
)


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


CONSTRAINTS = (
    # (table, constraint name, CHECK body)
    ("initiative_code_links", "initiative_code_links_health_check",
     f"health IS NULL OR health IN ({_in(HEALTH)})"),
)

STATUS_CHECK_UP = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(STATUSES)}))"
)
STATUS_CHECK_DOWN = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(OLD_STATUSES)}))"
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
            print(f"[091] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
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
        _retry(STATUS_CHECK_UP)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("UPDATE initiatives SET status = 'inventory' WHERE status = 'inventory_review'")
        _retry(STATUS_CHECK_DOWN)
        for table, name, _body in CONSTRAINTS:
            _retry(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        _retry("ALTER TABLE initiative_code_links DROP COLUMN IF EXISTS health, "
               "DROP COLUMN IF EXISTS health_signals, DROP COLUMN IF EXISTS line_start, "
               "DROP COLUMN IF EXISTS inventory_run_id")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
