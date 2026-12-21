"""098_initiative_repos_role — Projects: read-only CONTEXT repos (additive).

Kickoff quality fix 2026-10-26: a project links its CHANGE TARGETS (the repos
the work happens in) and may also link read-only CONTEXT repos — systems the
kickoff and the inventory read for grounding (routes / APIs, design system,
tenant keys) but that are never change targets (e.g. "Acme Main App" and
"Acme AI Project" for a funnels project built in FunnelsBack/Funnels
Front).

  * initiative_repos.role TEXT NOT NULL DEFAULT 'target'  ('target' | 'context')

Lock safety: initiative_repos is a cold, tiny table (a few rows per project).
ADD COLUMN with a constant default is metadata-only on PG >= 11; the CHECK is
added NOT VALID then validated (SHARE UPDATE EXCLUSIVE); lock_timeout 3s +
retries in an autocommit block.

Revision ID: 098
Revises: 097
"""
import time

from alembic import op

revision = "098"
down_revision = "097"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
ROLES = ("target", "context")

ALTERS = (
    "ALTER TABLE initiative_repos ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'target'",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = "
    "'initiative_repos_role_valid') THEN ALTER TABLE initiative_repos ADD CONSTRAINT "
    "initiative_repos_role_valid CHECK (role IN ('target', 'context')) NOT VALID; END IF; "
    "END $$",
    "ALTER TABLE initiative_repos VALIDATE CONSTRAINT initiative_repos_role_valid",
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
            print(f"[098] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for ddl in ALTERS:
            _retry(ddl)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DELETE FROM initiative_repos WHERE role = 'context'")
        _retry("ALTER TABLE initiative_repos DROP CONSTRAINT IF EXISTS initiative_repos_role_valid")
        _retry("ALTER TABLE initiative_repos DROP COLUMN IF EXISTS role")
        _exec("RESET lock_timeout")
