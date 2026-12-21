"""093_projects_execution — Projects Phase 3 (milestone execution), additive.

PROJECTS-REQUIREMENTS.md R2.1-R2.6, R3.4, R3.5, R6.2, R6.4, R6.5, R7.1.
Feature = epics, Milestone = epic_phases, planned spec = epic_specs (Phase 0
already added epics.initiative_id, epic_phases.outcome/checkin_state/
checkin_at, epic_specs.detail_level, specs.initiative_id/feature_id/
milestone_id). This migration only adds what is still missing:

  * epics.source_kind CHECK gains 'initiative' (a feature drafted by the
    project plan, not a Drive/PRD brief). The new CHECK is a superset of the
    old one. epics has 0 rows in prod (2026-10-25) → the re-validation scan
    is instant.
  * epics.initiator_user_id (NULLABLE) — the first-class initiator of a
    project feature: the RACI A of plan_approval (re-resolved on every tick).
    Replaces the synthetic "founder phone" (epics.created_by was used as a
    WhatsApp number) for every human touchpoint of an initiative epic.

Lock safety: epics is an empty, cold table; every statement runs under
lock_timeout 3s with retries in an autocommit block. No hot table changes.
Everything stays (default off).

Revision ID: 093
Revises: 092
"""
import time

from alembic import op

revision = "093"
down_revision = "092"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
OLD_SOURCE_KINDS = ("drive", "prd", "upload")
SOURCE_KINDS = OLD_SOURCE_KINDS + ("initiative",)


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


SOURCE_CHECK_UP = (
    "ALTER TABLE epics DROP CONSTRAINT IF EXISTS epics_source_kind_check, "
    f"ADD CONSTRAINT epics_source_kind_check CHECK (source_kind IN ({_in(SOURCE_KINDS)}))"
)
SOURCE_CHECK_DOWN = (
    "ALTER TABLE epics DROP CONSTRAINT IF EXISTS epics_source_kind_check, "
    f"ADD CONSTRAINT epics_source_kind_check CHECK (source_kind IN ({_in(OLD_SOURCE_KINDS)}))"
)
ALTERS = (
    ("epics", "ALTER TABLE epics ADD COLUMN IF NOT EXISTS initiator_user_id TEXT"),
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
            print(f"[093] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _table, ddl in ALTERS:
            _retry(ddl)
        _retry(SOURCE_CHECK_UP)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DELETE FROM epics WHERE source_kind = 'initiative'")
        _retry(SOURCE_CHECK_DOWN)
        _retry("ALTER TABLE epics DROP COLUMN IF EXISTS initiator_user_id")
        _exec("RESET lock_timeout")
