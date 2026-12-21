"""088_durable_queue — durable agent job queue + active-session guard (week 3)

Items 6/8/9 of MONTH1-PLAN (design: Squadcode-review/WEEK3-QUEUE-DESIGN.md).

* jobs: ADD COLUMN IF NOT EXISTS lease / idempotency / retry / checkpoint
  columns (one ALTER, metadata-only, lock_timeout 3s + retries — never a long
  lock). Agent jobs are `queue='agent'`; legacy rows stay queue IS NULL.
* jobs partial indexes, CREATE INDEX CONCURRENTLY (autocommit block).
* system_locks: CREATE IF NOT EXISTS (the git push lock lives there).
* v2_sessions: UNIQUE (tenant_id, phone) over ACTIVE non-clar_ sessions,
  CONCURRENTLY, built ONLY when no active duplicates exist (else skipped and
  logged — never fails the deploy). An INVALID leftover of an interrupted
  build is dropped CONCURRENTLY first.

Everything is backward compatible: old code ignores the new columns/statuses.
Inlined copy of job_queue/durable_schema.py (a unit test pins equality).

Revision ID: 088
Revises: 087
"""
import time

from alembic import op

revision = "088"
down_revision = "087"
branch_labels = None
depends_on = None

JOBS_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS jobs ("
    "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL, "
    "project_id TEXT, repo_name TEXT, job_type TEXT NOT NULL, "
    "status TEXT DEFAULT 'pending', progress INTEGER DEFAULT 0, "
    "message TEXT DEFAULT '', error TEXT, metadata JSONB DEFAULT '{}', "
    "created_at TIMESTAMPTZ DEFAULT NOW(), started_at TIMESTAMPTZ, "
    "completed_at TIMESTAMPTZ)"
)
JOBS_ALTER_DDL = (
    "ALTER TABLE jobs "
    "ADD COLUMN IF NOT EXISTS queue TEXT, "
    "ADD COLUMN IF NOT EXISTS idempotency_key TEXT, "
    "ADD COLUMN IF NOT EXISTS payload JSONB, "
    "ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0, "
    "ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 5, "
    "ADD COLUMN IF NOT EXISTS run_after TIMESTAMPTZ, "
    "ADD COLUMN IF NOT EXISTS lease_owner TEXT, "
    "ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ, "
    "ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ, "
    "ADD COLUMN IF NOT EXISTS checkpoint JSONB, "
    "ADD COLUMN IF NOT EXISTS mode TEXT, "
    "ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ"
)
SYSTEM_LOCKS_DDL = (
    "CREATE TABLE IF NOT EXISTS system_locks ("
    "name TEXT PRIMARY KEY, holder TEXT NOT NULL, "
    "acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "renewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
)
JOBS_INDEXES = (
    ("ux_jobs_agent_idem",
     "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_jobs_agent_idem "
     "ON jobs (idempotency_key) WHERE queue = 'agent'"),
    ("ix_jobs_agent_ready",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jobs_agent_ready "
     "ON jobs (run_after) WHERE queue = 'agent' AND status = 'queued'"),
    ("ix_jobs_agent_lease",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jobs_agent_lease "
     "ON jobs (lease_expires_at) WHERE queue = 'agent' AND status = 'leased'"),
)
SESSION_TERMINAL_SQL = "('completed', 'expired', 'failed', 'cancelled', 'closed')"
SESSION_UNIQUE_INDEX = "ux_v2_sessions_active_tenant_phone"
SESSION_UNIQUE_DDL = (
    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {SESSION_UNIQUE_INDEX} "
    f"ON v2_sessions (tenant_id, phone) "
    f"WHERE state NOT IN {SESSION_TERMINAL_SQL} AND left(id, 5) <> 'clar_'"
)
SESSION_DUPES_SQL = (
    "SELECT tenant_id, phone, COUNT(*) AS n FROM v2_sessions "
    f"WHERE state NOT IN {SESSION_TERMINAL_SQL} AND left(id, 5) <> 'clar_' "
    "GROUP BY tenant_id, phone HAVING COUNT(*) > 1"
)

_LOCK_TIMEOUT = "3s"
# A CONCURRENTLY build waits for older transactions; cap it so a stuck
# long-running transaction can't hang the predeploy hook forever.
_CIC_STATEMENT_TIMEOUT = "180s"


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
            print(f"[088] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _drop_if_invalid(name: str) -> None:
    row = _exec(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        f"WHERE c.relname = '{name}'"
    ).fetchone()
    if row is not None and not row[0]:
        print(f"[088] dropping INVALID leftover index {name}", flush=True)
        _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(JOBS_TABLE_DDL)
        _retry(SYSTEM_LOCKS_DDL)
        _retry(JOBS_ALTER_DDL)
        _exec(f"SET statement_timeout = '{_CIC_STATEMENT_TIMEOUT}'")
        for name, ddl in JOBS_INDEXES:
            _drop_if_invalid(name)
            _exec(ddl)
        # ── item 9: active-session unique guard (skip, never fail, on dupes)
        _drop_if_invalid(SESSION_UNIQUE_INDEX)
        dupes = _exec(SESSION_DUPES_SQL).fetchall()
        if dupes:
            print(f"[088] SKIP {SESSION_UNIQUE_INDEX}: {len(dupes)} (tenant, phone) "
                  f"group(s) already hold >1 active session — resolve, then "
                  f"re-run the DDL from job_queue/durable_schema.py", flush=True)
        else:
            try:
                _exec(SESSION_UNIQUE_DDL)
            except Exception as e:  # a racing duplicate / timeout: don't fail deploy
                print(f"[088] {SESSION_UNIQUE_INDEX} build failed, skipped: "
                      f"{str(e)[:200]}", flush=True)
                _drop_if_invalid(SESSION_UNIQUE_INDEX)
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {SESSION_UNIQUE_INDEX}")
        for name, _ddl in JOBS_INDEXES:
            _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(
            "ALTER TABLE jobs "
            "DROP COLUMN IF EXISTS queue, DROP COLUMN IF EXISTS idempotency_key, "
            "DROP COLUMN IF EXISTS payload, DROP COLUMN IF EXISTS attempts, "
            "DROP COLUMN IF EXISTS max_attempts, DROP COLUMN IF EXISTS run_after, "
            "DROP COLUMN IF EXISTS lease_owner, DROP COLUMN IF EXISTS lease_expires_at, "
            "DROP COLUMN IF EXISTS heartbeat_at, DROP COLUMN IF EXISTS checkpoint, "
            "DROP COLUMN IF EXISTS mode, DROP COLUMN IF EXISTS updated_at"
        )
        _exec("RESET lock_timeout")
