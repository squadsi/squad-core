"""101_project_archive — /project terminate | archive | unarchive (additive, lock-safe)

Owner ask 2026-10-26: stop / terminate / archive a project.

  * initiatives.status CHECK gains 'cancelled' — a terminated project. Until
    now /project cancel wrote 'archived' (the CHECK had no 'cancelled'), which
    collides with the new archive (= hidden) state. Existing 'archived' rows
    were all cancelled projects -> they become 'cancelled'. 'archived' stays in
    the CHECK so code still running during the deploy keeps working (new code
    reads a legacy 'archived' status as cancelled).
  * initiatives.archived_at / archived_by — NULLABLE, no default (metadata-only
    ALTER): the project is hidden from lists, the portal, timelines, the
    watcher, reminders and escalations, and read-only. Orthogonal to status —
    unarchive clears them and the project is exactly where it was.

Lock safety (prod 2026-10-26: initiatives < 50 rows): every statement runs with
lock_timeout 3s + retries in an autocommit block.

Revision ID: 101
Revises: 100
"""
import time

from alembic import op

revision = "101"
down_revision = "100"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

STATUSES = ("draft", "kickoff", "inventory", "inventory_review", "correction", "planning",
            "executing", "paused", "done", "cancelled", "archived")
OLD_STATUSES = tuple(s for s in STATUSES if s != "cancelled")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


ALTERS = (
    "ALTER TABLE initiatives "
    "ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ, "
    "ADD COLUMN IF NOT EXISTS archived_by TEXT",
)
CHECK_UP = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(STATUSES)}))"
)
CHECK_DOWN = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(OLD_STATUSES)}))"
)
# every 'archived' row so far was written by /project cancel
LEGACY_CANCELLED = "UPDATE initiatives SET status = 'cancelled' WHERE status = 'archived'"
DOWN_CANCELLED = "UPDATE initiatives SET status = 'archived' WHERE status = 'cancelled'"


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
            print(f"[101] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for ddl in ALTERS:
            _retry(ddl)
        _retry(CHECK_UP)
        _retry(LEGACY_CANCELLED)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(DOWN_CANCELLED)
        _retry(CHECK_DOWN)
        _retry("ALTER TABLE initiatives DROP COLUMN IF EXISTS archived_by, "
               "DROP COLUMN IF EXISTS archived_at")
        _exec("RESET lock_timeout")
