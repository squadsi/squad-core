"""100_project_costs — project-level cost attribution (additive, lock-safe)

Owner ask 2026-10-26: "in Ops I see cost per spec — how do I see cost per
project?". Per-spec spend already lives in `costs` (spec_id) and specs carry
initiative_id (089). What was missing: the Squad's OWN planning spend for a
project (kickoff turns, sheet drafts/redrafts, inventory, review
interpretation, plan drafts, check-ins, milestone verdicts) — those LLM calls
ran with an empty billing context, so their costs rows had no tenant, no spec
and nothing tying them to the project.

New NULLABLE columns, no defaults (metadata-only ALTERs, no table rewrite):
  * costs.initiative_id   — the project (initiatives.id) the call worked for
  * costs.milestone_id    — epic_phases.id when known (milestone check-in)
  * costs.feature_id      — epics.id when known
  * costs.project_stage   — kickoff | review | inventory | plan | checkin |
                            execution | attach | greenfield | memory | escalation
  * initiatives.cost_tracked_since — set to now() for every project that
    already exists: its planning LLM calls BEFORE this moment were never
    tagged and cannot be derived (shown as "not attributed before <date>").
    NULL for projects created after the deploy = fully attributed.

Derivable history needs no backfill rows: project specs are joined at read
time (specs.initiative_id + epic_specs) and Jev calls already carry
jev_calls.initiative_id + tokens (priced at read time).

Lock safety (prod 2026-10-26: costs ~1.5M rows with constant INSERTs,
initiatives < 50 rows): every ALTER runs with lock_timeout 3s + retries in an
autocommit block; the costs index is built CONCURRENTLY (partial — only
attributed rows, so it is tiny) and an INVALID leftover is dropped first.

Revision ID: 100
Revises: 099
"""
import time

from alembic import op

revision = "100"
down_revision = "099"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
_CIC_STATEMENT_TIMEOUT = "300s"

ALTERS = (
    "ALTER TABLE costs "
    "ADD COLUMN IF NOT EXISTS initiative_id TEXT, "
    "ADD COLUMN IF NOT EXISTS milestone_id INTEGER, "
    "ADD COLUMN IF NOT EXISTS feature_id INTEGER, "
    "ADD COLUMN IF NOT EXISTS project_stage TEXT",
    "ALTER TABLE initiatives ADD COLUMN IF NOT EXISTS cost_tracked_since TIMESTAMPTZ",
)

# Existing projects: planning spend before this migration is not attributable.
MARK_EXISTING = (
    "UPDATE initiatives SET cost_tracked_since = now() WHERE cost_tracked_since IS NULL"
)

CONCURRENT_INDEXES = (
    ("ix_costs_initiative_ts",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_costs_initiative_ts "
     "ON costs (initiative_id, ts) WHERE initiative_id IS NOT NULL"),
    ("ix_jev_calls_initiative",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jev_calls_initiative "
     "ON jev_calls (initiative_id) WHERE initiative_id IS NOT NULL"),
)


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout → back off and retry
            last = e
            print(f"[100] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _drop_if_invalid(name: str) -> None:
    row = _exec(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        f"WHERE c.relname = '{name}'"
    ).fetchone()
    if row is not None and not row[0]:
        print(f"[100] dropping INVALID leftover index {name}", flush=True)
        _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for ddl in ALTERS:
            _retry(ddl)
        _retry(MARK_EXISTING)
        _exec(f"SET statement_timeout = '{_CIC_STATEMENT_TIMEOUT}'")
        for name, ddl in CONCURRENT_INDEXES:
            _drop_if_invalid(name)
            _retry(ddl)
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for name, _ddl in CONCURRENT_INDEXES:
            _retry(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        _retry("ALTER TABLE initiatives DROP COLUMN IF EXISTS cost_tracked_since")
        _retry("ALTER TABLE costs DROP COLUMN IF EXISTS project_stage, "
               "DROP COLUMN IF EXISTS feature_id, DROP COLUMN IF EXISTS milestone_id, "
               "DROP COLUMN IF EXISTS initiative_id")
        _exec("RESET lock_timeout")
