"""108_project_discovery — initiatives.status gains 'discovery' (2026-10-31)

Owner (Alex, 2026-10-31): a big / ambiguous project goes through a DISCOVERY
stage (initiatives/discovery.py) between the approved project sheet and the
architecture / plan. The project's status is 'discovery' meanwhile (the plan
draft, the plan approval and every step claim refuse it — gates.draft_plan,
gates.approve, gate_guard.CLAIM_BLOCKED_SQL).

Additive: only the CHECK constraint changes (a metadata-only swap on a table of
< 100 rows), lock_timeout 3s + retries in an autocommit block. The Discovery
state itself lives in initiatives.charter_json.discovery (no new column), the
brief approval in decision_log (existing columns).

Downgrade: a project still in 'discovery' takes the path it would have taken
without it (continuation → inventory, new → planning), then the old CHECK is
restored. Reversible both ways.

Revision ID: 108
Revises: 107
"""
import time

from alembic import op

revision = "108"
down_revision = "107"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

OLD_STATUSES = ("draft", "kickoff", "inventory", "inventory_review", "correction", "planning",
                "executing", "paused", "done", "cancelled", "archived")
STATUSES = OLD_STATUSES + ("discovery",)


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


CHECK_UP = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(STATUSES)}))"
)
CHECK_DOWN = (
    "ALTER TABLE initiatives DROP CONSTRAINT IF EXISTS initiatives_status_check, "
    f"ADD CONSTRAINT initiatives_status_check CHECK (status IN ({_in(OLD_STATUSES)}))"
)
DOWN_MOVE = ("UPDATE initiatives SET status = CASE WHEN kind = 'continuation' THEN 'inventory' "
             "ELSE 'planning' END WHERE status = 'discovery'")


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
            print(f"[108] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(CHECK_UP)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(DOWN_MOVE)
        _retry(CHECK_DOWN)
        _exec("RESET lock_timeout")
