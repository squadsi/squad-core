"""job_queue/durable_schema.py — single source of truth for the week-3 DDL.

alembic 088_durable_queue inlines the SAME statements (frozen copy); a unit
test pins that they stay equal. Kept import-light (no db import) so the
migration test and the ops tooling can read it anywhere.
"""
from __future__ import annotations

# Legacy background.jobs table (created at runtime by init_jobs_table, never
# by alembic) — CREATE IF NOT EXISTS so 088 works on a fresh database too.
JOBS_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS jobs ("
    "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL, "
    "project_id TEXT, repo_name TEXT, job_type TEXT NOT NULL, "
    "status TEXT DEFAULT 'pending', progress INTEGER DEFAULT 0, "
    "message TEXT DEFAULT '', error TEXT, metadata JSONB DEFAULT '{}', "
    "created_at TIMESTAMPTZ DEFAULT NOW(), started_at TIMESTAMPTZ, "
    "completed_at TIMESTAMPTZ)"
)

# One ALTER (one short ACCESS EXCLUSIVE acquisition, metadata-only in PG11+:
# nullable / constant defaults never rewrite the table). Run under lock_timeout.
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

# (name, CREATE … CONCURRENTLY statement). Partial on queue='agent' so the
# legacy rows are never indexed/constrained.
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

# Item 9 (audit B6): at most ONE active non-clarification session per
# (tenant, phone). clar_ sessions legitimately coexist with a live session
# (prod 2026-10-21: 111 historical overlaps) so they are excluded. The
# predicate MUST match db.create_v2_session's active filter.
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
