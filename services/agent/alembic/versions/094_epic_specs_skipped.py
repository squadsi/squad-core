"""094_epic_specs_skipped — epic_specs.status gains 'skipped', additive.

Sandbox run 2026-10-25: a project step the decision-maker dropped ('skip' —
e.g. a sibling step already did the work) was recorded as 'merged' although
no PR exists. 'skipped' keeps the record honest: it counts as DONE for the
goal and for dependents (initiatives/execution.DONE), and the status card /
timeline shows it as skipped.

The new CHECK is a strict superset of the old one (080). It is added
NOT VALID (no scan under the ACCESS EXCLUSIVE lock) and validated in a
separate statement (SHARE UPDATE EXCLUSIVE — reads/writes keep flowing).
epic_specs is a small, cold table (tens of rows in prod). Every statement
runs under lock_timeout 3s with retries in an autocommit block.

Revision ID: 094
Revises: 093
"""
import time

from alembic import op

revision = "094"
down_revision = "093"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
OLD_STATUSES = ("planned", "dispatched", "executing", "pr_open", "merged",
                "partial_success", "failed", "blocked")
STATUSES = OLD_STATUSES + ("skipped",)


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


STATUS_CHECK_UP = (
    "ALTER TABLE epic_specs DROP CONSTRAINT IF EXISTS epic_specs_status_check, "
    f"ADD CONSTRAINT epic_specs_status_check CHECK (status IN ({_in(STATUSES)})) NOT VALID"
)
VALIDATE = "ALTER TABLE epic_specs VALIDATE CONSTRAINT epic_specs_status_check"
STATUS_CHECK_DOWN = (
    "ALTER TABLE epic_specs DROP CONSTRAINT IF EXISTS epic_specs_status_check, "
    f"ADD CONSTRAINT epic_specs_status_check CHECK (status IN ({_in(OLD_STATUSES)})) NOT VALID"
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
            print(f"[094] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(STATUS_CHECK_UP)
        _retry(VALIDATE)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("UPDATE epic_specs SET status = 'merged' WHERE status = 'skipped'")
        _retry(STATUS_CHECK_DOWN)
        _retry(VALIDATE)
        _exec("RESET lock_timeout")
