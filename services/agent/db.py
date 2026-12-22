"""
db.py — PostgreSQL database layer for Squad SaaS

Replaces JSON file storage with proper multi-tenant PostgreSQL.
All entities are tenant-isolated.
Uses connection pooling for performance.
"""

import json
import os
import threading  # bug #90: lock for pool init
import time as _mod_time  # bug #92: top-level instead of per-call import
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from dotenv import load_dotenv
from psycopg2 import errors as _pg_errors
from psycopg2 import pool
from psycopg2.extras import Json

import db_rls as _rls  # RLS milestone 1 (DB-RLS-PLAN): tenant scope, ops cursor, shadow — all flags default off
from security.secret_redactor import redact_fields as _redact_fields  # 2026-10-26 secret redaction

# Load environment
load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "")
get_ops_cursor = _rls.get_ops_cursor  # cross-tenant path (crons / super-admin), allow-listed callers only

# Connection pool - reuse connections instead of creating new ones each request
_pool: pool.ThreadedConnectionPool = None
_pool_lock = threading.Lock()

# Simple in-memory cache for read-heavy data (TTL: 5 seconds).
#
# Bug #41: this cache is process-local. Worker A writes project X; Worker
# B's cache still serves the stale row for up to CACHE_TTL_SECONDS. For
# now we keep the cache (it's a 5s window) and document the stale-read
# risk. Real fix is Redis pub/sub invalidation — tracked separately.
_cache: dict = {}
_cache_ttl: dict = {}
CACHE_TTL_SECONDS = int(os.getenv("DB_CACHE_TTL_SECONDS", "5"))
_CACHE_MAX_ENTRIES = int(os.getenv("DB_CACHE_MAX_ENTRIES", "10000"))


def _cache_get(key: str) -> Optional[Any]:
    """Get from cache if not expired."""
    if key in _cache:
        if _mod_time.time() < _cache_ttl.get(key, 0):
            return _cache[key]
        # Expired — drop both maps in lockstep.
        _cache.pop(key, None)
        _cache_ttl.pop(key, None)
    return None


def _cache_set(key: str, value: Any):
    """Set cache with TTL. Bug #51 spirit: bound the cache to prevent
    unbounded memory growth. We evict the oldest expired entries first;
    if all entries are still fresh, we drop the oldest 10% by TTL."""
    if len(_cache) >= _CACHE_MAX_ENTRIES:
        now = _mod_time.time()
        # First pass: drop everything already expired.
        for k, exp in list(_cache_ttl.items()):
            if exp <= now:
                _cache.pop(k, None)
                _cache_ttl.pop(k, None)
        # Still over the limit? Evict 10% by oldest expiry.
        if len(_cache) >= _CACHE_MAX_ENTRIES:
            sorted_keys = sorted(_cache_ttl.items(), key=lambda kv: kv[1])
            to_evict = max(1, _CACHE_MAX_ENTRIES // 10)
            for k, _ in sorted_keys[:to_evict]:
                _cache.pop(k, None)
                _cache_ttl.pop(k, None)
    _cache[key] = value
    _cache_ttl[key] = _mod_time.time() + CACHE_TTL_SECONDS


def _cache_invalidate(prefix: str = None):
    """Invalidate cache entries matching prefix. Bug #40: still O(N) but
    with the bounded cache (#51) the worst case is now bounded too."""
    if prefix:
        keys_to_delete = [k for k in _cache if k.startswith(prefix)]
        for k in keys_to_delete:
            _cache.pop(k, None)
            _cache_ttl.pop(k, None)
    else:
        _cache.clear()
        _cache_ttl.clear()


def _get_pool() -> pool.ThreadedConnectionPool:
    """Get or create the connection pool. Sizes tuned via env vars.

    Bug #16: default raised 20 → 50 to accommodate ARQ workers (5) +
    recovery sweep + feedback sweep + push replayer + merge reconciler
    + 3 uvicorn workers under load. Operators should size DB to match.

    Bug #90: thread-safe lazy init (was racy double-init under threading).
    """
    global _pool
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL not set - PostgreSQL required for SaaS")
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            _pool = pool.ThreadedConnectionPool(
                minconn=int(os.getenv("DB_POOL_MIN", "2")),
                maxconn=int(os.getenv("DB_POOL_MAX", "50")),
                dsn=DATABASE_URL,
                cursor_factory=_rls.ShadowCursor,  # RealDictCursor subclass; inert unless rls shadow is on
                connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "10")),
            )
    return _pool


def get_connection():
    """Get a connection from the pool."""
    return _get_pool().getconn()


def return_connection(conn):
    """Return a connection to the pool."""
    _get_pool().putconn(conn)


def _get_live_connection():
    """Get a connection from the pool, discarding dead ones."""
    for _attempt in range(3):
        conn = get_connection()
        if conn.closed:
            try:
                _get_pool().putconn(conn, close=True)
            except Exception:
                pass
            continue
        # Ping: try a trivial query to verify the connection is alive
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.close()
            conn.rollback()  # clean up the ping
            return conn
        except Exception:
            try:
                _get_pool().putconn(conn, close=True)
            except Exception:
                pass
            continue
    # All attempts failed — force reset the pool
    global _pool
    try:
        _pool.closeall()
    except Exception:
        pass
    _pool = None
    return get_connection()


@contextmanager
def get_cursor():
    """Context manager for database operations. Auto-recovers dead connections."""
    conn = _get_live_connection()
    cur = None
    try:
        cur = conn.cursor()
        _rls.apply_scope(cur)  # rls-tenant-context on + scope set → SET LOCAL squadcode.tenant_id
        yield cur
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        try:
            if not conn.closed:
                return_connection(conn)
            else:
                _get_pool().putconn(conn, close=True)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────
# Thin SQL helpers — sugar over get_cursor()
#
# These are the three calls every module ends up writing by hand:
#  * execute(sql, params)           → returns rowcount
#  * fetch_one(sql, params)         → one dict or None
#  * fetch_all(sql, params)         → list[dict]
#
# RETURNING clauses work transparently with all three (use fetch_one /
# fetch_all to read back the inserted/updated rows). RealDictCursor
# is configured globally so rows are dict-like by default.
#
# Why module-level: cost/meter.py, v2/core/storage.py, v2/revisions.py,
# v2/orchestration/auto_approve.py, and api/admin_logs.py all want
# this shape. Repeating the with-cursor block in every module hides
# the actual SQL behind boilerplate.
# ─────────────────────────────────────────────────────────────────────


def execute(sql: str, params: tuple = None) -> int:
    """Run a SQL statement that doesn't return rows. Returns rowcount.

    Use for INSERT / UPDATE / DELETE / DDL when you don't care about
    the result. For INSERT with RETURNING, use fetch_one/fetch_all
    instead.
    """
    with get_cursor() as cur:
        cur.execute(sql, params or ())
        return cur.rowcount


def fetch_one(sql: str, params: tuple = None) -> Optional[dict]:
    """Run a SELECT (or INSERT … RETURNING) and return the first row
    as a plain dict, or None if no rows."""
    with get_cursor() as cur:
        cur.execute(sql, params or ())
        row = cur.fetchone()
        return dict(row) if row else None


def fetch_all(sql: str, params: tuple = None) -> list[dict]:
    """Run a SELECT (or RETURNING) and return all rows as list[dict]."""
    with get_cursor() as cur:
        cur.execute(sql, params or ())
        return [dict(r) for r in cur.fetchall()]


_INIT_SCHEMA_ADVISORY_LOCK = 91237019650420


def init_schema():
    """Initialize all database tables.

    ── 2026-06-02 deadlock fix ──
    Prod runs uvicorn with `--workers 3` per container × 3 EB instances
    = up to 9 worker processes that all race to call init_schema()
    during their lifespan startup. Each issues parallel
    CREATE/ALTER/CREATE INDEX statements that need AccessExclusiveLock
    on the same tables, in different orders — Postgres reliably picks
    one as the deadlock victim and emits:
        deadlock detected
        Process X waits for AccessExclusiveLock on relation 127687
        blocked by process Y; Process Y waits for AccessExclusiveLock
        on relation 16453, blocked by process X
        startup.init_schema_failed
    Observed on every deploy (2026-06-02). The losing worker logs the
    error loud then "continues" with a possibly-partial schema — only
    the winning worker actually finalized it.

    Fix: take a dedicated connection (NOT from the pool's normal
    rotation), grab `pg_advisory_lock` on the bigint key
    `_INIT_SCHEMA_ADVISORY_LOCK`, do all the DDL work via the existing
    `with get_cursor()` blocks (each of which gets its own pooled
    connection — the lock only serializes WHO enters this critical
    section), then release the lock and return the dedicated
    connection. Other workers block on `pg_advisory_lock` until the
    holder releases; their pass is then a fast no-op because every
    `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`
    finds the schema already in place.

    Lock key `91237019650420` is an arbitrary bigint reserved for this
    function — Postgres advisory locks are global to the database and
    cost nothing when uncontended.
    """
    # Acquire a dedicated connection for the advisory lock. We do NOT
    # use the `with get_cursor()` contextmanager because that returns
    # the connection to the pool at __exit__ — releasing the session
    # and the advisory lock with it. Instead, hold this connection
    # manually for the duration of init_schema's DDL.
    if not _rls.init_schema_allowed():  # non-owner login (sq_app/sq_ops): DDL belongs to the owner
        return
    _lock_conn = get_connection()
    try:
        with _lock_conn.cursor() as _lock_cur:
            _lock_cur.execute(
                "SELECT pg_advisory_lock(%s)", (_INIT_SCHEMA_ADVISORY_LOCK,),
            )
        _lock_conn.commit()  # release the implicit transaction; keep the session lock
        try:
            _run_init_schema_locked()
        finally:  # W1: auth needs sessions.token_hash even if the body above raised (mirrors alembic 085)
            from security.session_tokens import ensure_session_token_schema
            from security.v2_tenant_scope import ensure_v2_session_tenant_index
            ensure_session_token_schema()  # W1: alembic 085
            ensure_v2_session_tenant_index()  # W1: mirrors alembic 086
    finally:
        # Release the advisory lock + return the connection to the pool.
        try:
            with _lock_conn.cursor() as _lock_cur:
                _lock_cur.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    (_INIT_SCHEMA_ADVISORY_LOCK,),
                )
            _lock_conn.commit()
        except Exception:
            pass
        try:
            return_connection(_lock_conn)
        except Exception:
            pass


def _run_init_schema_locked():
    """The actual schema-init DDL body. Callers MUST hold the
    `_INIT_SCHEMA_ADVISORY_LOCK` advisory lock — this function does NOT
    serialize itself. See `init_schema()` for the locking wrapper."""
    with get_cursor() as cur:
        cur.execute("""
        -- Tenants (organizations/companies)
        CREATE TABLE IF NOT EXISTS tenants (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            plan TEXT DEFAULT 'free',
            owner_id TEXT,
            owner_email TEXT,
            owner_phone TEXT,
            status TEXT DEFAULT 'active',
            settings JSONB DEFAULT '{}',
            github_token TEXT,
            github_app JSONB,
            github_connected BOOLEAN DEFAULT FALSE,
            channel_connected BOOLEAN DEFAULT FALSE,
            primary_channel TEXT,
            integrations TEXT[] DEFAULT '{}',
            onboarding_step INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            completed_at TIMESTAMPTZ
        );

        -- Users
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            phone TEXT,
            email TEXT,
            name TEXT,
            role TEXT DEFAULT 'developer',
            status TEXT DEFAULT 'active',
            preferences JSONB DEFAULT '{}',
            wa_lid TEXT,
            lang TEXT DEFAULT 'en',
            google_id TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_users_phone ON users(phone);
        CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
        CREATE INDEX IF NOT EXISTS idx_users_wa_lid ON users(wa_lid);
        -- 2026-05-11: enforce one Slack workspace per tenant. Without
        -- this, two tenants could claim the same slack_team_id and
        -- slack_events._get_tenant_by_team would route non-deterministically
        -- to whichever Postgres returned first (silently always the
        -- older one). Partial index excludes NULLs so unconnected
        -- tenants can coexist freely. Mirrors alembic 038.
        CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_slack_team_id
            ON tenants (slack_team_id) WHERE slack_team_id IS NOT NULL;

        -- Workspaces (within a tenant)
        CREATE TABLE IF NOT EXISTS workspaces (
            id TEXT PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            settings JSONB DEFAULT '{}',
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_workspaces_tenant ON workspaces(tenant_id);

        -- Projects
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            workspace_id TEXT REFERENCES workspaces(id) ON DELETE SET NULL,
            name TEXT NOT NULL,
            repos JSONB DEFAULT '{}',
            allowed_tools TEXT[] DEFAULT '{}',
            requires_approval TEXT[] DEFAULT '{}',
            default_branch TEXT DEFAULT 'main',
            domain_urls TEXT[] DEFAULT '{}',
            settings JSONB DEFAULT '{}',
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_projects_tenant ON projects(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_projects_workspace ON projects(workspace_id);

        -- Memberships (user <-> project access)
        CREATE TABLE IF NOT EXISTS memberships (
            id SERIAL PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
            role TEXT DEFAULT 'developer',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(user_id, project_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memberships_user ON memberships(user_id);
        CREATE INDEX IF NOT EXISTS idx_memberships_project ON memberships(project_id);

        -- Sessions
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            token TEXT UNIQUE,  -- legacy raw token, always NULL (W1: token_hash, security/session_tokens.py)
            data JSONB DEFAULT '{}',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            expires_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token);
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

        -- Integrations (Jira, Linear, Slack, etc.)
        CREATE TABLE IF NOT EXISTS integrations (
            id SERIAL PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            type TEXT NOT NULL,  -- 'jira', 'linear', 'sentry'
            config JSONB DEFAULT '{}',
            status TEXT DEFAULT 'active',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(tenant_id, type)
        );
        -- NOTE: idx_integrations_tenant moved to migrations[] below — prod
        -- migrated `integrations` to a `platform/external_key` schema where
        -- `tenant_id` no longer exists. Defining the index here aborted the
        -- whole init_schema transaction and silently rolled back every
        -- subsequent CREATE TABLE (including model_pricing, the cost-panel
        -- columns on token_usage, and llm_decisions.spec_id).

        -- Tasks (agent work items)
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
            project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
            user_id TEXT,
            type TEXT,
            status TEXT DEFAULT 'pending',
            priority INTEGER DEFAULT 0,
            data JSONB DEFAULT '{}',
            result JSONB,
            error TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
        CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

        -- Audit log
        CREATE TABLE IF NOT EXISTS audit_log (
            id          SERIAL PRIMARY KEY,
            timestamp   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            tenant_id   TEXT,
            user_id     TEXT,
            project_id  TEXT DEFAULT '',
            actor       TEXT DEFAULT 'system',
            actor_name  TEXT DEFAULT '',
            action      TEXT NOT NULL,
            entity_type TEXT,
            entity_id   TEXT,
            target      TEXT DEFAULT '',
            details     JSONB DEFAULT '{}',
            data        JSONB DEFAULT '{}',
            channel     TEXT DEFAULT 'web',
            status      TEXT DEFAULT 'success',
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );
        -- audit_log indexes: each column may not exist on prod instances
        -- that predate the migration that added them. Guard every index
        -- that references a non-original column with an existence check.
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='audit_log' AND column_name='tenant_id') THEN
                CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_log(tenant_id);
            END IF;
        END $$;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='audit_log' AND column_name='created_at') THEN
                CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
            END IF;
        END $$;

        -- ═══════════════════════════════════════════════════════════════════
        -- Chat Sessions (WhatsApp/Telegram conversation state)
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS chat_sessions (
            phone TEXT PRIMARY KEY,
            project_id TEXT,
            history JSONB DEFAULT '[]',
            meta JSONB DEFAULT '{}',
            last_active TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_chat_sessions_project ON chat_sessions(project_id);

        -- ═══════════════════════════════════════════════════════════════════
        -- Identities (JID to canonical phone mapping for WhatsApp LID)
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS identities (
            jid TEXT PRIMARY KEY,
            canonical_phone TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_identities_phone ON identities(canonical_phone);

        -- ═══════════════════════════════════════════════════════════════════
        -- Knowledge Base: Fixes, Patterns, Hotspots
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS knowledge_fixes (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            repo TEXT DEFAULT '',
            file_path TEXT DEFAULT '',
            bug_type TEXT DEFAULT 'unknown',
            description TEXT DEFAULT '',
            root_cause TEXT DEFAULT '',
            solution TEXT DEFAULT '',
            lines_changed INTEGER DEFAULT 0,
            time_saved_min INTEGER DEFAULT 45,
            pr_url TEXT DEFAULT '',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            merged_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_knowledge_fixes_project ON knowledge_fixes(project_id);
        CREATE INDEX IF NOT EXISTS idx_knowledge_fixes_type ON knowledge_fixes(bug_type);

        CREATE TABLE IF NOT EXISTS knowledge_patterns (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            pattern_type TEXT NOT NULL,
            description TEXT NOT NULL,
            frequency INTEGER DEFAULT 1,
            last_seen TIMESTAMPTZ DEFAULT NOW(),
            example_pr TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_knowledge_patterns_project ON knowledge_patterns(project_id, pattern_type);

        CREATE TABLE IF NOT EXISTS knowledge_hotspots (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            file_path TEXT NOT NULL,
            fix_count INTEGER DEFAULT 1,
            last_fixed TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(project_id, repo, file_path)
        );
        CREATE INDEX IF NOT EXISTS idx_knowledge_hotspots_project ON knowledge_hotspots(project_id);

        -- ═══════════════════════════════════════════════════════════════════
        -- Quality Events and Session Tracking
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS quality_events (
            id SERIAL PRIMARY KEY,
            ts TIMESTAMPTZ DEFAULT NOW(),
            phone TEXT,
            project_id TEXT,
            event_type TEXT NOT NULL,
            data JSONB,
            score REAL,
            notes TEXT,
            session_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_quality_events_ts ON quality_events(ts);
        CREATE INDEX IF NOT EXISTS idx_quality_events_phone ON quality_events(phone);
        CREATE INDEX IF NOT EXISTS idx_quality_events_type ON quality_events(event_type);

        -- quality_sessions removed in migration 033 (Phase B v1, 2026-05-01).
        -- Was a sibling to quality_events that nothing wrote to or read.

        -- ═══════════════════════════════════════════════════════════════════
        -- Fix Memory (for context injection with full-text search)
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS fix_memory (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            issue_text TEXT NOT NULL,
            fix_summary TEXT NOT NULL,
            files_changed JSONB DEFAULT '[]',
            pr_url TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            search_vector TSVECTOR
        );
        CREATE INDEX IF NOT EXISTS idx_fix_memory_project ON fix_memory(project_id);
        CREATE INDEX IF NOT EXISTS idx_fix_memory_fts ON fix_memory USING GIN(search_vector);

        -- ═══════════════════════════════════════════════════════════════════
        -- Workspace Memory (learns from completed tasks)
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS workspace_memory (
            id SERIAL PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            project_id TEXT,
            project_name TEXT,
            session_id TEXT,
            task_summary TEXT NOT NULL,
            root_cause TEXT,
            solution TEXT NOT NULL,
            files_changed JSONB DEFAULT '[]',
            patterns_learned JSONB DEFAULT '[]',
            pr_url TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            search_vector TSVECTOR
        );
        CREATE INDEX IF NOT EXISTS idx_ws_memory_workspace ON workspace_memory(workspace_id);
        CREATE INDEX IF NOT EXISTS idx_ws_memory_tenant ON workspace_memory(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_ws_memory_fts ON workspace_memory USING GIN(search_vector);

        -- ═══════════════════════════════════════════════════════════════════
        -- Workspace/Project/Repo Status Tracking
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS workspace_status (
            workspace_id TEXT PRIMARY KEY,
            tenant_id TEXT,
            status TEXT DEFAULT 'pending',
            projects_total INTEGER DEFAULT 0,
            projects_indexed INTEGER DEFAULT 0,
            repos_total INTEGER DEFAULT 0,
            repos_indexed INTEGER DEFAULT 0,
            files_total INTEGER DEFAULT 0,
            context_claude TEXT DEFAULT 'missing',
            context_agents TEXT DEFAULT 'missing',
            context_skills TEXT DEFAULT 'missing',
            context_reasoning TEXT DEFAULT 'missing',
            last_indexed_at TIMESTAMPTZ,
            last_error TEXT,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS project_status (
            project_id TEXT PRIMARY KEY,
            workspace_id TEXT,
            tenant_id TEXT,
            status TEXT DEFAULT 'pending',
            repos_total INTEGER DEFAULT 0,
            repos_indexed INTEGER DEFAULT 0,
            files_total INTEGER DEFAULT 0,
            context_claude TEXT DEFAULT 'missing',
            context_readme TEXT DEFAULT 'missing',
            context_agents TEXT DEFAULT 'missing',
            last_indexed_at TIMESTAMPTZ,
            last_error TEXT,
            indexing_started_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_project_status_workspace ON project_status(workspace_id);

        CREATE TABLE IF NOT EXISTS repo_status (
            project_id TEXT,
            repo_name TEXT,
            full_repo TEXT,
            status TEXT DEFAULT 'pending',
            files_indexed INTEGER DEFAULT 0,
            indexing_started_at TIMESTAMPTZ,
            indexed_at TIMESTAMPTZ,
            error_message TEXT,
            progress_percent INTEGER DEFAULT 0,
            current_operation TEXT,
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (project_id, repo_name)
        );
        CREATE INDEX IF NOT EXISTS idx_repo_status_project ON repo_status(project_id);

        -- ═══════════════════════════════════════════════════════════════════
        -- Indexing: append-only event log
        -- See alembic 039_index_events.py for the why. Bootstrapped here
        -- so fresh installs / dev DBs don't need a separate migration run.
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS index_events (
            id          BIGSERIAL PRIMARY KEY,
            tenant_id   TEXT,
            project_id  TEXT NOT NULL,
            repo_name   TEXT,
            phase       TEXT NOT NULL,
            level       TEXT NOT NULL DEFAULT 'info',
            message     TEXT,
            details     JSONB,
            error       TEXT,
            ts          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        -- Defensive ALTERs for pre-041 databases (column may already exist).
        ALTER TABLE index_events ADD COLUMN IF NOT EXISTS tenant_id TEXT;
        CREATE INDEX IF NOT EXISTS ix_index_events_project_ts
            ON index_events (project_id, ts DESC);
        CREATE INDEX IF NOT EXISTS ix_index_events_repo_ts
            ON index_events (project_id, repo_name, ts DESC)
            WHERE repo_name IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_index_events_tenant_ts
            ON index_events (tenant_id, ts DESC);

        -- ═══════════════════════════════════════════════════════════════════
        -- Workflow: State Machine Tasks and Traces
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS workflow_tasks (
            task_id TEXT PRIMARY KEY,
            phone TEXT NOT NULL,
            project_id TEXT,
            workspace_id TEXT,
            repo_scope JSONB DEFAULT '[]',
            state TEXT NOT NULL DEFAULT 'intake',
            risk_level TEXT NOT NULL DEFAULT 'medium',
            task_type TEXT NOT NULL DEFAULT 'unknown',
            raw_request TEXT,
            normalized TEXT,
            data JSONB DEFAULT '{}',
            block_info JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_tasks_phone ON workflow_tasks(phone);
        CREATE INDEX IF NOT EXISTS idx_workflow_tasks_state ON workflow_tasks(state);

        CREATE TABLE IF NOT EXISTS workflow_traces (
            id SERIAL PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES workflow_tasks(task_id) ON DELETE CASCADE,
            timestamp TIMESTAMPTZ DEFAULT NOW(),
            from_state TEXT,
            to_state TEXT NOT NULL,
            actor TEXT DEFAULT 'system',
            action TEXT NOT NULL,
            reason TEXT,
            artifacts JSONB
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_traces_task ON workflow_traces(task_id);

        CREATE TABLE IF NOT EXISTS workflow_payloads (
            id SERIAL PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES workflow_tasks(task_id) ON DELETE CASCADE,
            state TEXT NOT NULL,
            payload JSONB NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_payloads_task ON workflow_payloads(task_id);

        -- ═══════════════════════════════════════════════════════════════════
        -- Background Task Queue
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS task_queue (
            id SERIAL PRIMARY KEY,
            task_type TEXT NOT NULL,
            payload JSONB NOT NULL,
            status TEXT DEFAULT 'pending',
            priority INTEGER DEFAULT 0,
            retries INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 3,
            error TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_task_queue_status ON task_queue(status, priority DESC);

        -- ═══════════════════════════════════════════════════════════════════
        -- V2 Sessions (stateful conversation sessions)
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS v2_sessions (
            id TEXT PRIMARY KEY,
            phone TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            workspace_id TEXT,
            project_id TEXT,
            state TEXT NOT NULL DEFAULT 'intake',
            task_id TEXT,
            messages JSONB DEFAULT '[]'::jsonb,
            context_summary TEXT DEFAULT '',
            project_detection JSONB DEFAULT '{}'::jsonb,
            channel TEXT DEFAULT 'web',
            chat_id TEXT DEFAULT '',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            completed_at TIMESTAMPTZ,
            -- expires_at: per founder rule (no auto-kill), no default TTL.
            -- Sessions live until the user (or a real terminal transition)
            -- closes them. Code that wants a TTL must set expires_at
            -- explicitly AND expire_stale_v2_sessions must be enabled
            -- by the auto-kill sweep. Default = NULL = forever.
            expires_at TIMESTAMPTZ,
            roi_data JSONB DEFAULT '{}'::jsonb
        );
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_phone ON v2_sessions(phone);
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_state ON v2_sessions(state);

        -- Migration 037 (2026-04-27): drop the 30-minute default expires_at.
        -- Founder rule: no auto-kill of tasks. The default was killing live
        -- sessions before the work finished. Strip it from the column AND
        -- NULL out any future-dated stamps on non-terminal rows so the next
        -- expire_stale sweep (if ever enabled) cannot reach them.
        DO $$ BEGIN
            ALTER TABLE v2_sessions ALTER COLUMN expires_at DROP DEFAULT;
            UPDATE v2_sessions
               SET expires_at = NULL
             WHERE expires_at IS NOT NULL
               AND state NOT IN ('completed','expired','failed','cancelled');
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Spec review fields (2026-08-11, founder standing directive): EVERY spec
        -- (any tenant) carries these for the founder+agent quality-review loop.
        -- Born NULL on create; set during review. ischecked = reviewed yet?,
        -- rate = 1-5 stars (5 = no change was needed), didimprove = did we ship
        -- an improvement off the back of it. Idempotent; prod adds them here
        -- (alembic 072 mirrors it for CI/test).
        DO $$ BEGIN
            ALTER TABLE specs ADD COLUMN IF NOT EXISTS ischecked BOOLEAN;
            ALTER TABLE specs ADD COLUMN IF NOT EXISTS rate SMALLINT;
            ALTER TABLE specs ADD COLUMN IF NOT EXISTS didimprove BOOLEAN;
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- specs.state CHECK relax: allow `completed_unverified` (2026-08-11
        -- line audit). The REPRODUCE+VERIFY gate downgrades an unproven bug
        -- fix to this honest terminal, but it was never a legal state — so the
        -- day the reproduce-verify gate applies, every gated spec's terminal
        -- write is REJECTED by specs_state_valid and the spec strands. Add it
        -- BEFORE the flip. Idempotent; alembic 079 mirrors it for CI/test.
        DO $$ BEGIN
            ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_state_valid;
            ALTER TABLE specs ADD CONSTRAINT specs_state_valid CHECK (state IN (
                'generating', 'generation_failed',
                'pending_approval', 'approved', 'revising',
                'rejected', 'executing',
                'completed', 'partial_success', 'failed',
                'cancelled', 'expired', 'no_changes_needed',
                'completed_unverified'
            ));
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Migration: add columns if they don't exist
        DO $$ BEGIN
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS roi_data JSONB DEFAULT '{}'::jsonb;
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS pinned_sha TEXT DEFAULT '';
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS reviewer_phone TEXT DEFAULT '';
            -- L-heavy / serial-chain / pipeline-stage ctx state lives here.
            -- Without this column, `_resolve_spec_id_for_pool` always returns
            -- empty and the workspace pool stays disabled → per-todo builds
            -- instead of one-build-per-project. Alembic 013 was supposed to
            -- add this; prod was stuck at 006 so it never ran.
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS data JSONB DEFAULT '{}'::jsonb;
            -- Migration 023: delivered_at tracks whether the user-facing
            -- message for the current interactive state has reached the
            -- user. NULL = not yet sent (recovery sweep replays on boot).
            -- Partial index below matches the exact query the recovery
            -- sweep runs, so the scan stays cheap regardless of table size.
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ;
            -- Migration 047 (2026-05-17): session-level dedup for
            -- _kickoff_todo_v2. Prevents two containers racing on the
            -- same (sid, idx) from both rendering their outcomes —
            -- the "✅ Done" + "hit a snag — retrying" pair the founder
            -- saw on the SCORM 5/5 incident. The heartbeat loop in
            -- v2/heartbeat.py bumps kickoff_locked_at every 30s for
            -- live holders; stale claims expire after 30 minutes.
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS kickoff_lock      TEXT;
            ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS kickoff_locked_at TIMESTAMPTZ;
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_kickoff_lock
            ON v2_sessions(kickoff_lock, kickoff_locked_at)
            WHERE kickoff_lock IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_undelivered
            ON v2_sessions(state, updated_at) WHERE delivered_at IS NULL;

        -- task_number: auto-incrementing task ID for user-facing references
        DO $$ BEGIN
            ALTER TABLE v2_sessions ADD COLUMN task_number SERIAL;
        EXCEPTION WHEN duplicate_column THEN NULL;
        END $$;

        -- Backfill: existing rows get sequential numbers based on creation order
        DO $$ BEGIN
            WITH numbered AS (
                SELECT id, ROW_NUMBER() OVER (ORDER BY created_at) as rn
                FROM v2_sessions WHERE task_number IS NULL OR task_number = 0
            )
            UPDATE v2_sessions SET task_number = numbered.rn
            FROM numbered WHERE v2_sessions.id = numbered.id;
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Performance index: most frequent query is get_active_session(phone)
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_phone_state ON v2_sessions(phone, state);

        -- ═══════════════════════════════════════════════════════════════
        -- Atlas Phase 1 (2026-05-13): resize embedding column 768 → 1024
        -- (the default SQ_EMBEDDINGS_DIM). Migration 036 sized it 768;
        -- the column was empty when this landed, so no data loss. In
        -- squad-core the size is configuration: alembic 115 +
        -- python -m tools.embeddings reindex (atlas/vector_schema.py).
        -- ═══════════════════════════════════════════════════════════════
        DO $$
        DECLARE
            cur_dim INT;
        BEGIN
            -- Find current dimension if pgvector is installed and the
            -- column exists. pgvector stores dim DIRECTLY in atttypmod
            -- (no -4 offset like varchar). Authoritative shape:
            -- format_type(atttypid, atttypmod) -> 'vector(N)'.
            SELECT atttypmod
              INTO cur_dim
              FROM pg_attribute a
              JOIN pg_class c   ON c.oid = a.attrelid
              JOIN pg_type t    ON t.oid = a.atttypid
             WHERE c.relname = 'project_atlas'
               AND a.attname = 'embedding'
               AND t.typname = 'vector';

            IF cur_dim IS NOT NULL AND cur_dim > 0 AND cur_dim <> __SQ_EMBED_DIM__ THEN
                -- Drop ivfflat index (built on the old dim) before resize.
                DROP INDEX IF EXISTS idx_atlas_embedding;
                ALTER TABLE project_atlas DROP COLUMN embedding;
                ALTER TABLE project_atlas ADD COLUMN embedding vector(__SQ_EMBED_DIM__);
                RAISE NOTICE 'atlas embedding column resized: % -> __SQ_EMBED_DIM__', cur_dim;
            END IF;
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- ═══════════════════════════════════════════════════════════════
        -- Phase 5A (2026-05-14): atlas v2 — LLM-generated descriptions +
        -- description embeddings (multi-vector) + topic clustering.
        --
        -- These additions are idempotent: ADD COLUMN IF NOT EXISTS guards
        -- every change. The LLM summary lives in `description`; its
        -- separate embedding (richer signal than the name-only one)
        -- lives in `description_embedding`. `topic_id` joins to
        -- `atlas_topics` to capture cluster membership.
        -- ═══════════════════════════════════════════════════════════════
        DO $$ BEGIN
            ALTER TABLE project_atlas
              ADD COLUMN IF NOT EXISTS description TEXT;
            ALTER TABLE project_atlas
              ADD COLUMN IF NOT EXISTS description_embedding vector(__SQ_EMBED_DIM__);
            ALTER TABLE project_atlas
              ADD COLUMN IF NOT EXISTS topic_id TEXT;
            ALTER TABLE project_atlas
              ADD COLUMN IF NOT EXISTS summary_generated_at TIMESTAMPTZ;
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Phase 5A: extend the kind CHECK constraint to allow new node
        -- kinds for workspace-level intelligence (Phase 5B narratives).
        -- The atlas_kind_valid constraint in migration 036 enumerated
        -- the original 10 kinds. We add 2: project_summary and
        -- workspace_summary. Existing rows are unaffected.
        DO $$ BEGIN
            ALTER TABLE project_atlas DROP CONSTRAINT IF EXISTS atlas_kind_valid;
            ALTER TABLE project_atlas ADD CONSTRAINT atlas_kind_valid
                CHECK (kind = ANY (ARRAY[
                    'file', 'function', 'class', 'endpoint',
                    'db_table', 'db_query', 'route', 'caller',
                    'env_var', 'config',
                    'project_summary', 'workspace_summary',
                    'topic', 'business_term'
                ]));
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Phase 5C: extend the link_type CHECK constraint to allow
        -- 'mentions' — used by business_term nodes to point at code
        -- artifacts they map to. ("renewal" mentions SubscriptionService
        -- + 3 endpoints + 1 db_table.)
        DO $$ BEGIN
            ALTER TABLE project_atlas_links DROP CONSTRAINT IF EXISTS atlas_link_type_valid;
            ALTER TABLE project_atlas_links ADD CONSTRAINT atlas_link_type_valid
                CHECK (link_type = ANY (ARRAY[
                    'endpoint_reads_table', 'endpoint_writes_table',
                    'shares_table', 'frontend_calls_endpoint',
                    'imports', 'calls', 'extends',
                    'mentions'
                ]));
        EXCEPTION WHEN OTHERS THEN NULL;
        END $$;

        -- Phase 5B: atlas_topics — one row per cluster discovered by
        -- HDBSCAN/k-means over node embeddings, with an LLM-generated
        -- human-readable label ("authentication", "billing", "reports").
        CREATE TABLE IF NOT EXISTS atlas_topics (
            id              TEXT PRIMARY KEY,
            tenant_id       TEXT NOT NULL,
            workspace_id    TEXT NOT NULL,
            label           TEXT NOT NULL,
            description     TEXT,
            member_count    INTEGER DEFAULT 0,
            centroid        vector(__SQ_EMBED_DIM__),
            top_node_ids    BIGINT[],
            created_at      TIMESTAMPTZ DEFAULT NOW(),
            updated_at      TIMESTAMPTZ DEFAULT NOW(),
            method          TEXT  -- 'hdbscan' / 'kmeans' / 'manual'
        );
        CREATE INDEX IF NOT EXISTS idx_atlas_topics_tenant
            ON atlas_topics(tenant_id, workspace_id);

        -- Phase 5B: RLS on atlas_topics — tenant isolation matches the
        -- rest of atlas. Reads use current_setting('squadcode.tenant_id').
        DO $$ BEGIN
            ALTER TABLE atlas_topics ENABLE ROW LEVEL SECURITY;
            CREATE POLICY atlas_topics_tenant_isolation
                ON atlas_topics
                FOR ALL
                USING (tenant_id = NULLIF(current_setting('squadcode.tenant_id', true), '')) WITH CHECK (tenant_id = NULLIF(current_setting('squadcode.tenant_id', true), ''));
        EXCEPTION WHEN duplicate_object THEN NULL;
                  WHEN OTHERS THEN NULL;
        END $$;
        """.replace("__SQ_EMBED_DIM__", str(__import__("atlas.vector_schema", fromlist=["_"]).configured_dim())))

        # ── Migrated from SQLite / JSON ────────────────────────────────
        cur.execute("""
        -- Approval queue (from approvals.db)
        CREATE TABLE IF NOT EXISTS approvals (
            id          TEXT PRIMARY KEY,
            requester   TEXT NOT NULL,
            project_id  TEXT NOT NULL,
            action      TEXT NOT NULL,
            description TEXT,
            payload     JSONB DEFAULT '{}',
            status      TEXT DEFAULT 'pending',
            approver    TEXT,
            result      JSONB,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            resolved_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_approvals_status    ON approvals(status);
        CREATE INDEX IF NOT EXISTS idx_approvals_requester ON approvals(requester, project_id);

        -- Agent task queue (from tasks.db)
        CREATE TABLE IF NOT EXISTS agent_tasks (
            id           TEXT PRIMARY KEY,
            phone        TEXT NOT NULL,
            project_id   TEXT NOT NULL,
            project_name TEXT,
            task_text    TEXT NOT NULL,
            lang         TEXT DEFAULT 'en',
            channel      TEXT DEFAULT 'web',
            chat_id      TEXT,
            status       TEXT DEFAULT 'pending',
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            started_at   TIMESTAMPTZ,
            finished_at  TIMESTAMPTZ,
            error        TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_phone  ON agent_tasks(phone);

        -- (audit_log indexes handled in migrations section below)

        -- Workflow state machine (from workflow.db)
        CREATE TABLE IF NOT EXISTS workflow_tasks (
            task_id      TEXT PRIMARY KEY,
            phone        TEXT NOT NULL,
            project_id   TEXT,
            repo_scope   JSONB DEFAULT '[]',
            state        TEXT NOT NULL DEFAULT 'intake',
            risk_level   TEXT NOT NULL DEFAULT 'medium',
            task_type    TEXT NOT NULL DEFAULT 'unknown',
            raw_request  TEXT,
            normalized   TEXT,
            data         JSONB DEFAULT '{}',
            block_info   JSONB,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS workflow_traces (
            id         SERIAL PRIMARY KEY,
            task_id    TEXT NOT NULL,
            timestamp  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            from_state TEXT,
            to_state   TEXT NOT NULL,
            actor      TEXT DEFAULT 'system',
            action     TEXT NOT NULL,
            reason     TEXT,
            artifacts  JSONB DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_tasks_phone  ON workflow_tasks(phone);
        CREATE INDEX IF NOT EXISTS idx_workflow_traces_task  ON workflow_traces(task_id);

        -- Webhook integrations (from integrations.json)
        CREATE TABLE IF NOT EXISTS integrations (
            platform     TEXT NOT NULL,
            external_key TEXT NOT NULL,
            project_id   TEXT NOT NULL,
            secret       TEXT DEFAULT '',
            extra        JSONB DEFAULT '{}',
            connected_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (platform, external_key)
        );

        -- Per-user settings (from user_settings.json)
        CREATE TABLE IF NOT EXISTS user_settings (
            phone          TEXT PRIMARY KEY,
            mode           TEXT DEFAULT 'autopilot',
            workspace_mode TEXT DEFAULT 'per_task',
            updated_at     TIMESTAMPTZ DEFAULT NOW()
        );

        -- Routing learned patterns (from routing_preferences.json)
        CREATE TABLE IF NOT EXISTS routing_preferences (
            phone      TEXT PRIMARY KEY,
            patterns   JSONB NOT NULL DEFAULT '[]',
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- Jira dedup (from jira_seen.db)
        CREATE TABLE IF NOT EXISTS jira_seen (
            ticket_id    TEXT PRIMARY KEY,
            project_id   TEXT,
            status       TEXT DEFAULT 'queued',
            first_seen   TIMESTAMPTZ DEFAULT NOW(),
            processed_at TIMESTAMPTZ
        );

        -- Agent telemetry (from telemetry.jsonl)
        CREATE TABLE IF NOT EXISTS telemetry (
            id                    SERIAL PRIMARY KEY,
            session_id            TEXT NOT NULL,
            phone                 TEXT DEFAULT '',
            task_type             TEXT DEFAULT 'unknown',
            project_id            TEXT DEFAULT '',
            mode                  TEXT DEFAULT 'autopilot',
            start_time            DOUBLE PRECISION,
            end_time              DOUBLE PRECISION,
            duration_seconds      DOUBLE PRECISION,
            tool_calls            INTEGER DEFAULT 0,
            evidence_count        INTEGER DEFAULT 0,
            evidence_quality      DOUBLE PRECISION DEFAULT 0,
            execution_blocked     BOOLEAN DEFAULT FALSE,
            block_reason          TEXT DEFAULT '',
            pr_created            BOOLEAN DEFAULT FALSE,
            pr_url                TEXT DEFAULT '',
            error                 TEXT DEFAULT '',
            hallucination_detected BOOLEAN DEFAULT FALSE,
            task_text             TEXT DEFAULT '',
            created_at            TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_telemetry_session ON telemetry(session_id);

        -- Tenant learner skills (from skills.json / tenant_learner.py)
        CREATE TABLE IF NOT EXISTS tenant_skills (
            tenant_id  TEXT NOT NULL,
            filename   TEXT NOT NULL,
            data       JSONB NOT NULL DEFAULT '{}',
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (tenant_id, filename)
        );

        -- Token usage tracking (from stats/tracker.py track_tokens())
        CREATE TABLE IF NOT EXISTS token_usage (
            id             SERIAL PRIMARY KEY,
            project_id     TEXT DEFAULT '',
            phone          TEXT DEFAULT '',
            request_id     TEXT DEFAULT '',
            model          TEXT DEFAULT '',
            input_tokens   INTEGER DEFAULT 0,
            output_tokens  INTEGER DEFAULT 0,
            total_tokens   INTEGER DEFAULT 0,
            cost_usd       DOUBLE PRECISION DEFAULT 0,
            rounds         INTEGER DEFAULT 0,
            created_at     TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_token_usage_project ON token_usage(project_id);
        CREATE INDEX IF NOT EXISTS idx_token_usage_created ON token_usage(created_at);

        -- Stats events (from stats/tracker.py track())
        CREATE TABLE IF NOT EXISTS stats_events (
            id                  SERIAL PRIMARY KEY,
            project_id          TEXT DEFAULT '',
            phone               TEXT DEFAULT '',
            event_type          TEXT NOT NULL,
            request_id          TEXT DEFAULT '',
            minutes_to_resolve  INTEGER DEFAULT 0,
            created_at          TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_stats_events_project ON stats_events(project_id);
        CREATE INDEX IF NOT EXISTS idx_stats_events_type    ON stats_events(event_type);
        CREATE INDEX IF NOT EXISTS idx_stats_events_created ON stats_events(created_at);

        -- Error telemetry (structured error tracking)
        CREATE TABLE IF NOT EXISTS error_log (
            id              SERIAL PRIMARY KEY,
            session_id      TEXT DEFAULT '',
            component       TEXT NOT NULL,
            error_type      TEXT NOT NULL,
            message         TEXT DEFAULT '',
            stack_trace     TEXT DEFAULT '',
            context         JSONB DEFAULT '{}',
            created_at      TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_error_log_component ON error_log(component);
        CREATE INDEX IF NOT EXISTS idx_error_log_type ON error_log(error_type);
        CREATE INDEX IF NOT EXISTS idx_error_log_created ON error_log(created_at);
        CREATE INDEX IF NOT EXISTS idx_error_log_session ON error_log(session_id);

        -- Live-log incident queue (Observability Integrations P0): a durable,
        -- deduped ledger of error CLASSES pulled from a project's connected logs.
        -- A super-admin/technician browses this and triggers a Squad fix; the
        -- fingerprint collapses recurring errors into one row (count/last_seen).
        CREATE TABLE IF NOT EXISTS log_incidents (
            id              SERIAL PRIMARY KEY,
            tenant_id       TEXT DEFAULT '',
            project_id      TEXT NOT NULL,
            fingerprint     TEXT NOT NULL,
            source          TEXT DEFAULT 'aws',
            title           TEXT DEFAULT '',
            sample          TEXT DEFAULT '',
            level           TEXT DEFAULT 'error',
            count           INTEGER DEFAULT 1,
            status          TEXT DEFAULT 'new',   -- new|queued|fixing|fixed|ignored|snoozed
            spec_id         TEXT DEFAULT '',
            pr_url          TEXT DEFAULT '',
            first_seen      TIMESTAMPTZ DEFAULT NOW(),
            last_seen       TIMESTAMPTZ DEFAULT NOW(),
            updated_at      TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE (tenant_id, project_id, fingerprint)
        );
        CREATE INDEX IF NOT EXISTS idx_log_incidents_tenant ON log_incidents(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_log_incidents_project ON log_incidents(project_id);
        CREATE INDEX IF NOT EXISTS idx_log_incidents_status ON log_incidents(status);
        CREATE INDEX IF NOT EXISTS idx_log_incidents_lastseen ON log_incidents(last_seen);

        -- Squad self-dev (Stage 2a′): per-cause dossier cooldown/dedup so the
        -- same failure cause isn't re-surfaced constantly. Global (no tenant).
        CREATE TABLE IF NOT EXISTS self_fix_state (
            cause             TEXT PRIMARY KEY,
            attempts          INTEGER DEFAULT 0,
            last_attempt      TIMESTAMPTZ,
            last_dossier_url  TEXT DEFAULT '',
            updated_at        TIMESTAMPTZ DEFAULT NOW()
        );

        -- Brain / routing decisions audit log.
        -- Every call to v2/brain.py::decide() writes one row here.
        -- Purpose: audit every routing choice, track cost per decision,
        -- debug misclassifications, measure confidence distribution,
        -- compare FlashX vs escalation tier. Pure telemetry — nothing
        -- in the request path reads from it.
        CREATE TABLE IF NOT EXISTS llm_decisions (
            id              BIGSERIAL PRIMARY KEY,
            session_id      TEXT DEFAULT '',
            phone           TEXT DEFAULT '',
            tenant_id       TEXT DEFAULT '',
            kind            TEXT NOT NULL,              -- 'brain' | 'gate1' | 'gate2' | 'gate3' | 'project_route' | 'multi_repo' | ...
            task_type       TEXT NOT NULL,              -- 'routing' | 'validation' | 'escalation'
            model           TEXT NOT NULL,              -- resolved model name (e.g. openai/glm-4.7-flashx)
            provider        TEXT DEFAULT '',            -- 'glm' | 'bedrock' | 'openai'
            prompt_preview  TEXT DEFAULT '',            -- first ~400 chars of prompt, for audit
            response_raw    TEXT DEFAULT '',            -- raw LLM response, truncated
            decision        JSONB DEFAULT '{}',         -- parsed JSON result
            confidence      REAL DEFAULT 0,             -- 0..1 from decision.confidence if present
            escalated       BOOLEAN DEFAULT FALSE,      -- TRUE if primary was retried on escalation tier
            input_tokens    INTEGER DEFAULT 0,
            output_tokens   INTEGER DEFAULT 0,
            cost_usd        NUMERIC(10, 7) DEFAULT 0,
            latency_ms      INTEGER DEFAULT 0,
            error           TEXT DEFAULT '',            -- set if the call failed
            created_at      TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_llm_decisions_session ON llm_decisions(session_id);
        CREATE INDEX IF NOT EXISTS idx_llm_decisions_phone   ON llm_decisions(phone);
        CREATE INDEX IF NOT EXISTS idx_llm_decisions_kind    ON llm_decisions(kind);
        CREATE INDEX IF NOT EXISTS idx_llm_decisions_created ON llm_decisions(created_at);

        -- Per-model pricing. Editable in the admin Costs panel so when
        -- vendors change rates we can update without a deploy. Cost
        -- computation joins this table at write time and caches the
        -- result on the row so historical figures don't shift when
        -- rates change.
        --
        -- PK is (provider_id, model_id) — same model id can be priced
        -- differently on different providers (e.g. deepseek-v4-flash
        -- on deepseek_direct vs deepseek.v3.2 on bedrock_mantle_*).
        -- The migration 053_llm_providers widens the PK on existing
        -- prod DBs; this CREATE-IF-NOT-EXISTS path is for fresh deploys.
        CREATE TABLE IF NOT EXISTS model_pricing (
            provider_id           TEXT NOT NULL DEFAULT 'bedrock_anthropic_classic',
            model_id              TEXT NOT NULL,
            provider              TEXT NOT NULL,
            input_per_1m_usd      NUMERIC(10, 6) NOT NULL,
            output_per_1m_usd     NUMERIC(10, 6) NOT NULL,
            cache_read_per_1m_usd NUMERIC(10, 6) DEFAULT 0,  -- prompt-cache reads
            -- Per-model cache-WRITE rate. NULL/0 → the cost math falls back
            -- to input × 1.25 (the Anthropic list surcharge), so every model
            -- keeps the old behavior unless a real rate is set here. Added
            -- 2026-07-09 because Sonnet 5's REAL Bedrock-Marketplace cache
            -- write ($2.744/1M) is 1.372× its input, not 1.25×. Migration 073.
            cache_write_per_1m_usd NUMERIC(10, 6) DEFAULT 0,  -- prompt-cache writes
            notes                 TEXT DEFAULT '',
            updated_at            TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (provider_id, model_id)
        );

        -- LLM provider registry. Pairs a stable provider_id with one of
        -- four kinds the in-code ProviderAdapter dispatcher knows about.
        -- Adding a new provider = INSERT row + (rarely) a new adapter
        -- subclass. Replaces the substring-based endpoint routing that
        -- v2/stage_models.py:endpoint_for_model still implements as a
        -- legacy fallback for rows without provider_id.
        CREATE TABLE IF NOT EXISTS llm_providers (
            provider_id    TEXT PRIMARY KEY,
            kind           TEXT NOT NULL
                           CHECK (kind IN ('bedrock',
                                           'bedrock_mantle',
                                           'openai_compatible',
                                           'anthropic_direct')),
            display_name   TEXT NOT NULL DEFAULT '',
            api_base       TEXT,
            api_key_env    TEXT NOT NULL,
            enabled        BOOLEAN NOT NULL DEFAULT TRUE,
            notes          TEXT NOT NULL DEFAULT '',
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- Loop Timeline (operator-only): one loop_runs row per retry
        -- episode (chain-walk OR preflight self-heal); N loop_iterations
        -- per run. Written only when loop tracing is on (the
        -- tables existing is harmless when the flag is off). Mirrors
        -- migration 058. loop_runs keyed (spec_id, project_id, todo_idx)
        -- because a spec runs todos across multiple projects.
        CREATE TABLE IF NOT EXISTS loop_runs (
            id              TEXT PRIMARY KEY,
            spec_id         TEXT NOT NULL DEFAULT '',
            todo_id         TEXT NOT NULL DEFAULT '',
            todo_idx        INTEGER,
            project_id      TEXT NOT NULL DEFAULT '',
            tenant_id       TEXT NOT NULL DEFAULT '',
            loop_type       TEXT NOT NULL,
            stage           TEXT NOT NULL DEFAULT '',
            outcome         TEXT NOT NULL DEFAULT 'running',
            iteration_count INTEGER NOT NULL DEFAULT 0,
            detail          JSONB NOT NULL DEFAULT '{}'::jsonb,
            started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ended_at        TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_loop_runs_spec ON loop_runs(spec_id);
        CREATE INDEX IF NOT EXISTS idx_loop_runs_tenant ON loop_runs(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_loop_runs_spec_todo ON loop_runs(spec_id, project_id, todo_idx);
        CREATE INDEX IF NOT EXISTS idx_loop_runs_started ON loop_runs(started_at DESC);

        CREATE TABLE IF NOT EXISTS loop_iterations (
            id               BIGSERIAL PRIMARY KEY,
            loop_run_id      TEXT NOT NULL REFERENCES loop_runs(id) ON DELETE CASCADE,
            iteration_number INTEGER NOT NULL,
            passed           BOOLEAN NOT NULL DEFAULT FALSE,
            model            TEXT NOT NULL DEFAULT '',
            provider         TEXT NOT NULL DEFAULT '',
            latency_ms       INTEGER NOT NULL DEFAULT 0,
            summary          TEXT NOT NULL DEFAULT '',
            spec_id          TEXT NOT NULL DEFAULT '',
            tenant_id        TEXT NOT NULL DEFAULT '',
            detail           JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_loop_iterations_run ON loop_iterations(loop_run_id);
        CREATE INDEX IF NOT EXISTS idx_loop_iterations_spec ON loop_iterations(spec_id);
        CREATE INDEX IF NOT EXISTS idx_loop_iterations_created ON loop_iterations(created_at DESC);

        -- Persisted, reusable codebase analyses (migration 059) — backs
        -- the /analyze command. discovery_report holds the full
        -- DiscoveryReport (asdict) so /build AN-XXXX can rehydrate it as
        -- grounding without re-investigating. Flat columns denormalized
        -- for listing/display.
        CREATE TABLE IF NOT EXISTS analyses (
            id                              TEXT PRIMARY KEY,
            tenant_id                       TEXT NOT NULL DEFAULT '',
            session_id                      TEXT NOT NULL DEFAULT '',
            ref_code                        TEXT NOT NULL UNIQUE,
            phone                           TEXT NOT NULL DEFAULT '',
            channel                         TEXT NOT NULL DEFAULT 'web',
            workspace_id                    TEXT NOT NULL DEFAULT '',
            user_message                    TEXT NOT NULL DEFAULT '',
            discovery_report                JSONB NOT NULL DEFAULT '{}'::jsonb,
            discovery_summary               TEXT NOT NULL DEFAULT '',
            discovery_affected_project_ids  JSONB NOT NULL DEFAULT '[]'::jsonb,
            discovery_confidence            REAL NOT NULL DEFAULT 0.0,
            state                           TEXT NOT NULL DEFAULT 'completed',
            created_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_analyses_tenant ON analyses(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_analyses_phone ON analyses(phone);
        CREATE INDEX IF NOT EXISTS idx_analyses_created ON analyses(created_at DESC);

        -- ═══════════════════════════════════════════════════════════════════
        -- Contract Registry (Contract-Engine Tier 2, 2026-07-05)
        -- Cross-spec projection of LOCKED contracts. Source of truth stays
        -- specs.contracts (JSONB); this is a queryable index so a new spec can
        -- ask "does a producer already exist for endpoint (method, path)?"
        -- without scanning every spec — the memory that lets Squad catch a
        -- consumer calling a ghost endpoint. Rebuildable; never authoritative.
        -- ═══════════════════════════════════════════════════════════════════
        CREATE TABLE IF NOT EXISTS contract_registry (
            id                  SERIAL PRIMARY KEY,
            tenant_id           TEXT NOT NULL DEFAULT '',
            workspace_id        TEXT NOT NULL DEFAULT '',
            contract_id         TEXT NOT NULL,
            spec_id             TEXT NOT NULL DEFAULT '',
            type                TEXT NOT NULL DEFAULT 'http_api',
            method              TEXT NOT NULL DEFAULT '',
            path                TEXT NOT NULL DEFAULT '',
            producer_project_id TEXT NOT NULL DEFAULT '',
            consumers           JSONB NOT NULL DEFAULT '[]'::jsonb,
            response_fields     JSONB NOT NULL DEFAULT '[]'::jsonb,
            schema_hash         TEXT NOT NULL DEFAULT '',
            status              TEXT NOT NULL DEFAULT 'locked',
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (tenant_id, contract_id, spec_id)
        );
        CREATE INDEX IF NOT EXISTS idx_contract_registry_endpoint
            ON contract_registry(tenant_id, method, path);
        CREATE INDEX IF NOT EXISTS idx_contract_registry_cid
            ON contract_registry(tenant_id, contract_id);
        CREATE INDEX IF NOT EXISTS idx_contract_registry_spec
            ON contract_registry(spec_id);
        """)

        # Migrations: Add columns to existing tables
        migrations = [
            "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS github_app JSONB",
            # User columns for WhatsApp LID, language, Google OAuth
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wa_lid TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS lang TEXT DEFAULT 'en'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS google_id TEXT",
            "CREATE INDEX IF NOT EXISTS idx_users_wa_lid ON users(wa_lid)",
            # audit_log: add columns from consolidated schema
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS timestamp TIMESTAMPTZ DEFAULT NOW()",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS project_id TEXT DEFAULT ''",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS actor TEXT DEFAULT 'system'",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS actor_name TEXT DEFAULT ''",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS target TEXT DEFAULT ''",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS details JSONB DEFAULT '{}'",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS channel TEXT DEFAULT 'web'",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'success'",
            # backfill timestamp from created_at for existing rows
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='audit_log' AND column_name='created_at') THEN UPDATE audit_log SET timestamp = created_at WHERE timestamp IS NULL; END IF; END $$;",
            # audit_log indexes (after timestamp column exists)
            "CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_audit_project   ON audit_log(project_id)",
            "CREATE INDEX IF NOT EXISTS idx_audit_actor     ON audit_log(actor)",
            "CREATE INDEX IF NOT EXISTS idx_audit_action    ON audit_log(action)",
            # integrations: fix old schema (id,tenant_id,type,config) → new (platform,external_key,...)
            # Re-add the legacy tenant_id index ONLY if the column still exists
            # (greenfield deploys). Per-statement try/except below keeps prod safe.
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='integrations' AND column_name='tenant_id') THEN CREATE INDEX IF NOT EXISTS idx_integrations_tenant ON integrations(tenant_id); END IF; END $$;",
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='integrations' AND column_name='type') THEN ALTER TABLE integrations ALTER COLUMN type DROP NOT NULL; END IF; END $$;",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS platform TEXT",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS external_key TEXT",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS project_id TEXT DEFAULT ''",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS secret TEXT DEFAULT ''",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS extra JSONB DEFAULT '{}'",
            "ALTER TABLE integrations ADD COLUMN IF NOT EXISTS connected_at TIMESTAMPTZ DEFAULT NOW()",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_integrations_platform_key ON integrations(platform, external_key)",
            # Project domain URLs for instant classifier routing
            "ALTER TABLE projects ADD COLUMN IF NOT EXISTS domain_urls TEXT[] DEFAULT '{}'",
            # Linked tasks — tracks related tasks across attempts
            "ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS linked_tasks TEXT[] DEFAULT '{}'",
            "ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS files_changed TEXT[] DEFAULT '{}'",
            # Session lineage — explicit parent-child on reopen
            "ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS parent_session_id TEXT DEFAULT ''",
            # Cost-tracking columns — wire token_usage rows back to a spec/session/customer
            "ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS session_id TEXT DEFAULT ''",
            "ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS spec_id    TEXT DEFAULT ''",
            "ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS tenant_id  TEXT DEFAULT ''",
            "ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS stage      TEXT DEFAULT ''",
            "ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS provider   TEXT DEFAULT 'bedrock'",
            "CREATE INDEX IF NOT EXISTS idx_token_usage_session ON token_usage(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_token_usage_spec    ON token_usage(spec_id)",
            "CREATE INDEX IF NOT EXISTS idx_token_usage_tenant  ON token_usage(tenant_id)",
            "CREATE INDEX IF NOT EXISTS idx_token_usage_stage   ON token_usage(stage)",
            # llm_decisions: add spec_id (session_id already there) so we can join to a spec
            "ALTER TABLE llm_decisions ADD COLUMN IF NOT EXISTS spec_id TEXT DEFAULT ''",
            "CREATE INDEX IF NOT EXISTS idx_llm_decisions_spec ON llm_decisions(spec_id)",
            # index_meta: the indexer upserts via `ON CONFLICT (project_id,
            # repo_name)` (indexer/scanner.py update_meta). A PK change
            # widened index_meta's key to (tenant_id, project_id, repo_name),
            # so that ON CONFLICT had NO matching unique constraint and
            # every re-index crashed with "there is no unique or exclusion
            # constraint matching the ON CONFLICT specification" (mass
            # indexing outage 2026-05-21). Restore the 2-col unique the
            # upsert needs — project_id is globally unique, so
            # (project_id, repo_name) is a sound unique key.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_index_meta_proj_repo ON index_meta(project_id, repo_name)",
            # P0.4: one tenant per owner_email (Google login + ops gates
            # resolve by it first-match-wins). Guarded: with duplicates
            # present the index is skipped via RAISE WARNING (tx survives,
            # boot never breaks; audit below records them) — sweep, and
            # the next boot enforces.
            """DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM tenants
                           WHERE owner_email IS NOT NULL AND owner_email <> ''
                           GROUP BY lower(owner_email) HAVING COUNT(*) > 1) THEN
                    RAISE WARNING 'uq_tenants_owner_email skipped: duplicate owner_email rows — sweep before enforcing (P0.4)';
                ELSE
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_owner_email
                        ON tenants (lower(owner_email))
                        WHERE owner_email IS NOT NULL AND owner_email <> '';
                END IF;
            END $$""",
        ]
        for migration in migrations:
            try:
                cur.execute(migration)
            except Exception as e:
                # Bug #67: pre-fix non-"already exists" errors only printed
                # a warning; permission denied or type mismatch was lost
                # after a container restart. Now we still don't raise
                # (init_schema must be idempotent and best-effort) but
                # we record the unexpected failure to error_log so an
                # operator can audit schema drift.
                if "already exists" not in str(e).lower():
                    print(f"[db] Migration warning: {e}")
                    try:
                        # Use a fresh cursor — the current cursor's tx
                        # may be aborted, and log_error opens its own.
                        log_error(
                            "init_schema",
                            "migration_failed",
                            f"{e}",
                            context={"migration": migration[:200]},
                        )
                    except Exception:
                        pass

        # P0.4: record the duplicates that make the DO-block skip the index
        import user_lookup
        user_lookup.audit_owner_email_duplicates(cur)

        # Seed llm_providers with the three providers SquadCode runs
        # from boot. Migration 053_llm_providers does the same INSERT
        # for upgraded prod DBs; this is the fresh-deploy path.
        _provider_seed = [
            ("bedrock_anthropic_classic", "bedrock",
             "AWS Bedrock (Anthropic/Amazon — Converse)", None,
             "AWS_ACCESS_KEY_ID",
             "Classic Bedrock Converse endpoint. Anthropic Claude + "
             "Amazon Nova/Titan."),
            ("bedrock_mantle_openweight", "bedrock_mantle",
             "AWS Bedrock (open-weight via Mantle / OpenAI-compatible)",
             None, "BEDROCK_MANTLE_API_KEY",
             "GLM / Kimi / DeepSeek / Qwen / Gemma. Required because "
             "Bedrock-Converse drops their tool calls."),
            ("deepseek_direct", "openai_compatible",
             "DeepSeek (direct API)", "https://api.deepseek.com/v1",
             "DEEPSEEK_API_KEY",
             "DeepSeek direct. Cache-hit pricing 50x cheaper than "
             "Bedrock-hosted. Tool calls survive natively."),
            # Moonshot Kimi direct — international platform
            # (api.moonshot.ai, NOT api.moonshot.cn). K2 series requires
            # temperature=1 (handled by _safe_temperature). See
            # migration 054.
            ("moonshot_direct", "openai_compatible",
             "Moonshot Kimi (direct API)", "https://api.moonshot.ai/v1",
             "MOONSHOT_API_KEY",
             "Kimi K2.6 / K2.5 / moonshot-v1-*. K2 series requires "
             "temperature=1 (handled by _safe_temperature). Tool calls "
             "+ JSON-structured output verified live."),
            # Zhipu GLM direct — Z.AI platform. See migration 054.
            ("zhipu_direct", "openai_compatible",
             "Zhipu GLM (direct API)",
             "https://open.bigmodel.cn/api/paas/v4",
             "ZHIPU_API_KEY",
             "GLM-4.6 (reasoning) + GLM-4-plus (general). Tool calls + "
             "JSON-structured output verified live."),
            # xAI Grok direct — api.x.ai/v1 (NOT Bedrock). See migration
            # 072. OpenAI-compatible: completion + tool calls + prompt
            # caching (cold→warm cached_tokens ~99%) verified live
            # 2026-07-09. Key from the XAI_API_KEY env var.
            ("xai_direct", "openai_compatible",
             "xAI Grok (direct API)", "https://api.x.ai/v1",
             "XAI_API_KEY",
             "Grok 4.5 / 4.3 direct. OpenAI-compatible; tool calls + "
             "prompt caching verified live 2026-07-09. Distinct from the "
             "Bedrock-Mantle xai.grok-4.3 path."),
        ]
        with get_cursor() as _prov_cur:
            for prow in _provider_seed:
                try:
                    _prov_cur.execute(
                        "INSERT INTO llm_providers "
                        "(provider_id, kind, display_name, api_base, "
                        " api_key_env, notes) "
                        "VALUES (%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (provider_id) DO NOTHING",
                        prow,
                    )
                except Exception:
                    pass

        # Seed model_pricing. Rows now carry (provider_id, model_id) as
        # the composite key — same model can be priced differently per
        # provider (e.g. DeepSeek-direct vs Bedrock-Mantle DeepSeek).
        # ON CONFLICT DO NOTHING — admin-edited rates win over defaults.
        # Rates: USD per 1,000,000 tokens.
        _BEDROCK_ANTHRO = "bedrock_anthropic_classic"
        _BEDROCK_MANTLE = "bedrock_mantle_openweight"
        _DEEPSEEK_DIRECT = "deepseek_direct"
        _MOONSHOT_DIRECT = "moonshot_direct"
        _ZHIPU_DIRECT = "zhipu_direct"
        _XAI_DIRECT = "xai_direct"
        _pricing_seed = [
            # Anthropic — bedrock_anthropic_classic
            (_BEDROCK_ANTHRO, "us.anthropic.claude-sonnet-4-6",                "bedrock", 3.30, 16.50, 0.33, "Sonnet 4.6 — US CRIS list x1.1 (112)"),
            (_BEDROCK_ANTHRO, "us.anthropic.claude-sonnet-4-5-20250929-v1:0",  "bedrock", 3.00, 15.00, 0.30, "Sonnet 4.5"),
            (_BEDROCK_ANTHRO, "us.anthropic.claude-sonnet-4-20250514-v1:0",    "bedrock", 3.00, 15.00, 0.30, "Sonnet 4.0"),
            (_BEDROCK_ANTHRO, "us.anthropic.claude-haiku-4-5-20251001-v1:0",   "bedrock", 1.10,  5.50, 0.11, "Haiku 4.5 — US CRIS list x1.1 (112)"),
            # Opus 5.5 — latest Anthropic flagship (2026-09-22). REAL list price
            # $4/$20 per MTok, cache hit $0.20 (0.05× input — Opus 5.5's special
            # multiplier, not the usual 0.1×). Both id spellings seeded so whichever
            # the runtime emits resolves. Migration 084 corrects any live row that
            # was seeded at the old $15/$75 placeholder. Refresh on a real Bedrock
            # invoice (Marketplace bills ~10% over list — see migration 073/074).
            (_BEDROCK_ANTHRO, "global.anthropic.claude-opus-5-5",             "bedrock", 4.00, 20.00, 0.20, "Opus 5.5 — latest flagship ($4/$20 list; cache 0.05× input)"),
            (_BEDROCK_ANTHRO, "anthropic.claude-opus-5-5",                    "bedrock", 4.00, 20.00, 0.20, "Opus 5.5 — alt id form"),
            # Sonnet 5.5 — OFFICIAL (owner 2026-10-27): $2/$10, cache r $0.10 / w $2.50
            # (migration 104 writes all four; this seed only fills an empty table).
            (_BEDROCK_ANTHRO, "global.anthropic.claude-sonnet-5-5",           "bedrock", 2.00, 10.00, 0.10, "Sonnet 5.5 — OFFICIAL $2/$10, cache r $0.10 / w $2.50"),
            (_BEDROCK_ANTHRO, "anthropic.claude-sonnet-5-5",                  "bedrock", 2.00, 10.00, 0.10, "Sonnet 5.5 — alt id form"),
            # Opus 4.x — corrected to REAL list price ($5/$25, cache $0.50); the
            # prior $15/$75 rows were stale Opus-4.1-era placeholders.
            (_BEDROCK_ANTHRO, "us.anthropic.claude-opus-4-7",                  "bedrock", 5.00, 25.00, 0.50, "Opus 4.7"),
            (_BEDROCK_ANTHRO, "us.anthropic.claude-opus-4-5-20251101-v1:0",    "bedrock", 5.00, 25.00, 0.50, "Opus 4.5"),
            # Amazon Nova (kept for routing/metadata fallbacks only — never reasoning)
            (_BEDROCK_ANTHRO, "us.amazon.nova-pro-v1:0",                       "bedrock", 0.80,  3.20, 0.08, "Nova Pro"),
            (_BEDROCK_ANTHRO, "us.amazon.nova-lite-v1:0",                      "bedrock", 0.06,  0.24, 0.006, "Nova Lite"),
            (_BEDROCK_ANTHRO, "us.amazon.nova-micro-v1:0",                     "bedrock", 0.035, 0.14, 0.0035, "Nova Micro"),
            # Qwen — bedrock_mantle_openweight
            (_BEDROCK_MANTLE, "qwen.qwen3-coder-next",                         "bedrock_mantle", 0.50,  1.20, 0.04, "Qwen3 Coder Next — us-east-1 (112)"),
            (_BEDROCK_MANTLE, "qwen.qwen3-next-80b-a3b",                       "bedrock_mantle", 0.40,  1.60, 0.04, "Qwen3 Next 80B"),
            (_BEDROCK_MANTLE, "qwen.qwen3-32b-v1:0",                           "bedrock_mantle", 0.20,  0.80, 0.02, "Qwen3 32B — primary revise_routing"),
            (_BEDROCK_MANTLE, "qwen.qwen3-coder-30b-a3b-v1:0",                 "bedrock_mantle", 0.20,  0.80, 0.02, "Qwen3 Coder 30B"),
            (_BEDROCK_MANTLE, "qwen.qwen3-vl-235b-a22b",                       "bedrock_mantle", 0.50,  2.00, 0.05, "Qwen3 VL 235B"),
            # Z.AI
            (_BEDROCK_MANTLE, "zai.glm-5",                                     "bedrock_mantle", 1.00,  3.00, 0.10, "GLM-5 — primary routing"),
            (_BEDROCK_MANTLE, "zai.glm-4.7",                                   "bedrock_mantle", 0.50,  1.50, 0.05, "GLM-4.7"),
            (_BEDROCK_MANTLE, "zai.glm-4.7-flash",                             "bedrock_mantle", 0.10,  0.50, 0.01, "GLM-4.7-flash — cheap"),
            (_BEDROCK_MANTLE, "zai.glm-5-turbo",                               "bedrock_mantle", 0.30,  1.00, 0.03, "GLM-5 Turbo"),
            # DeepSeek via Bedrock-Mantle (existing path)
            (_BEDROCK_MANTLE, "deepseek.v3.2",                                 "bedrock_mantle", 0.14,  0.28, 0.014, "DeepSeek V3.2 via Bedrock-Mantle"),
            # Google Gemma
            (_BEDROCK_MANTLE, "google.gemma-3-27b-it",                         "bedrock_mantle", 0.20,  0.40, 0.02, "Gemma 3 27B-it"),
            (_BEDROCK_MANTLE, "google.gemma-3-12b-it",                         "bedrock_mantle", 0.10,  0.20, 0.01, "Gemma 3 12B-it"),
            (_BEDROCK_MANTLE, "google.gemma-3-4b-it",                          "bedrock_mantle", 0.05,  0.10, 0.005, "Gemma 3 4B-it"),
            # Moonshot
            (_BEDROCK_MANTLE, "moonshot.kimi-k2-thinking",                     "bedrock_mantle", 1.50,  6.00, 0.15, "Kimi K2 thinking"),
            (_BEDROCK_MANTLE, "moonshotai.kimi-k2.5",                          "bedrock_mantle", 1.50,  6.00, 0.15, "Kimi K2.5"),
            # DeepSeek direct (per https://api-docs.deepseek.com/quick_start/pricing/ 2026-05-31)
            (_DEEPSEEK_DIRECT, "deepseek-v4-flash",                            "openai_compatible", 0.14,  0.28,   0.0028,   "DeepSeek v4-flash (non-thinking + thinking)"),
            (_DEEPSEEK_DIRECT, "deepseek-v4-pro",                              "openai_compatible", 0.66,  1.98,   0.022,    "DeepSeek v4-pro OFF-PEAK list; peak 2x via meter (112)"),
            (_DEEPSEEK_DIRECT, "deepseek-chat",                                "openai_compatible", 0.14,  0.28,   0.0028,   "Deprecating alias for deepseek-v4-flash (non-thinking)"),
            (_DEEPSEEK_DIRECT, "deepseek-reasoner",                            "openai_compatible", 0.14,  0.28,   0.0028,   "Deprecating alias for deepseek-v4-flash (thinking)"),
            # Moonshot Kimi direct — international platform. Conservative
            # ceiling mirroring bedrock_mantle Kimi rates; admin Models
            # panel should refresh once a real invoice lands. Migration 054.
            (_MOONSHOT_DIRECT, "kimi-k2.7-code",                               "openai_compatible", 0.95,  4.00,   0.19,     "Kimi K2.7-code (thinking; temp=1; real rate platform.kimi.ai 2026-06-22)"),
            (_MOONSHOT_DIRECT, "kimi-k2.7-code-highspeed",                     "openai_compatible", 0.95,  4.00,   0.19,     "Kimi K2.7-code HighSpeed (faster; same API contract; price unpublished — mirrors standard, refresh on invoice)"),
            (_MOONSHOT_DIRECT, "kimi-k2.6",                                    "openai_compatible", 1.50,  6.00,   0.15,     "Kimi K2.6 (latest; temp=1 required)"),
            (_MOONSHOT_DIRECT, "kimi-k2.5",                                    "openai_compatible", 1.50,  6.00,   0.15,     "Kimi K2.5 (temp=1 required)"),
            (_MOONSHOT_DIRECT, "moonshot-v1-8k",                               "openai_compatible", 0.20,  0.40,   0.02,     "Moonshot v1 (8k context, any temperature)"),
            (_MOONSHOT_DIRECT, "moonshot-v1-32k",                              "openai_compatible", 0.30,  0.60,   0.03,     "Moonshot v1 (32k context)"),
            (_MOONSHOT_DIRECT, "moonshot-v1-128k",                             "openai_compatible", 0.60,  1.20,   0.06,     "Moonshot v1 (128k context)"),
            (_MOONSHOT_DIRECT, "moonshot-v1-auto",                             "openai_compatible", 0.30,  0.60,   0.03,     "Moonshot v1 auto-pick context size"),
            # Zhipu GLM direct — Z.AI platform. Same conservative-ceiling
            # rationale as Kimi. Migrations 054 + 055 (055 fills in the
            # full GLM lineup: 4.5/4.5-air/4.5-flash-FREE/4.7/5/5-turbo/5.1).
            (_ZHIPU_DIRECT,    "glm-4.5",                                      "openai_compatible", 0.30,  1.10,   0.03,     "GLM-4.5 general (direct)"),
            (_ZHIPU_DIRECT,    "glm-4.5-air",                                  "openai_compatible", 0.11,  0.28,   0.011,    "GLM-4.5-air (cheap general)"),
            (_ZHIPU_DIRECT,    "glm-4.5-flash",                                "openai_compatible", 0.00,  0.00,   0.00,     "GLM-4.5-flash — FREE TIER (no billing)"),
            (_ZHIPU_DIRECT,    "glm-4.6",                                      "openai_compatible", 1.00,  3.00,   0.10,     "GLM-4.6 reasoning (direct)"),
            (_ZHIPU_DIRECT,    "glm-4.7",                                      "openai_compatible", 0.50,  1.50,   0.05,     "GLM-4.7 general (direct)"),
            (_ZHIPU_DIRECT,    "glm-5",                                        "openai_compatible", 1.00,  3.00,   0.10,     "GLM-5 reasoning (direct)"),
            (_ZHIPU_DIRECT,    "glm-5-turbo",                                  "openai_compatible", 0.30,  1.00,   0.03,     "GLM-5-turbo general/fast"),
            (_ZHIPU_DIRECT,    "glm-5.1",                                      "openai_compatible", 1.00,  3.00,   0.10,     "GLM-5.1 latest reasoning"),
            (_ZHIPU_DIRECT,    "glm-4-plus",                                   "openai_compatible", 0.50,  1.50,   0.05,     "GLM-4-plus general (direct; legacy — not in /v1/models listing but accepts calls)"),
            # xAI Grok direct — api.x.ai/v1. Rates verified 2026-07-09:
            # grok-4.5 $2/$6 per 1M (cached input ~$0.20/1M), grok-4.3
            # $1.25/$2.50. Migration 072.
            (_XAI_DIRECT,      "grok-4.5",                                     "openai_compatible", 2.00,  6.00,   0.30,     "Grok 4.5 (direct; 500K ctx; cached $0.30/1M in, 112)"),
            (_XAI_DIRECT,      "grok-4.3",                                     "openai_compatible", 1.25,  2.50,   0.20,     "Grok 4.3 (direct; prompt caching ~$0.20/1M in)"),
        ]
        with get_cursor() as _seed_cur:
            for row in _pricing_seed:
                try:
                    _seed_cur.execute(
                        "INSERT INTO model_pricing "
                        "(provider_id, model_id, provider, input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd, notes) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (provider_id, model_id) DO NOTHING",
                        row,
                    )
                except Exception:
                    pass

        # Sonnet 5 — priced from the founder's REAL AWS Bedrock Marketplace
        # invoice (verified 2026-07-09). Seeded separately because it's the
        # only row that carries a per-model cache_write_per_1m_usd: input
        # $2.00, output $11.04, cache read $0.221/1M, cache write $2.744/1M
        # (1.372× input, not the 1.25× fallback). Both id forms are seeded
        # (`anthropic.*` and the `us.anthropic.*` inference-profile form) so
        # whichever the runtime emits resolves to the same rates. Prod's
        # existing row is corrected by migration 073 (this seed is the
        # fresh-deploy path). ON CONFLICT DO NOTHING — admin edits win.
        _sonnet5_seed = [
            (_BEDROCK_ANTHRO, "us.anthropic.claude-sonnet-5", "bedrock",
             2.20, 11.00, 0.22, 2.75,
             "Sonnet 5 — cumulative Bedrock-Marketplace bill through 2026-07-13"),
            (_BEDROCK_ANTHRO, "anthropic.claude-sonnet-5", "bedrock",
             2.20, 11.00, 0.22, 2.75,
             "Sonnet 5 — cumulative Bedrock-Marketplace bill through 2026-07-13"),
        ]
        with get_cursor() as _s5_cur:
            for row in _sonnet5_seed:
                try:
                    _s5_cur.execute(
                        "INSERT INTO model_pricing "
                        "(provider_id, model_id, provider, input_per_1m_usd, "
                        " output_per_1m_usd, cache_read_per_1m_usd, "
                        " cache_write_per_1m_usd, notes) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (provider_id, model_id) DO NOTHING",
                        row,
                    )
                except Exception as _s5_e:
                    # Best-effort seed (the migration is the authority for
                    # prod). Log rather than swallow silently so a schema
                    # skew shows up instead of vanishing.
                    from observability.logging import get_logger
                    get_logger("db.seed").warning(
                        "sonnet-5 pricing seed failed for %s: %s",
                        row[1], _s5_e,
                    )

        print("[db] Schema initialized")


# ═══════════════════════════════════════════════════════════════════════════
# Generic CRUD operations
# ═══════════════════════════════════════════════════════════════════════════

def get_by_id(table: str, id: str) -> Optional[dict]:
    """Get a single record by ID (cached)."""
    cache_key = f"{table}:{id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return dict(cached)  # copy: a caller's mutation must not leak to others

    with get_cursor() as cur:
        cur.execute(f"SELECT * FROM {table} WHERE id = %s", (id,))
        row = cur.fetchone()
        result = dict(row) if row else None
        if result:
            _cache_set(cache_key, result)
        return result


def get_all(table: str, tenant_id: str = None) -> list[dict]:
    """Get all records, optionally filtered by tenant (cached)."""
    cache_key = f"{table}:all:{tenant_id or 'none'}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return [dict(r) for r in cached]

    with get_cursor() as cur:
        if tenant_id:
            cur.execute(f"SELECT * FROM {table} WHERE tenant_id = %s", (tenant_id,))
        else:
            cur.execute(f"SELECT * FROM {table}")
        result = [dict(row) for row in cur.fetchall()]
        _cache_set(cache_key, result)
        return result


def insert(table: str, data: dict) -> dict:
    """Insert a record."""
    # Invalidate cache for this table
    _cache_invalidate(f"{table}:")

    # TEXT[] columns — pass as native Python lists, not Json-wrapped
    _pg_array_columns = {"domain_urls", "files_changed", "linked_tasks", "validated_by_tasks",
                         "trigger_keywords", "entry_points", "supporting_files", "integrations", "projects",
                         "allowed_tools", "requires_approval", "repo_scope", "contributors"}

    # Convert nested dicts/lists to JSON — except native array columns
    processed = {}
    for k, v in data.items():
        if k in _pg_array_columns and isinstance(v, list):
            processed[k] = v
        elif isinstance(v, (dict, list)):
            processed[k] = Json(v)
        else:
            processed[k] = v

    columns = ", ".join(processed.keys())
    placeholders = ", ".join(["%s"] * len(processed))

    with get_cursor() as cur:
        cur.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) RETURNING *",
            list(processed.values())
        )
        return dict(cur.fetchone())


def update(table: str, id: str, data: dict) -> Optional[dict]:
    """Update a record by ID."""
    if not data:
        return get_by_id(table, id)

    # Invalidate cache for this table
    _cache_invalidate(f"{table}:")

    # TEXT[] columns — pass as native Python lists, not Json-wrapped
    _pg_array_columns = {"domain_urls", "files_changed", "linked_tasks", "validated_by_tasks",
                         "trigger_keywords", "entry_points", "supporting_files", "integrations", "projects",
                         "allowed_tools", "requires_approval", "repo_scope", "contributors"}

    # Convert nested dicts/lists to JSON — except native array columns
    processed = {}
    for k, v in data.items():
        if k in _pg_array_columns and isinstance(v, list):
            processed[k] = v  # Native PostgreSQL array
        elif isinstance(v, (dict, list)):
            processed[k] = Json(v)
        else:
            processed[k] = v

    set_clause = ", ".join([f"{k} = %s" for k in processed.keys()])
    values = list(processed.values()) + [id]

    with get_cursor() as cur:
        cur.execute(
            f"UPDATE {table} SET {set_clause} WHERE id = %s RETURNING *",
            values
        )
        row = cur.fetchone()
        return dict(row) if row else None


def delete(table: str, id: str) -> bool:
    """Delete a record by ID."""
    # Invalidate cache for this table
    _cache_invalidate(f"{table}:")

    with get_cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE id = %s", (id,))
        return cur.rowcount > 0


# ═══════════════════════════════════════════════════════════════════════════
# Entity-specific functions (replacing load_json/save_json pattern)
# ═══════════════════════════════════════════════════════════════════════════

# -- Tenants --
def get_tenant(tenant_id: str) -> Optional[dict]:
    return get_by_id("tenants", tenant_id)

def get_all_tenants() -> list[dict]:
    return get_all("tenants")

def create_tenant(data: dict) -> dict:
    return insert("tenants", data)

def update_tenant(tenant_id: str, data: dict) -> Optional[dict]:
    return update("tenants", tenant_id, data)


# -- Users --
def get_user(user_id: str) -> Optional[dict]:
    return get_by_id("users", user_id)

def get_user_by_phone(phone: str, tenant_id: str = "") -> Optional[dict]:
    """Tenant-aware phone/id/wa_lid lookup — see user_lookup.py (P0.4)."""
    import user_lookup
    return user_lookup.get_user_by_phone(phone, tenant_id)

def get_user_by_email(email: str, tenant_id: str = "") -> Optional[dict]:
    """Tenant-aware email lookup — see user_lookup.py (P0.4)."""
    import user_lookup
    return user_lookup.get_user_by_email(email, tenant_id)

def get_user_ids_by_email(email: str, tenant_id: str = "") -> list[str]:
    """All user-record ids sharing an email (optionally within a tenant).

    Duplicate user rows for one email (created via different channels —
    web/email vs WhatsApp) split project membership across separate ids,
    so resolving the email to ONE id silently hides the other id's
    projects. Callers union membership across these ids. Empty email → [].
    """
    if not email:
        return []
    with get_cursor() as cur:
        if tenant_id:
            cur.execute(
                "SELECT id FROM users WHERE email = %s AND tenant_id = %s",
                (email, tenant_id))
        else:
            cur.execute("SELECT id FROM users WHERE email = %s", (email,))
        return [r["id"] for r in (cur.fetchall() or []) if r.get("id")]

def get_users_by_tenant(tenant_id: str) -> list[dict]:
    return get_all("users", tenant_id)

def get_tenant_users_by_roles(tenant_id: str, roles: list[str]) -> list[dict]:
    """Active tenant users holding any of `roles`, in a STABLE order
    (role, then created_at) so the supervision picker's tie-break is
    deterministic. Tenant-scoped by design — supervision must never
    assign across tenants (HUMAN_SUPERVISION_PLAN.md)."""
    if not tenant_id or not roles:
        return []
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT * FROM users
            WHERE tenant_id = %s
              AND LOWER(COALESCE(role, '')) = ANY(%s)
              AND COALESCE(status, 'active') NOT IN ('disabled', 'deleted')
            ORDER BY role, created_at, id
            """,
            (tenant_id, [r.lower() for r in roles]),
        )
        return [dict(r) for r in cur.fetchall()]

def _spec_terminal_list() -> list:
    """Canonical spec-terminal states as a list for SQL params (P0.2)."""
    from v2.states import SPEC_TERMINAL
    return list(SPEC_TERMINAL)

def count_active_assigned_specs(user_ids: list[str]) -> dict:
    """user_id → number of NON-TERMINAL specs currently assigned to them.
    Backs the supervision availability rule ('free = no active assigned
    task'); uses the idx_specs_assignee_active partial index (066).
    Missing ids simply have no key (treat as 0)."""
    if not user_ids:
        return {}
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT assignee_user_id, COUNT(*) AS n
            FROM specs
            WHERE assignee_user_id = ANY(%s)
              AND NOT (state = ANY(%s))
            GROUP BY assignee_user_id
            """,
            (list(user_ids), _spec_terminal_list()),
        )
        return {str(r["assignee_user_id"]): int(r["n"]) for r in cur.fetchall()}

def _scrub_bot_phone(data: dict, op: str) -> dict:
    """Refuse to write a Baileys / Squad infrastructure phone into a
    user record. Bot phones are session-IDs owned by Squad itself —
    they MUST NOT be linked to any tenant user.

    Pre-2026-05-11 the admin /api/wa/status endpoint auto-linked the
    loading user to whatever bot phone was paired, corrupting both
    tenant owners (owner@example.com + admin@example.com both ended
    up with phone=15555550100). That made session lookups by phone
    collide across tenants and broke Slack tenant routing.

    The auto-link site was removed in commit b3e3fd7, but this guard
    is defense-in-depth — any FUTURE code path (admin import, OAuth
    callback, manual SQL via api/db_console.py, whatever) that tries
    to write a bot phone to a user gets stripped + logged.

    squad-core ships no bot phone of its own, so nothing is refused here unless a
    channel plugin registers one.
    """
    bot_phones: set[str] = set()
    incoming = (data.get("phone") or "").strip().lstrip("+")
    if incoming and incoming in bot_phones:
        print(
            f"[users] REFUSING to {op} user with bot phone {incoming!r} — "
            f"stripping. Bot phones belong to Squad infrastructure, "
            f"not tenant users.",
            flush=True,
        )
        data = dict(data)
        data["phone"] = None
    return data


def create_user(data: dict) -> dict:
    __import__("entitlements").guard_user(data)  # Option B seat cap backstop
    return insert("users", _scrub_bot_phone(data, "create"))

def update_user(user_id: str, data: dict) -> Optional[dict]:
    return update("users", user_id, _scrub_bot_phone(data, "update"))

def delete_user(user_id: str) -> bool:
    return delete("users", user_id)


# -- Workspaces --
def get_workspace(workspace_id: str) -> Optional[dict]:
    return get_by_id("workspaces", workspace_id)

def get_workspaces_by_tenant(tenant_id: str) -> list[dict]:
    return get_all("workspaces", tenant_id)

def create_workspace(data: dict) -> dict:
    return insert("workspaces", data)

def update_workspace(workspace_id: str, data: dict) -> Optional[dict]:
    return update("workspaces", workspace_id, data)

def delete_workspace(workspace_id: str) -> bool:
    return delete("workspaces", workspace_id)


# -- Projects --
def get_project(project_id: str) -> Optional[dict]:
    return get_by_id("projects", project_id)

def get_projects_by_tenant(tenant_id: str) -> list[dict]:
    return get_all("projects", tenant_id)

def get_projects_by_workspace(workspace_id: str) -> list[dict]:
    with get_cursor() as cur:
        cur.execute("SELECT * FROM projects WHERE workspace_id = %s", (workspace_id,))
        return [dict(row) for row in cur.fetchall()]

def create_project(data: dict) -> dict:
    __import__("entitlements").guard_project(data)  # Option B codebase cap backstop
    return insert("projects", data)

def update_project(project_id: str, data: dict) -> Optional[dict]:
    __import__("entitlements").guard_project(data, project_id)  # new repos only
    return update("projects", project_id, data)

def delete_project(project_id: str) -> bool:
    """Delete project and all related data."""
    import shutil

    # Get project info before deleting (for directory cleanup)
    project = get_project(project_id)
    tenant_id = project.get("tenant_id") if project else None

    class _NotDeleted(Exception):
        pass

    import contextlib  # noqa: PLC0415
    deleted = False
    try:
        # pytest #14853 run 2: under the caller's RLS scope the projects DELETE matched 0 rows while the index rows
        # went — the API said «deleted», the row stayed and reindex_stuck re-indexed it. Now: the project's own
        # tenant scope, the project row first, and nothing is removed unless the row really goes (one transaction).
        with _rls.tenant_scope(tenant_id) if tenant_id else contextlib.nullcontext():
            with get_cursor() as cur:
                cur.execute("DELETE FROM projects WHERE id = %s", (project_id,))
                if cur.rowcount <= 0:
                    raise _NotDeleted()
                cur.execute("DELETE FROM memberships WHERE project_id = %s", (project_id,))
                for _tbl in ("code_index", "index_meta"):   # tables might not exist in some setups
                    cur.execute("SAVEPOINT sq_del_idx")
                    try:
                        cur.execute(f"DELETE FROM {_tbl} WHERE project_id = %s", (project_id,))
                        cur.execute("RELEASE SAVEPOINT sq_del_idx")
                    except Exception:
                        cur.execute("ROLLBACK TO SAVEPOINT sq_del_idx")
                deleted = True
    except _NotDeleted:
        deleted = False

    # Invalidate cache
    _cache_invalidate("projects:")

    # Clean up project directory
    if deleted and tenant_id:
        try:
            from workspace.project_init import get_project_path
            proj_dir = get_project_path(project_id, tenant_id)
            if proj_dir.exists():
                shutil.rmtree(proj_dir)
                print(f"[db] Cleaned up project directory: {proj_dir}")
        except Exception as e:
            print(f"[db] Warning: Could not clean up project directory: {e}")

    return deleted


# -- Memberships --
def get_user_projects(user_id: str) -> list[dict]:
    """Get all projects a user has access to, including their role."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT p.*, m.role as membership_role FROM projects p
            JOIN memberships m ON m.project_id = p.id
            WHERE m.user_id = %s
        """, (user_id,))
        return [dict(row) for row in cur.fetchall()]

def get_project_members(project_id: str) -> list[dict]:
    """Get all users with access to a project."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT u.*, m.role as project_role FROM users u
            JOIN memberships m ON m.user_id = u.id
            WHERE m.project_id = %s
        """, (project_id,))
        return [dict(row) for row in cur.fetchall()]

def get_project_reviewers(project_id: str) -> list[dict]:
    """Get users assigned as 'reviewer' on a specific project."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT u.id, u.phone, u.name, u.email, m.role as project_role
            FROM users u
            JOIN memberships m ON m.user_id = u.id
            WHERE m.project_id = %s AND m.role = 'reviewer'
              AND u.phone IS NOT NULL AND u.phone != ''
        """, (project_id,))
        return [dict(row) for row in cur.fetchall()]

def add_membership(user_id: str, project_id: str, tenant_id: str, role: str = "feature_enabler") -> dict:
    return insert("memberships", {
        "user_id": user_id,
        "project_id": project_id,
        "tenant_id": tenant_id,
        "role": role
    })

def remove_membership(user_id: str, project_id: str) -> bool:
    with get_cursor() as cur:
        cur.execute(
            "DELETE FROM memberships WHERE user_id = %s AND project_id = %s",
            (user_id, project_id)
        )
        return cur.rowcount > 0


# -- Sessions --
def get_session(session_id: str) -> Optional[dict]:
    return get_by_id("sessions", session_id)

def get_session_by_token(token: str) -> Optional[dict]:
    from security.session_tokens import hash_session_token  # raw cookie token in, sha256 lookup
    if not token:
        return None
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions WHERE token_hash = %s AND (expires_at IS NULL OR expires_at > NOW())",
            (hash_session_token(token),)
        )
        row = cur.fetchone()
        return dict(row) if row else None

def create_session(data: dict) -> dict:
    from security.session_tokens import session_row_for_insert  # stores token_hash, never raw
    return insert("sessions", session_row_for_insert(data))

def delete_session(session_id: str) -> bool:
    return delete("sessions", session_id)


# -- Integrations --
def get_integration(tenant_id: str, integration_type: str) -> Optional[dict]:
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM integrations WHERE tenant_id = %s AND type = %s",
            (tenant_id, integration_type)
        )
        row = cur.fetchone()
        return dict(row) if row else None

def get_tenant_integrations(tenant_id: str) -> list[dict]:
    with get_cursor() as cur:
        cur.execute("SELECT * FROM integrations WHERE tenant_id = %s", (tenant_id,))
        return [dict(row) for row in cur.fetchall()]

def upsert_integration(tenant_id: str, integration_type: str, config: dict) -> dict:
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO integrations (tenant_id, type, config)
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, type) DO UPDATE SET config = %s
            RETURNING *
        """, (tenant_id, integration_type, Json(config), Json(config)))
        return dict(cur.fetchone())


# -- Tasks --
def create_task(data: dict) -> dict:
    return insert("tasks", data)

def get_task(task_id: str) -> Optional[dict]:
    return get_by_id("tasks", task_id)

def update_task(task_id: str, data: dict) -> Optional[dict]:
    return update("tasks", task_id, data)

def get_pending_tasks(tenant_id: str = None, project_id: str = None) -> list[dict]:
    with get_cursor() as cur:
        if project_id:
            cur.execute(
                "SELECT * FROM tasks WHERE project_id = %s AND status = 'pending' ORDER BY priority DESC, created_at",
                (project_id,)
            )
        elif tenant_id:
            cur.execute(
                "SELECT * FROM tasks WHERE tenant_id = %s AND status = 'pending' ORDER BY priority DESC, created_at",
                (tenant_id,)
            )
        else:
            cur.execute("SELECT * FROM tasks WHERE status = 'pending' ORDER BY priority DESC, created_at")
        return [dict(row) for row in cur.fetchall()]


# -- Audit --
def log_audit(tenant_id: str, action: str, user_id: str = None,
              entity_type: str = None, entity_id: str = None, data: dict = None,
              actor: str = None, actor_name: str = None):
    """Log an audit event.

    Bug #93: pre-fix `actor` and `actor_name` (which exist in the
    audit_log schema) were never populated by this function — every row
    landed with actor=NULL/'system' regardless of who triggered the
    action. New callers should pass `actor`; old call sites still work
    (NULL fallback) but a deprecation warning is logged so we can
    migrate them.
    """
    if actor is None and user_id:
        # Best-effort default: use user_id as the actor identifier.
        actor = user_id
    if actor is None:
        # Surface the deprecation so we can clean up call sites over time.
        # Don't raise — audit logging must be best-effort.
        try:
            print(
                f"[audit] WARN log_audit({action!r}) called without actor — "
                f"falling back to 'system'",
                flush=True,
            )
        except Exception:
            pass
        actor = "system"
    insert("audit_log", {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "actor": actor,
        "actor_name": actor_name or actor,
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "data": data or {}
    })


# ═══════════════════════════════════════════════════════════════════════════
# Chat Sessions (WhatsApp/Telegram conversation state)
# ═══════════════════════════════════════════════════════════════════════════

def get_chat_session(phone: str) -> Optional[dict]:
    """Get chat session by phone number."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM chat_sessions WHERE phone = %s", (phone,))
        row = cur.fetchone()
        return dict(row) if row else None


def upsert_chat_session(phone: str, project_id: str = None, history: list = None, meta: dict = None) -> dict:
    """Create or update a chat session."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO chat_sessions (phone, project_id, history, meta, last_active)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (phone) DO UPDATE SET
                project_id = COALESCE(EXCLUDED.project_id, chat_sessions.project_id),
                history = COALESCE(EXCLUDED.history, chat_sessions.history),
                meta = COALESCE(EXCLUDED.meta, chat_sessions.meta),
                last_active = NOW()
            RETURNING *
        """, (phone, project_id, Json(history or []), Json(meta or {})))
        return dict(cur.fetchone())


def update_chat_session(phone: str, **kwargs) -> Optional[dict]:
    """Update specific fields of a chat session."""
    if not kwargs:
        return get_chat_session(phone)

    set_parts = []
    values = []
    for k, v in kwargs.items():
        if k in ('history', 'meta'):
            set_parts.append(f"{k} = %s")
            values.append(Json(v))
        else:
            set_parts.append(f"{k} = %s")
            values.append(v)

    set_parts.append("last_active = NOW()")
    values.append(phone)

    with get_cursor() as cur:
        cur.execute(f"""
            UPDATE chat_sessions SET {', '.join(set_parts)}
            WHERE phone = %s RETURNING *
        """, values)
        row = cur.fetchone()
        return dict(row) if row else None


def delete_chat_session(phone: str) -> bool:
    """Delete a chat session."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM chat_sessions WHERE phone = %s", (phone,))
        return cur.rowcount > 0


def get_active_chat_sessions(timeout_minutes: int = 60) -> list[dict]:
    """Get all active chat sessions (not timed out)."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM chat_sessions
            WHERE last_active > NOW() - INTERVAL '%s minutes'
        """, (timeout_minutes,))
        return [dict(row) for row in cur.fetchall()]


# ═══════════════════════════════════════════════════════════════════════════
# Identities (JID to canonical phone mapping)
# ═══════════════════════════════════════════════════════════════════════════

def store_identity(jid: str, canonical_phone: str):
    """Store or update a JID to canonical phone mapping."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO identities (jid, canonical_phone)
            VALUES (%s, %s)
            ON CONFLICT (jid) DO UPDATE SET canonical_phone = EXCLUDED.canonical_phone
        """, (jid, canonical_phone))


def save_classification_correction(tenant_id: str, message_text: str, wrong_project: str, correct_project: str):
    """Save a classification correction for future routing.

    Bug #95: pre-fix this INSERT named columns (message_text,
    search_vector, wrong_project, correct_project) that DON'T exist in
    the schema (which has query_text, corrected_project_id, confidence).
    Every INSERT raised silently inside the cursor and the function did
    nothing. Now we use the real columns AND bump confidence on conflict
    so repeated corrections aggregate as votes instead of duplicating.
    The unique index is added idempotently.
    """
    with get_cursor() as cur:
        try:
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "idx_class_corr_uniq "
                "ON classification_corrections "
                "(tenant_id, query_text, corrected_project_id)"
            )
        except Exception:
            pass
        cur.execute("""
            INSERT INTO classification_corrections (tenant_id, query_text, corrected_project_id, confidence)
            VALUES (%s, %s, %s, 1.0)
            ON CONFLICT (tenant_id, query_text, corrected_project_id)
            DO UPDATE SET confidence = classification_corrections.confidence + 0.5,
                          created_at = NOW()
        """, (tenant_id, message_text, correct_project))


def lookup_classification_correction(tenant_id: str, message_text: str) -> Optional[dict]:
    """Find a past correction matching this message. Returns {correct_project, score} or None."""
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT corrected_project_id as correct_project,
                       confidence as score
                FROM classification_corrections
                WHERE tenant_id = %s
                  AND query_text ILIKE %s
                ORDER BY confidence DESC
                LIMIT 1
            """, (tenant_id, f"%{message_text[:100]}%"))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception:
        return None


def lookup_identity(jid: str) -> Optional[str]:
    """Look up the canonical phone for a JID."""
    with get_cursor() as cur:
        cur.execute("SELECT canonical_phone FROM identities WHERE jid = %s", (jid,))
        row = cur.fetchone()
        return row['canonical_phone'] if row else None


# ═══════════════════════════════════════════════════════════════════════════
# Knowledge Base: Fixes, Patterns, Hotspots
# ═══════════════════════════════════════════════════════════════════════════

def record_knowledge_fix(project_id: str, repo: str = '', file_path: str = '',
                         bug_type: str = 'unknown', description: str = '',
                         root_cause: str = '', solution: str = '',
                         lines_changed: int = 0, time_saved_min: int = 45,
                         pr_url: str = '') -> dict:
    """Record a bug fix and update related patterns/hotspots."""
    with get_cursor() as cur:
        # Insert fix record
        cur.execute("""
            INSERT INTO knowledge_fixes
            (project_id, repo, file_path, bug_type, description, root_cause, solution,
             lines_changed, time_saved_min, pr_url)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
        """, (project_id, repo, file_path[:500], bug_type, description[:500],
              root_cause[:1000], solution[:2000], lines_changed, time_saved_min, pr_url))
        fix = dict(cur.fetchone())

        # Update hotspot
        if file_path:
            cur.execute("""
                INSERT INTO knowledge_hotspots (project_id, repo, file_path, fix_count, last_fixed)
                VALUES (%s, %s, %s, 1, NOW())
                ON CONFLICT (project_id, repo, file_path)
                DO UPDATE SET fix_count = knowledge_hotspots.fix_count + 1, last_fixed = NOW()
            """, (project_id, repo, file_path))

        # Update pattern.
        # ── 2026-05-18 (Phase F: F2) ──
        # Pre-fix INSERT used `ON CONFLICT (project_id, pattern_type)
        # WHERE FALSE DO NOTHING` — but there's NO unique/exclusion
        # constraint on (project_id, pattern_type) in the schema
        # (migration 001 added only a regular index). Postgres raises
        # "no unique or exclusion constraint matching the ON CONFLICT
        # specification" on every record_bug_fix call, rolling back
        # the surrounding transaction.
        # Now: idempotent upsert via the "try UPDATE first, INSERT if
        # no rows touched" pattern. Two round-trips in the rare path,
        # zero schema change required.
        if bug_type and bug_type != 'unknown':
            cur.execute("""
                UPDATE knowledge_patterns
                   SET frequency = frequency + 1,
                       last_seen = NOW(),
                       example_pr = %s
                 WHERE project_id = %s AND pattern_type = %s
                RETURNING id
            """, (pr_url, project_id, bug_type))
            if cur.fetchone() is None:
                cur.execute("""
                    INSERT INTO knowledge_patterns (
                        project_id, pattern_type, description,
                        frequency, last_seen, example_pr
                    )
                    VALUES (%s, %s, %s, 1, NOW(), %s)
                """, (project_id, bug_type, description[:200], pr_url))

        return fix


def mark_fix_merged(pr_url: str):
    """Mark a fix as merged."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE knowledge_fixes SET merged_at = NOW() WHERE pr_url = %s
        """, (pr_url,))


def get_project_knowledge(project_id: str) -> dict:
    """Get knowledge summary for a project."""
    with get_cursor() as cur:
        # Get patterns
        cur.execute("""
            SELECT * FROM knowledge_patterns
            WHERE project_id = %s ORDER BY frequency DESC LIMIT 10
        """, (project_id,))
        patterns = [dict(row) for row in cur.fetchall()]

        # Get hotspots
        cur.execute("""
            SELECT * FROM knowledge_hotspots
            WHERE project_id = %s ORDER BY fix_count DESC LIMIT 10
        """, (project_id,))
        hotspots = [dict(row) for row in cur.fetchall()]

        # Get recent fixes
        cur.execute("""
            SELECT * FROM knowledge_fixes
            WHERE project_id = %s ORDER BY created_at DESC LIMIT 5
        """, (project_id,))
        recent_fixes = [dict(row) for row in cur.fetchall()]

        # Get stats
        cur.execute("""
            SELECT COUNT(*) as total_fixes,
                   SUM(lines_changed) as total_lines,
                   SUM(time_saved_min) as total_time_saved
            FROM knowledge_fixes WHERE project_id = %s
        """, (project_id,))
        stats = dict(cur.fetchone())

        return {
            'patterns': patterns,
            'hotspots': hotspots,
            'recent_fixes': recent_fixes,
            'stats': stats
        }


# ═══════════════════════════════════════════════════════════════════════════
# Quality Events and Session Tracking
# ═══════════════════════════════════════════════════════════════════════════

def log_quality_event(event_type: str, phone: str = None, project_id: str = None,
                      data: dict = None, score: float = None, notes: str = None,
                      session_id: str = None):
    """Log a quality event."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO quality_events (event_type, phone, project_id, data, score, notes, session_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (event_type, phone, project_id, Json(data) if data else None, score, notes, session_id))


def get_recent_quality_events(limit: int = 100, event_type: str = None) -> list[dict]:
    """Get recent quality events."""
    with get_cursor() as cur:
        if event_type:
            cur.execute("""
                SELECT * FROM quality_events WHERE event_type = %s
                ORDER BY ts DESC LIMIT %s
            """, (event_type, limit))
        else:
            cur.execute("SELECT * FROM quality_events ORDER BY ts DESC LIMIT %s", (limit,))
        return [dict(row) for row in cur.fetchall()]


def get_quality_stats(hours: int = 24) -> dict:
    """Get quality statistics for the last N hours."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT
                COUNT(*) FILTER (WHERE event_type = 'message') as messages,
                COUNT(*) FILTER (WHERE event_type = 'tool_call') as tool_calls,
                COUNT(*) FILTER (WHERE event_type = 'fix') as fixes,
                COUNT(*) FILTER (WHERE event_type = 'error') as errors,
                AVG(score) FILTER (WHERE score IS NOT NULL) as avg_score
            FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours'
        """, (hours,))
        return dict(cur.fetchone())


# ═══════════════════════════════════════════════════════════════════════════
# Fix Memory (for context injection with full-text search)
# ═══════════════════════════════════════════════════════════════════════════

def save_fix_memory(project_id: str, issue_text: str, fix_summary: str,
                    files_changed: list = None, pr_url: str = None) -> dict:
    """Save a fix to memory with full-text search indexing."""
    search_text = f"{issue_text[:2000]} {fix_summary[:4000]}"
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO fix_memory (project_id, issue_text, fix_summary, files_changed, pr_url, search_vector)
            VALUES (%s, %s, %s, %s, %s, to_tsvector('english', %s))
            RETURNING *
        """, (project_id, issue_text[:2000], fix_summary[:4000],
              Json(files_changed or []), pr_url, search_text))
        return dict(cur.fetchone())


def search_fix_memory(project_id: str, query: str, limit: int = 5) -> list[dict]:
    """Search fix memory using full-text search."""
    import re
    with get_cursor() as cur:
        # Build search query — strip special chars to prevent tsquery syntax errors
        words = re.findall(r'\w+', query)[:10]  # Only alphanumeric words, max 10
        if not words:
            return []
        tsquery = ' & '.join(words)

        try:
            cur.execute("""
                SELECT *, ts_rank(search_vector, to_tsquery('english', %s)) as rank
                FROM fix_memory
                WHERE project_id = %s AND search_vector @@ to_tsquery('english', %s)
                ORDER BY rank DESC
                LIMIT %s
            """, (tsquery, project_id, tsquery, limit))
            return [dict(row) for row in cur.fetchall()]
        except Exception:
            # tsquery parse failure — fall back to ILIKE
            pattern = f"%{words[0]}%"
            cur.execute("""
                SELECT * FROM fix_memory
                WHERE project_id = %s AND (issue_text ILIKE %s OR fix_summary ILIKE %s)
                ORDER BY created_at DESC LIMIT %s
            """, (project_id, pattern, pattern, limit))
            return [dict(row) for row in cur.fetchall()]


def get_recent_fix_memory(project_id: str, limit: int = 5) -> list[dict]:
    """Get recent fixes from memory."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM fix_memory
            WHERE project_id = %s ORDER BY created_at DESC LIMIT %s
        """, (project_id, limit))
        return [dict(row) for row in cur.fetchall()]


# ═══════════════════════════════════════════════════════════════════════════
# Workspace Memory (learns from completed tasks)
# ═══════════════════════════════════════════════════════════════════════════

def save_workspace_memory(
    workspace_id: str, tenant_id: str, project_id: str, project_name: str,
    session_id: str, task_summary: str, root_cause: str, solution: str,
    files_changed: list = None, patterns_learned: list = None, pr_url: str = None,
) -> dict:
    """Save a completed task to workspace memory with full-text search (secret-redacted)."""
    task_summary, root_cause, solution, patterns_learned = _redact_fields(
        task_summary or "", root_cause, solution or "", patterns_learned)
    search_text = f"{task_summary[:1000]} {root_cause or ''}  {solution[:2000]}"
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO workspace_memory
                (workspace_id, tenant_id, project_id, project_name, session_id,
                 task_summary, root_cause, solution, files_changed, patterns_learned,
                 pr_url, search_vector)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_tsvector('english', %s))
            RETURNING *
        """, (workspace_id, tenant_id, project_id, project_name, session_id,
              task_summary[:500], root_cause[:1000] if root_cause else None,
              solution[:2000], Json(files_changed or []),
              Json(patterns_learned or []), pr_url, search_text))
        return dict(cur.fetchone())


def search_workspace_memory(workspace_id: str, query: str, limit: int = 5) -> list[dict]:
    """Search workspace memory using full-text search."""
    with get_cursor() as cur:
        words = query.split()[:10]
        tsquery = ' & '.join(w for w in words if w.isalnum()) if words else ''
        if not tsquery:
            return []
        cur.execute("""
            SELECT *, ts_rank(search_vector, to_tsquery('english', %s)) as rank
            FROM workspace_memory
            WHERE workspace_id = %s AND search_vector @@ to_tsquery('english', %s)
            ORDER BY rank DESC LIMIT %s
        """, (tsquery, workspace_id, tsquery, limit))
        return [dict(row) for row in cur.fetchall()]


def get_workspace_memory_entries(workspace_id: str, limit: int = 50) -> list[dict]:
    """Get the most recent workspace memory entries for MEMORY.md generation."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM workspace_memory
            WHERE workspace_id = %s ORDER BY created_at DESC LIMIT %s
        """, (workspace_id, limit))
        return [dict(row) for row in cur.fetchall()]


def count_workspace_memory(workspace_id: str) -> int:
    """Count total memory entries for a workspace."""
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM workspace_memory WHERE workspace_id = %s", (workspace_id,))
        return cur.fetchone()[0]


def prune_workspace_memory(workspace_id: str, keep: int = 50):
    """Delete oldest entries beyond the keep limit."""
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM workspace_memory
            WHERE workspace_id = %s AND id NOT IN (
                SELECT id FROM workspace_memory
                WHERE workspace_id = %s
                ORDER BY created_at DESC LIMIT %s
            )
        """, (workspace_id, workspace_id, keep))
        deleted = cur.rowcount
        if deleted > 0:
            print(f"[workspace_memory] Pruned {deleted} old entries from {workspace_id}", flush=True)


# ═══════════════════════════════════════════════════════════════════════════
# Workspace/Project/Repo Status Tracking
# ═══════════════════════════════════════════════════════════════════════════

def get_workspace_status(workspace_id: str) -> Optional[dict]:
    """Get workspace status."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM workspace_status WHERE workspace_id = %s", (workspace_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def upsert_workspace_status(workspace_id: str, **kwargs) -> dict:
    """Upsert workspace status."""
    kwargs['workspace_id'] = workspace_id
    kwargs['updated_at'] = datetime.now(timezone.utc)

    columns = list(kwargs.keys())
    values = [Json(v) if isinstance(v, (dict, list)) else v for v in kwargs.values()]

    set_clause = ', '.join([f"{c} = EXCLUDED.{c}" for c in columns if c != 'workspace_id'])

    with get_cursor() as cur:
        cur.execute(f"""
            INSERT INTO workspace_status ({', '.join(columns)})
            VALUES ({', '.join(['%s'] * len(values))})
            ON CONFLICT (workspace_id) DO UPDATE SET {set_clause}
            RETURNING *
        """, values)
        return dict(cur.fetchone())


def get_project_status(project_id: str) -> Optional[dict]:
    """Get project status."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM project_status WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def upsert_project_status(project_id: str, **kwargs) -> dict:
    """Upsert project status."""
    kwargs['project_id'] = project_id
    kwargs['updated_at'] = datetime.now(timezone.utc)

    columns = list(kwargs.keys())
    values = [Json(v) if isinstance(v, (dict, list)) else v for v in kwargs.values()]

    set_clause = ', '.join([f"{c} = EXCLUDED.{c}" for c in columns if c != 'project_id'])

    with get_cursor() as cur:
        cur.execute(f"""
            INSERT INTO project_status ({', '.join(columns)})
            VALUES ({', '.join(['%s'] * len(values))})
            ON CONFLICT (project_id) DO UPDATE SET {set_clause}
            RETURNING *
        """, values)
        return dict(cur.fetchone())


def get_repo_status(project_id: str, repo_name: str) -> Optional[dict]:
    """Get repo status."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM repo_status WHERE project_id = %s AND repo_name = %s
        """, (project_id, repo_name))
        row = cur.fetchone()
        return dict(row) if row else None


def upsert_repo_status(project_id: str, repo_name: str, **kwargs) -> dict:
    """Upsert repo status."""
    kwargs['project_id'] = project_id
    kwargs['repo_name'] = repo_name
    kwargs['updated_at'] = datetime.now(timezone.utc)

    columns = list(kwargs.keys())
    values = [Json(v) if isinstance(v, (dict, list)) else v for v in kwargs.values()]

    set_clause = ', '.join([f"{c} = EXCLUDED.{c}" for c in columns if c not in ('project_id', 'repo_name')])

    with get_cursor() as cur:
        cur.execute(f"""
            INSERT INTO repo_status ({', '.join(columns)})
            VALUES ({', '.join(['%s'] * len(values))})
            ON CONFLICT (project_id, repo_name) DO UPDATE SET {set_clause}
            RETURNING *
        """, values)
        return dict(cur.fetchone())


def get_repos_by_project(project_id: str) -> list[dict]:
    """Get all repo statuses for a project."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM repo_status WHERE project_id = %s", (project_id,))
        return [dict(row) for row in cur.fetchall()]


def get_project_statuses_by_workspace(workspace_id: str) -> list[dict]:
    """Get all project statuses for a workspace."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM project_status WHERE workspace_id = %s", (workspace_id,))
        return [dict(row) for row in cur.fetchall()]


# ═══════════════════════════════════════════════════════════════════════════
# Workflow: State Machine Tasks and Traces
# ═══════════════════════════════════════════════════════════════════════════

def create_workflow_task(task_id: str, phone: str, project_id: str = None,
                         workspace_id: str = None, repo_scope: list = None,
                         task_type: str = "unknown", risk_level: str = "medium",
                         raw_request: str = None, normalized: str = None,
                         data: dict = None) -> dict:
    """Create a new workflow task."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO workflow_tasks
            (task_id, phone, project_id, workspace_id, repo_scope, task_type,
             risk_level, raw_request, normalized, data)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
        """, (task_id, phone, project_id, workspace_id, Json(repo_scope or []),
              task_type, risk_level, raw_request, normalized, Json(data or {})))
        return dict(cur.fetchone())


def get_workflow_task(task_id: str) -> Optional[dict]:
    """Get a workflow task by ID."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM workflow_tasks WHERE task_id = %s", (task_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def update_workflow_task(task_id: str, **kwargs) -> Optional[dict]:
    """Update a workflow task."""
    if not kwargs:
        return get_workflow_task(task_id)

    set_parts = []
    values = []
    for k, v in kwargs.items():
        if k in ('repo_scope', 'data', 'block_info'):
            set_parts.append(f"{k} = %s")
            values.append(Json(v))
        else:
            set_parts.append(f"{k} = %s")
            values.append(v)

    set_parts.append("updated_at = NOW()")
    values.append(task_id)

    with get_cursor() as cur:
        cur.execute(f"""
            UPDATE workflow_tasks SET {', '.join(set_parts)}
            WHERE task_id = %s RETURNING *
        """, values)
        row = cur.fetchone()
        return dict(row) if row else None


def add_workflow_trace(task_id: str, to_state: str, action: str,
                       from_state: str = None, actor: str = "system",
                       reason: str = None, artifacts: dict = None):
    """Add a trace entry for a workflow task."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO workflow_traces
            (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (task_id, from_state, to_state, actor, action, reason,
              Json(artifacts) if artifacts else None))


def get_workflow_traces(task_id: str) -> list[dict]:
    """Get all traces for a workflow task."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM workflow_traces WHERE task_id = %s ORDER BY timestamp
        """, (task_id,))
        return [dict(row) for row in cur.fetchall()]


def save_workflow_payload(task_id: str, state: str, payload: dict):
    """Save a state payload snapshot."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO workflow_payloads (task_id, state, payload)
            VALUES (%s, %s, %s)
        """, (task_id, state, Json(payload)))


def get_workflow_payloads(task_id: str) -> list[dict]:
    """Get all payloads for a workflow task."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM workflow_payloads WHERE task_id = %s ORDER BY created_at
        """, (task_id,))
        return [dict(row) for row in cur.fetchall()]


def list_pending_pushes(max_attempts: int = 5, limit: int = 20,
                        older_than_seconds: int = 60) -> list[dict]:
    """Fetch push_pending rows that haven't exceeded the retry cap and
    aren't too fresh (so we don't race a still-in-flight save)."""
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT id, task_id, state, payload, created_at
                FROM workflow_payloads
                WHERE state = 'push_pending'
                  AND (payload->>'attempts')::int < %s
                  AND created_at < NOW() - (%s || ' seconds')::interval
                ORDER BY created_at
                LIMIT %s
            """, (max_attempts, older_than_seconds, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[pending_push] list failed: {e}", flush=True)
        return []


def update_pending_push(row_id: int, state: str, patch: dict) -> None:
    """Update a workflow_payloads row: set state and merge `patch` into
    the existing payload JSONB."""
    try:
        with get_cursor() as cur:
            cur.execute("""
                UPDATE workflow_payloads
                SET state = %s,
                    payload = payload || %s::jsonb
                WHERE id = %s
            """, (state, Json(patch), row_id))
    except Exception as e:
        print(f"[pending_push] update({row_id}) failed: {e}", flush=True)


# ═══════════════════════════════════════════════════════════════════════════
# Background Task Queue
# ═══════════════════════════════════════════════════════════════════════════

def enqueue_task(task_type: str, payload: dict, priority: int = 0) -> dict:
    """Add a task to the background queue."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO task_queue (task_type, payload, priority)
            VALUES (%s, %s, %s)
            RETURNING *
        """, (task_type, Json(payload), priority))
        return dict(cur.fetchone())


def get_next_queued_task() -> Optional[dict]:
    """Get and lock the next pending task."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE task_queue SET status = 'running', started_at = NOW()
            WHERE id = (
                SELECT id FROM task_queue
                WHERE status = 'pending'
                ORDER BY priority DESC, created_at
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            RETURNING *
        """)
        row = cur.fetchone()
        return dict(row) if row else None


def complete_queued_task(task_id: int, error: str = None):
    """Mark a queued task as completed."""
    status = 'failed' if error else 'completed'
    with get_cursor() as cur:
        cur.execute("""
            UPDATE task_queue SET status = %s, error = %s, completed_at = NOW()
            WHERE id = %s
        """, (status, error, task_id))


def retry_queued_task(task_id: int, error: str = None):
    """Retry a failed task or mark as failed if max retries exceeded."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE task_queue SET
                retries = retries + 1,
                status = CASE WHEN retries + 1 >= max_retries THEN 'failed' ELSE 'pending' END,
                error = %s,
                started_at = NULL
            WHERE id = %s
        """, (error, task_id))


# ═══════════════════════════════════════════════════════════════════════════
# Migration helper - import from JSON files
# ═══════════════════════════════════════════════════════════════════════════

def migrate_from_json(data_dir: str = "data"):
    """One-time migration from JSON files to PostgreSQL.

    Bug #45: pre-fix this had no path traversal guard. If data_dir came
    from user input (admin endpoint, etc.), `..` traversal could read
    arbitrary files. Now we resolve data_dir and refuse names that aren't
    plain identifiers (no path separators, no `..`).
    """
    from pathlib import Path

    data_path = Path(data_dir).resolve()

    def load_json_file(name: str) -> dict:
        # Refuse anything that isn't a simple identifier — no slashes,
        # no parents, no NULs.
        if not name or "/" in name or "\\" in name or ".." in name or "\x00" in name:
            raise ValueError(f"migrate_from_json: refusing unsafe name {name!r}")
        fpath = (data_path / f"{name}.json").resolve()
        # Final resolved path must still live under data_path.
        try:
            fpath.relative_to(data_path)
        except ValueError:
            raise ValueError(
                f"migrate_from_json: {name!r} resolves outside {data_path}"
            )
        if fpath.exists():
            with open(fpath) as f:
                return json.load(f)
        return {}

    print("[migration] Starting JSON to PostgreSQL migration...")

    # 1. Migrate tenants
    tenants = load_json_file("tenants")
    for tid, t in tenants.items():
        try:
            existing = get_tenant(tid)
            if not existing:
                create_tenant({"id": tid, **t})
                print(f"  [+] Tenant: {tid}")
        except Exception as e:
            print(f"  [!] Tenant {tid} failed: {e}")

    # 2. Migrate users
    users = load_json_file("users")
    for uid, u in users.items():
        try:
            existing = get_user(uid)
            if not existing:
                create_user({"id": uid, **u})
                print(f"  [+] User: {uid}")
        except Exception as e:
            print(f"  [!] User {uid} failed: {e}")

    # 3. Migrate workspaces
    workspaces = load_json_file("workspaces")
    for wid, w in workspaces.items():
        try:
            existing = get_workspace(wid)
            if not existing:
                create_workspace({"id": wid, **w})
                print(f"  [+] Workspace: {wid}")
        except Exception as e:
            print(f"  [!] Workspace {wid} failed: {e}")

    # 4. Migrate projects
    projects = load_json_file("projects")
    for pid, p in projects.items():
        try:
            existing = get_project(pid)
            if not existing:
                create_project({"id": pid, **p})
                print(f"  [+] Project: {pid}")
        except Exception as e:
            print(f"  [!] Project {pid} failed: {e}")

    # 5. Migrate memberships
    memberships = load_json_file("memberships")
    for uid, project_ids in memberships.items():
        for pid in project_ids:
            try:
                # Get tenant from project
                proj = get_project(pid)
                tenant_id = proj.get("tenant_id") if proj else None
                add_membership(uid, pid, tenant_id)
                print(f"  [+] Membership: {uid} -> {pid}")
            except Exception as e:
                if "duplicate" not in str(e).lower():
                    print(f"  [!] Membership {uid}->{pid} failed: {e}")

    print("[migration] Complete!")


# ═══════════════════════════════════════════════════════════════════════════
# Inbound message WAL
# ═══════════════════════════════════════════════════════════════════════════
#
# Every /message POST that passes basic validation is persisted here before
# any downstream processing (classification, session creation, entity
# wiring). If the handler crashes or the container dies, the row stays
# with processed_at=NULL and the recovery sweep replays it on the next
# boot. Routing through the usual handler is idempotent because
# create_v2_session is atomic per-phone.

def wal_inbound(phone: str, text: str, channel: str = "web",
                chat_id: Optional[str] = None,
                action: Optional[str] = None,
                session_id: Optional[str] = None) -> Optional[int]:
    """Persist an inbound message. Returns the row id, or None on failure.
    Never raises — a WAL write failure must not drop the message entirely,
    so the caller can still try to process it live; this just means
    recovery won't be able to replay it.

    Bug #6: pre-fix this only persisted (phone, text, channel, chat_id).
    Button clicks carry (action, session_id) for deterministic dispatch
    via action_dispatch.is_button_action — replay without those drops the
    button into the emoji-heuristic path. Now persisted; the migration
    block below adds the columns idempotently.
    """
    # Idempotent column add — ONCE per process, lock_timeout'd (2026-10-20:
    # a per-message ALTER TABLE could freeze ingress behind a table lock).
    from db_wal_schema import ensure_wal_columns
    ensure_wal_columns(get_cursor)
    try:
        with get_cursor() as cur:
            cur.execute(
                "INSERT INTO inbound_messages "
                "(phone, text, channel, chat_id, action, session_id) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (phone, text, channel, chat_id or phone, action, session_id),
            )
            row = cur.fetchone()
            return int(row["id"]) if row else None
    except Exception as e:
        print(f"[wal] inbound write failed: {e}", flush=True)
        return None


def wal_mark_processed(inbound_id: int) -> None:
    """Mark an inbound message as fully processed."""
    if not inbound_id:
        return
    try:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE inbound_messages SET processed_at = NOW() WHERE id = %s",
                (inbound_id,),
            )
    except Exception as e:
        print(f"[wal] mark_processed({inbound_id}) failed: {e}", flush=True)


def wal_mark_error(inbound_id: int, error: str) -> None:
    """Record a processing error against an inbound row (leaves processed_at NULL
    so recovery still picks it up on the next sweep, up to attempts cap)."""
    if not inbound_id:
        return
    try:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE inbound_messages SET attempts = attempts + 1, "
                "last_error = %s WHERE id = %s",
                (error[:500], inbound_id),
            )
    except Exception as e:
        print(f"[wal] mark_error({inbound_id}) failed: {e}", flush=True)


def wal_fetch_unprocessed(max_age_seconds: int = 120,
                          max_attempts: int = 5,
                          limit: int = 50,
                          stale_after_seconds: int = 600) -> list[dict]:
    """Fetch inbound rows that were never marked processed.

    Returns only rows that are:
      - older than max_age_seconds (so we don't race live processing
        of a row still in-flight)
      - YOUNGER than stale_after_seconds (default 10 min — a message
        more than 10 min old is no longer relevant; replaying it
        would clone an abandoned task)
      - under attempts cap (so a permanently broken row doesn't loop)

    Pre-2026-04-27 the function had no upper-age bound. A row poisoned
    by a code regression (e.g. NameError) would keep being replayed
    for hours — every replay creating a new session for a task the
    user had long since cancelled. The 10-min ceiling caps the blast
    radius. Rows past stale_after are auto-marked processed by
    `wal_mark_stale_rows` (separate sweep) so they stop being scanned.
    """
    try:
        with get_cursor() as cur:
            cur.execute(
                "SELECT id, phone, text, channel, chat_id, received_at, attempts, "
                "       action, session_id "
                "FROM inbound_messages "
                "WHERE processed_at IS NULL "
                "  AND received_at < NOW() - (%s || ' seconds')::interval "
                "  AND received_at >= NOW() - (%s || ' seconds')::interval "
                "  AND attempts < %s "
                "ORDER BY received_at "
                "LIMIT %s",
                (max_age_seconds, stale_after_seconds, max_attempts, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[wal] fetch_unprocessed failed: {e}", flush=True)
        return []


def wal_mark_stale_rows(stale_after_seconds: int = 600) -> int:
    """Mark unprocessed WAL rows older than `stale_after_seconds` as
    processed-stale. Prevents zombie replay of abandoned messages.

    Called periodically by the recovery sweep. Records `last_error`
    so operators can audit which rows were abandoned and why.
    Returns the count of rows marked.
    """
    try:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE inbound_messages "
                "SET processed_at = NOW(), "
                "    last_error = COALESCE(last_error, '') || ' [auto-marked stale by recovery sweep]' "
                "WHERE processed_at IS NULL "
                "  AND received_at < NOW() - (%s || ' seconds')::interval",
                (stale_after_seconds,),
            )
            return cur.rowcount
    except Exception as e:
        print(f"[wal] mark_stale_rows failed: {e}", flush=True)
        return 0


# ═══════════════════════════════════════════════════════════════════════════
# V2 Sessions
# ═══════════════════════════════════════════════════════════════════════════

def get_stuck_v2_sessions(
    stuck_minutes: int = 2,
    max_stuck_minutes: int = 360,
    limit: int = 100,
) -> list[dict]:
    """Return sessions that are in a background/transient state but whose
    updated_at is older than stuck_minutes. These are candidates for
    "stuck" surfacing — they haven't emitted a heartbeat (tool call,
    state transition, chunk send) recently.

    Why the upper bound (max_stuck_minutes): after 6 hours the recovery
    sweep already takes care of terminal-failing them, so there's no
    point surfacing them as "stuck" on the dashboard anymore. Keep the
    list focused on the actionable window (2 min – 6 h).

    Interactive states (pending_*_approval, waiting_for_*) are
    EXCLUDED — those sessions are legitimately idle waiting for the
    user. Only background states that should be making progress.
    """
    _background_states = (
        "analyzing", "executing", "planning", "active",
        "sprint_breaking_down", "sprint_executing",
    )
    try:
        with get_cursor() as cur:
            placeholders = ",".join(["%s"] * len(_background_states))
            cur.execute(
                f"""
                SELECT id, phone, tenant_id, state, project_id, channel,
                       created_at, updated_at,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS stuck_seconds
                FROM v2_sessions
                WHERE state IN ({placeholders})
                  AND updated_at < NOW() - (%s || ' minutes')::interval
                  AND updated_at > NOW() - (%s || ' minutes')::interval
                ORDER BY updated_at
                LIMIT %s
                """,
                (*_background_states, stuck_minutes, max_stuck_minutes, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[stuck_sessions] query failed: {e}", flush=True)
        return []


def heartbeat_v2_session(session_id: str) -> None:
    """Bump updated_at without changing any other field. Long-running
    stages call this whenever they make progress so get_stuck_v2_sessions
    doesn't flag them. Never raises.

    Bug #89: heartbeat failures used to be print()-only. They now also
    bump a metric so dashboards can see a sustained heartbeat-failure
    rate (DB down, deadlock) instead of waiting for users to complain
    about being mis-flagged stuck.
    """
    if not session_id:
        return
    try:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE v2_sessions SET updated_at = NOW() WHERE id = %s",
                (session_id,),
            )
    except Exception as e:
        print(f"[heartbeat] failed for {session_id[:8]}: {e}", flush=True)
        try:
            from observability.metrics import heartbeat_failures_total
            heartbeat_failures_total.inc()
        except Exception:
            pass


def get_active_v2_session(phone: str, tenant_id: str = None) -> Optional[dict]:
    """Get the active v2 session where this phone is owner, handler, or contributor.

    Bug #133: pre-fix passing phone="" matched any row that happened to
    have phone="" (legacy bad data) and returned someone else's session.
    Refuse to query without a real phone. W1/S3: tenant_id REQUIRED, else None
    (fail closed, logged) — security/v2_tenant_scope.py."""
    if not phone or not phone.strip():
        return None
    if not tenant_id:
        from security.v2_tenant_scope import log_missing_tenant
        log_missing_tenant("db.get_active_v2_session", phone)
        return None
    _xf, _xp = __import__("v2.session_isolation", fromlist=["_"]).active_filter()  # this Slack thread only
    with get_cursor() as cur:
        cur.execute(f"""
            SELECT * FROM v2_sessions
            WHERE state NOT IN ('completed', 'expired', 'failed', 'cancelled', 'closed')
              AND tenant_id = %s
              AND (phone = %s OR owner_phone = %s OR %s = ANY(contributors)){_xf}
            ORDER BY created_at DESC
            LIMIT 1
        """, (tenant_id, phone, phone, phone, *_xp))
        row = cur.fetchone()
        return dict(row) if row else None


def create_v2_session(phone: str, tenant_id: str = None, workspace_id: str = None,
                      channel: str = "web", chat_id: str = "") -> dict:
    """Create a new v2 session or return existing active one (atomic).

    Prevents duplicate sessions from concurrent messages by checking for
    an active session inside the same transaction. W1/S3: tenant-scoped probe;
    tenant_id REQUIRED (ValueError, logged) — it returned other tenants' rows."""
    import uuid

    from security.v2_tenant_scope import require_tenant
    require_tenant("db.create_v2_session", phone, tenant_id)
    _xw, _xp, _xcols = __import__("v2.session_isolation", fromlist=["_"]).create_scope(channel, chat_id)
    try:
        with get_cursor() as cur:
            cur.execute(f"""
                SELECT * FROM v2_sessions
                WHERE tenant_id = %s AND phone = %s
                  AND state NOT IN ('completed', 'expired', 'failed', 'cancelled', 'closed'){_xw}
                ORDER BY created_at DESC
                LIMIT 1
            """, (tenant_id, phone, *_xp))
            existing = cur.fetchone()
            if existing:
                return dict(existing)

            session_id = str(uuid.uuid4())
            # Explicit state='intake' (never the schema default 'active', which
            # no state machine knows → false "open task" prompts). The
            # orchestrator moves it on within the same request; a session that
            # dies in 'intake' is treated as 'needs a new session'.
            cur.execute("""
                INSERT INTO v2_sessions (id, phone, tenant_id, workspace_id, channel, chat_id, owner_phone, contributors, state, thread_ts, data)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
            """, (session_id, phone, tenant_id, workspace_id, channel, chat_id, phone, [phone], "intake",
                  _xcols.get("thread_ts"), Json(_xcols.get("data") or {})))
            return dict(cur.fetchone())
    except _pg_errors.UniqueViolation:  # week-3 item 9 (B6): lost the create race
        import session_guard as _sg  # (088 unique index) → return the winner's row
        return _sg.create_race_winner(tenant_id, phone, channel, chat_id)


_V2_SESSION_COLUMNS = frozenset({
    "state", "project_id", "task_id", "context_summary", "project_detection",
    "channel", "chat_id", "roi_data", "pinned_sha", "reviewer_phone",
    "tenant_id", "workspace_id", "linked_tasks", "files_changed",
    "parent_session_id", "owner_phone", "contributors", "thread_ts",
    "data",
    # 023: NULL = user-facing payload for current state has not been
    # delivered yet (recovery sweep replays on boot). Set to now() once
    # the orchestrator has successfully chunk-sent the payload.
    "delivered_at",
})


_V2_SESSION_MERGE_JSON_COLUMNS = {"data", "roi_data"}


def _deep_merge_dicts(base: dict, overlay: dict) -> dict:
    """Recursively merge overlay into base. Non-dict values in overlay
    replace base. Used by update_v2_session to safely merge nested
    JSON columns (e.g. data.ctx.pipeline_stage stays alongside a
    concurrent data.ctx.executing_milestone_ids write).

    Bug #10: pre-fix the SQL `||` operator did a SHALLOW merge only.
    A writer setting data={'ctx': {'pipeline_stage': 'planning'}} and
    a concurrent writer setting data={'ctx': {'milestone_ids': [...]}}
    would clobber each other's ctx contents — only the last writer's
    ctx survived because top-level `||` replaced the whole sub-object.
    """
    if not isinstance(base, dict):
        return dict(overlay) if isinstance(overlay, dict) else overlay
    if not isinstance(overlay, dict):
        return overlay
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dicts(out[k], v)
        else:
            out[k] = v
    return out


def update_v2_session(session_id: str, **kwargs) -> Optional[dict]:
    """Update any fields on a v2 session, sets updated_at=NOW().

    Bug #38: pre-fix unknown columns were silently dropped with a print()
    warning. Now we raise ValueError so callers can't typo a field name
    and have the value silently disappear.

    Bug #10: for jsonb columns in `_V2_SESSION_MERGE_JSON_COLUMNS`, we
    now do a RECURSIVE deep merge via SELECT FOR UPDATE + Python merge
    + UPDATE in the same transaction. Pre-fix the SQL `||` operator was
    a shallow top-level merge — concurrent writers updating different
    keys inside `data.ctx` clobbered each other.
    """
    kwargs = __import__("v2.session_isolation", fromlist=["_"]).guard_chat_write(session_id, kwargs)  # write-once
    if not kwargs:
        return get_by_id("v2_sessions", session_id)

    # Validate all columns up front (bug #38: fail-loud instead of silent drop).
    unknown = [k for k in kwargs if k not in _V2_SESSION_COLUMNS]
    if unknown:
        raise ValueError(
            f"update_v2_session: unknown column(s) {unknown}; "
            f"known columns: {sorted(_V2_SESSION_COLUMNS)}"
        )

    # If caller is updating any deep-merge JSON column, do it inside a
    # SELECT FOR UPDATE → Python deep-merge → UPDATE transaction so
    # concurrent ctx sub-key writes don't clobber each other.
    deep_merge_keys = {
        k for k, v in kwargs.items()
        if k in _V2_SESSION_MERGE_JSON_COLUMNS and isinstance(v, dict)
    }
    _overlays = {k: kwargs[k] for k in deep_merge_keys}  # merged INSIDE the UPDATE tx (Phase 8)

    set_parts: list[str] = []
    values: list = []
    _val_idx: dict = {}
    for k, v in kwargs.items():
        if isinstance(v, (dict, list)):
            set_parts.append(f"{k} = %s")
            _val_idx[k] = len(values)
            values.append(Json(v))
        else:
            set_parts.append(f"{k} = %s")
            values.append(v)

    if not set_parts:
        return get_by_id("v2_sessions", session_id)

    set_parts.append("updated_at = NOW()")

    # ── 2026-06-03 fix: auto-stamp completed_at on terminal state ──
    # The customer ROI dashboard query reads
    #   WHERE state='completed' AND completed_at >= <since>
    # Pre-fix, only `db.close_v2_session()` set `completed_at`. But the
    # spec-pipeline finalize path (spec_pipeline_v2.py:5330) flips state
    # via `session_manager.update(sid, state='completed')` which routes
    # through this function — it sets `state` but never touches
    # `completed_at`. Result: 83 completed sessions on prod with
    # `completed_at = NULL`, the ROI query returns 0 rows, every
    # customer dashboard shows zeros.
    #
    # Fix here (not at every call site): when the update flips state
    # into a terminal value AND completed_at hasn't been explicitly
    # passed in this call, set it to NOW(). Same logic applies for
    # 'failed' / 'cancelled' / 'expired' — they're all closed states
    # and the dashboard's "task happened" math should count them.
    # We use `completed_at = COALESCE(completed_at, NOW())` so a
    # session that's already been closed once doesn't get its
    # completed_at clobbered if a follow-up update reuses the same
    # terminal state (e.g. cancelled then re-cancelled).
    _state_val = kwargs.get("state")
    if (
        _state_val in ("completed", "failed", "cancelled", "expired")
        and "completed_at" not in kwargs
    ):
        set_parts.append("completed_at = COALESCE(completed_at, NOW())")

    set_clause = ", ".join(set_parts)
    values.append(session_id)

    import session_guard as _sg  # week-3 item 9 (B8): no terminal→active resurrection
    _cas_where = _sg.cas_guard_sql(session_id, _state_val)
    with get_cursor() as cur:
        # Lock + merge + write in ONE transaction: the old 2-transaction version
        # released the lock before the UPDATE and clobbered concurrent writers
        # (S-DZ9J82: a parked question vanished). Phase 8.
        if deep_merge_keys:
            cur.execute("SELECT * FROM v2_sessions WHERE id = %s FOR UPDATE", (session_id,))
            existing = cur.fetchone()
            if not existing:
                return None
            for k in deep_merge_keys:
                base = dict(existing).get(k) or {}
                base = json.loads(base) if isinstance(base, str) else base
                values[_val_idx[k]] = Json(_deep_merge_dicts(base if isinstance(base, dict) else {}, _overlays[k]))
        cur.execute(
            f"UPDATE v2_sessions SET {set_clause} WHERE id = %s{_cas_where} RETURNING *",
            values,
        )
        row = cur.fetchone()
    if row:
        return dict(row)
    return _sg.cas_rejected(session_id, _state_val) if _cas_where else None


def append_v2_session_message(session_id: str, role: str, text: str) -> Optional[dict]:
    """Append a message to the session's messages array and extend expiry."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE v2_sessions
            SET messages = messages || %s::jsonb,
                updated_at = NOW(),
                expires_at = NOW() + INTERVAL '30 minutes'
            WHERE id = %s
            RETURNING *
        """, (Json({"role": role, "text": text, "ts": datetime.now(timezone.utc).isoformat()}), session_id))
        row = cur.fetchone()
        return dict(row) if row else None


def close_v2_session(session_id: str, reason: str = "completed") -> Optional[dict]:
    """Close a v2 session by setting its state to the given reason."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE v2_sessions
            SET state = %s, updated_at = NOW(), completed_at = NOW()
            WHERE id = %s
            RETURNING *
        """, (reason, session_id))
        row = cur.fetchone()
        return dict(row) if row else None


def get_v2_session_by_id(session_id: str) -> Optional[dict]:
    """Get a session by its ID (any state)."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM v2_sessions WHERE id = %s", (session_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def expire_stale_v2_sessions() -> int:
    """Mark expired sessions. Returns the number of sessions expired.

    DISABLED by default since 2026-04-27 (production incident).
.

    Founder rule: NO time-based auto-termination of tasks. A session lives
    until the user (or a real terminal transition like PR merged / cancel)
    closes it. Pre-2026-04-27 this function was killing parked-approval
    sessions after 30 min of idle (the dropped 30-minute default TTL).
    The kill was silent: user would type ✅ after, find no active session,
    and the bare emoji would be fed to the spec generator as a fresh task
    → fake spec like "user sent a checkmark with no actionable request."

    The body is preserved so an operator can re-enable the sweep for a
    one-off cleanup, but the default is OFF.
    """
    with get_cursor() as cur:
        # Bug #29: pre-fix `intake` / `classifying` / `waiting_for_handler`
        # were not in the exclusion list — when auto-kill-enabled true
        # is flipped for an incident, brand-new sessions in `intake` (the
        # brief moment after creation, before the orchestrator advances
        # them) would get expired and the user's request lost.
        cur.execute("""
            UPDATE v2_sessions
            SET state = 'expired', updated_at = NOW()
            WHERE expires_at IS NOT NULL
              AND expires_at < NOW()
              AND state NOT IN (
                'completed', 'expired', 'failed', 'cancelled', 'closed',
                'intake', 'classifying',
                'waiting_for_handler',
                'analyzing', 'planning', 'executing',
                'spec_generating',
                'spec_pending_approval', 'spec_pending_confirmation',
                'spec_todos_pending_approval', 'spec_todos_pending_confirmation',
                'spec_plans_pending_approval', 'spec_plans_pending_confirmation',
                'spec_analyzing_todos', 'spec_planning_milestones',
                'spec_executing_parallel',
                'waiting_for_continue_or_new'
              )
        """)
        return cur.rowcount


# ═══════════════════════════════════════════════════════════════════════════
# Error Telemetry
# ═══════════════════════════════════════════════════════════════════════════

def log_error(
    component: str,
    error_type: str,
    message: str = "",
    stack_trace: str = "",
    session_id: str = "",
    context: dict = None,
) -> None:
    """Log a structured error to the error_log table + in-memory buffer. Never raises."""
    # In-memory buffer (instant access via /status)
    try:
        from v2.orchestration.background_utils import _log_error_to_buffer
        _log_error_to_buffer(component, f"{error_type}: {message[:100]}", session_id)
    except Exception:
        pass

    # DB persistence
    try:
        with get_cursor() as cur:
            cur.execute("""
                INSERT INTO error_log (session_id, component, error_type, message, stack_trace, context)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (session_id, component, error_type, message[:2000], stack_trace[:5000], Json(context or {})))
    except Exception:
        pass  # Error logging must never crash the app


def log_llm_decision(
    kind: str,
    task_type: str,
    model: str,
    provider: str = "",
    decision: dict = None,
    confidence: float = 0.0,
    prompt_preview: str = "",
    response_raw: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    latency_ms: int = 0,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    escalated: bool = False,
    error: str = "",
) -> None:
    """Persist one brain/gate decision to llm_decisions (secret-redacted). Never raises.
    Called from v2/brain.py on every decide(); pure telemetry, never read on the request path."""
    try:
        prompt_preview, response_raw, error, decision = _redact_fields(prompt_preview, response_raw, error, decision)
        # Auto-compute cost when caller passes 0 (most callers do —
        # they have tokens but not pricing math).
        if not cost_usd and (input_tokens or output_tokens):
            cost_usd = compute_cost_usd(model, input_tokens, output_tokens)
        with get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_decisions (
                    session_id, phone, tenant_id, kind, task_type, model,
                    provider, prompt_preview, response_raw, decision,
                    confidence, escalated, input_tokens, output_tokens,
                    cost_usd, latency_ms, error
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s
                )
                """,
                (
                    session_id, phone, tenant_id, kind, task_type, model,
                    provider, (prompt_preview or "")[:4000],
                    (response_raw or "")[:8000],
                    Json(decision or {}),
                    float(confidence or 0),
                    bool(escalated),
                    int(input_tokens or 0),
                    int(output_tokens or 0),
                    float(cost_usd or 0),
                    int(latency_ms or 0),
                    (error or "")[:2000],
                ),
            )
    except Exception:
        pass  # Telemetry must never crash the app


# ─────────────────────────────────────────────────────────────────────
# Cost / pricing — admin Costs panel
# ─────────────────────────────────────────────────────────────────────

# Tiny in-process price cache. Pricing rows change rarely (operator
# edits via admin UI), so a 60s TTL is fine and saves a DB hit on every
# token_usage / llm_decisions write.
_pricing_cache: dict[str, dict] = {}
_pricing_cache_at: float = 0.0
_PRICING_TTL_S = 60.0


def _load_pricing() -> dict[str, dict]:
    """Refresh _pricing_cache from model_pricing if stale.

    Cache shape (post-053 provider registry):
      key: "{provider_id}::{model_id}" — exact match
      key: model_id                    — first-seen alias for legacy
                                         callers that don't know
                                         provider_id. Filled only when
                                         no entry exists yet, so a
                                         legacy lookup picks ONE row
                                         deterministically (the first
                                         provider that priced this
                                         model). New callers should
                                         pass provider_id for the
                                         disambiguated path.
    """
    global _pricing_cache, _pricing_cache_at
    if _mod_time.time() - _pricing_cache_at < _PRICING_TTL_S and _pricing_cache:
        return _pricing_cache
    try:
        with get_cursor() as cur:
            cur.execute("SELECT * FROM model_pricing ORDER BY provider_id, model_id")  # + 103 tier_* cols
            new_cache: dict[str, dict] = {}
            for r in cur.fetchall():
                row = dict(r)
                pid = row.get("provider_id") or ""
                mid = row.get("model_id") or ""
                if pid and mid:
                    new_cache[f"{pid}::{mid}"] = row
                # First-seen-wins legacy alias keyed by model_id alone.
                if mid and mid not in new_cache:
                    new_cache[mid] = row
            _pricing_cache = new_cache
            _pricing_cache_at = _mod_time.time()
    except Exception as e:
        print(f"[pricing] load failed: {e}", flush=True)
    return _pricing_cache


def compute_cost_usd(model: str, input_tokens: int, output_tokens: int,
                     cache_read_tokens: int = 0,
                     cache_creation_tokens: int = 0,
                     provider_id: str = "") -> float:
    """Compute USD cost for one LLM call. Looks up rates in model_pricing.
    Strips the `bedrock/` provider prefix if present so callers can pass
    either form. Returns 0.0 when the model is unknown — log+continue.

    `provider_id` (optional): when set, looks up the exact
    `(provider_id, model_id)` row. When empty, falls back to the
    legacy model_id-only alias the cache populates on first-seen, so
    pre-053 callers keep working with no signature break.

    Anthropic prompt-caching pricing model:
      * Cache READS  → cache_read_per_1m_usd (~10% of base input rate).
      * Cache WRITES → cache_write_per_1m_usd when set (the model's REAL
                       rate — e.g. Sonnet 5's $2.744/1M is 1.372× input,
                       NOT 1.25×), else 1.25× base input rate (the
                       Anthropic list surcharge). Backward-compatible:
                       models without the column keep the 1.25× behavior.
      * Regular input (no cache) → input_per_1m_usd.

    `input_tokens` from Bedrock USAGE is the FULL prompt size including
    cache hits. To avoid double-counting, callers should pass the
    NON-cached portion of input plus the cache_* tokens separately.
    LiteLLM with Anthropic returns:
       prompt_tokens                  = total prompt size
       cache_read_input_tokens        = portion served from cache
       cache_creation_input_tokens    = portion newly written to cache
    so non_cached = prompt_tokens - cache_read - cache_creation.
    """
    if not model:
        return 0.0
    key = model.split("/", 1)[1] if "/" in model else model
    prices = _load_pricing()
    p = None
    if provider_id:
        p = prices.get(f"{provider_id}::{key}")
    if not p:
        p = prices.get(key)
    if not p:
        return 0.0
    in_rate = float(p.get("input_per_1m_usd") or 0)
    out_rate = float(p.get("output_per_1m_usd") or 0)
    cache_read_rate = float(p.get("cache_read_per_1m_usd") or 0)
    # Cache creation: use the model's REAL cache_write_per_1m_usd when the
    # operator/seed configured one (Sonnet 5's is $2.744/1M = 1.372× input,
    # not 1.25×). Absent/0 → fall back to the Anthropic list surcharge of
    # 1.25× input, so every other model keeps its prior behavior.
    cache_write_rate = float(p.get("cache_write_per_1m_usd") or 0)
    cache_create_rate = cache_write_rate if cache_write_rate > 0 else in_rate * 1.25
    from cost.pricing import tier_rates_usd  # noqa: PLC0415 — prompt-size tier (103); input here is NON-cached
    in_rate, out_rate, cache_read_rate, cache_create_rate = tier_rates_usd(model, int(input_tokens or 0) + int(
        cache_read_tokens or 0) + int(cache_creation_tokens or 0), (in_rate, out_rate, cache_read_rate, cache_create_rate), provider_id)
    return (
        (int(input_tokens or 0) / 1_000_000.0) * in_rate
        + (int(output_tokens or 0) / 1_000_000.0) * out_rate
        + (int(cache_read_tokens or 0) / 1_000_000.0) * cache_read_rate
        + (int(cache_creation_tokens or 0) / 1_000_000.0) * cache_create_rate
    )


def log_token_usage(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    rounds: int = 0,
    session_id: str = "",
    spec_id: str = "",
    tenant_id: str = "",
    phone: str = "",
    project_id: str = "",
    stage: str = "",
    provider: str = "bedrock",
    request_id: str = "",
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> None:
    """Insert one row into token_usage with auto-computed cost_usd.
    Use for agentic stages (analysis / planning / execution) where the
    metric is one-row-per-engine-loop. For brain/gate calls use
    log_llm_decision instead. Never raises.

    cost_usd is computed via compute_cost_usd() at write time and cached
    on the row so historical figures don't shift if rates change later.

    `input_tokens` here is the NON-cached portion of input (prompt_tokens
    minus cache_read minus cache_creation). Anthropic Bedrock returns
    cache_creation_input_tokens / cache_read_input_tokens on usage —
    the engine subtracts those before calling us so we don't double-bill.
    """
    try:
        # If caller passed full prompt_tokens AND cache splits, subtract
        # cache portions to get the truly fresh input. Defensive — most
        # callers should already pass the non-cached portion.
        non_cached_in = max(
            0,
            int(input_tokens or 0)
            - int(cache_creation_tokens or 0)
            - int(cache_read_tokens or 0),
        )
        cost = compute_cost_usd(
            model,
            non_cached_in,
            output_tokens,
            cache_read_tokens=int(cache_read_tokens or 0),
            cache_creation_tokens=int(cache_creation_tokens or 0),
        )
        with get_cursor() as cur:
            cur.execute(
                "INSERT INTO token_usage "
                "(project_id, phone, request_id, model, input_tokens, output_tokens, "
                " total_tokens, cost_usd, rounds, session_id, spec_id, tenant_id, "
                " stage, provider) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    project_id, phone, request_id, model,
                    int(input_tokens or 0), int(output_tokens or 0),
                    int((input_tokens or 0) + (output_tokens or 0)),
                    float(cost),
                    int(rounds or 0),
                    session_id, spec_id, tenant_id, stage, provider,
                ),
            )
    except Exception as e:
        print(f"[token_usage] insert failed: {e}", flush=True)


def get_recent_errors(limit: int = 50, component: str = None, error_type: str = None) -> list[dict]:
    """Get recent errors for the admin dashboard."""
    with get_cursor() as cur:
        conditions = []
        params = []
        if component:
            conditions.append("component = %s")
            params.append(component)
        if error_type:
            conditions.append("error_type = %s")
            params.append(error_type)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        cur.execute(f"SELECT * FROM error_log {where} ORDER BY created_at DESC LIMIT %s", params)
        return [dict(r) for r in cur.fetchall()]


def get_error_stats(hours: int = 24) -> dict:
    """Get error counts by component and type for the last N hours."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT component, error_type, COUNT(*) as count
            FROM error_log
            WHERE created_at > NOW() - INTERVAL '1 hour' * %s
            GROUP BY component, error_type
            ORDER BY count DESC
        """, (hours,))
        rows = cur.fetchall()
        return {f"{r['component']}:{r['error_type']}": r['count'] for r in rows}


# ═══════════════════════════════════════════════════════════════════════════
# Linked Tasks
# ═══════════════════════════════════════════════════════════════════════════

def link_tasks(session_id_a: str, session_id_b: str) -> None:
    """Link two tasks bidirectionally."""
    with get_cursor() as cur:
        # Add B to A's linked_tasks
        cur.execute("""
            UPDATE v2_sessions
            SET linked_tasks = array_append(
                COALESCE(linked_tasks, '{}'),
                %s
            )
            WHERE id = %s AND NOT (%s = ANY(COALESCE(linked_tasks, '{}')))
        """, (session_id_b, session_id_a, session_id_b))
        # Add A to B's linked_tasks
        cur.execute("""
            UPDATE v2_sessions
            SET linked_tasks = array_append(
                COALESCE(linked_tasks, '{}'),
                %s
            )
            WHERE id = %s AND NOT (%s = ANY(COALESCE(linked_tasks, '{}')))
        """, (session_id_a, session_id_b, session_id_a))


def get_linked_tasks(session_id: str) -> list[dict]:
    """Get all tasks linked to this session, with summaries."""
    with get_cursor() as cur:
        cur.execute("SELECT linked_tasks FROM v2_sessions WHERE id = %s", (session_id,))
        row = cur.fetchone()
        if not row or not row.get("linked_tasks"):
            return []

        linked_ids = row["linked_tasks"]
        if not linked_ids:
            return []

        cur.execute("""
            SELECT id, task_number, state, context_summary, messages,
                   files_changed, created_at, project_id, roi_data
            FROM v2_sessions
            WHERE id = ANY(%s)
            ORDER BY created_at ASC
        """, (linked_ids,))
        return [dict(r) for r in cur.fetchall()]


def find_related_tasks(
    phone: str,
    project_id: str,
    files: list[str] = None,
    keywords: list[str] = None,
    limit: int = 10,
) -> list[dict]:
    """
    Find tasks related by: same project + (overlapping files OR similar keywords).
    Used for auto-linking.
    """
    with get_cursor() as cur:
        conditions = ["phone = %s", "project_id = %s", "state IN ('completed', 'failed')"]
        params = [phone, project_id]

        if files:
            # Match tasks that changed any of the same files
            conditions.append("files_changed && %s")
            params.append(files)

        params.append(limit)
        where = " AND ".join(conditions)
        cur.execute(f"""
            SELECT id, task_number, state, context_summary, messages,
                   files_changed, created_at, roi_data
            FROM v2_sessions
            WHERE {where}
            ORDER BY created_at DESC
            LIMIT %s
        """, params)
        return [dict(r) for r in cur.fetchall()]


def save_session_files_changed(session_id: str, files: list[str]) -> None:
    """Save the list of files changed by this task (for auto-linking)."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET files_changed = %s WHERE id = %s",
            (files, session_id)
        )


# ═══════════════════════════════════════════════════════════════════════════
# Tenant Patterns (Phase 8 — Memory Flywheel)
# ═══════════════════════════════════════════════════════════════════════════

def upsert_tenant_pattern(
    tenant_id: str,
    pattern: str,
    task_type: str = "general",
    project_id: str = "",
    workspace_id: str = "",
    confidence_bump: float = 0.1,
) -> dict:
    """Insert a new pattern or increment occurrences + confidence if it already exists."""
    with get_cursor() as cur:
        # Check for existing pattern (case-insensitive match on normalised text)
        cur.execute(
            "SELECT * FROM tenant_patterns WHERE tenant_id = %s AND LOWER(pattern) = LOWER(%s) LIMIT 1",
            (tenant_id, pattern)
        )
        existing = cur.fetchone()
        if existing:
            cur.execute("""
                UPDATE tenant_patterns
                SET occurrences = occurrences + 1,
                    confidence  = LEAST(1.0, confidence + %s),
                    updated_at  = NOW()
                WHERE id = %s
                RETURNING *
            """, (confidence_bump, existing["id"]))
            row = cur.fetchone()
            return dict(row) if row else dict(existing)
        # New — insert
        cur.execute("""
            INSERT INTO tenant_patterns
                (tenant_id, project_id, workspace_id, task_type, pattern, occurrences, confidence, source)
            VALUES (%s, %s, %s, %s, %s, 1, 0.3, 'extractor')
            RETURNING *
        """, (tenant_id, project_id or "", workspace_id or "", task_type, pattern))
        row = cur.fetchone()
        return dict(row) if row else {}


def get_tenant_patterns(
    tenant_id: str,
    workspace_id: str = "",
    project_id: str = "",
    min_confidence: float = 0.3,
    limit: int = 30,
) -> list[dict]:
    """Return high-confidence patterns for a tenant, optionally scoped to workspace/project."""
    with get_cursor() as cur:
        clauses = ["tenant_id = %s", "confidence >= %s"]
        params  = [tenant_id, min_confidence]
        if workspace_id:
            clauses.append("(workspace_id = %s OR workspace_id = '')")
            params.append(workspace_id)
        if project_id:
            clauses.append("(project_id = %s OR project_id = '')")
            params.append(project_id)
        where = " AND ".join(clauses)
        cur.execute(f"""
            SELECT * FROM tenant_patterns WHERE {where}
            ORDER BY confidence DESC, occurrences DESC LIMIT %s
        """, params + [limit])
        return [dict(r) for r in cur.fetchall()]


def delete_tenant_pattern(tenant_id: str, pattern_id: int) -> bool:
    """Delete a single pattern (user removes something incorrect)."""
    with get_cursor() as cur:
        cur.execute(
            "DELETE FROM tenant_patterns WHERE id = %s AND tenant_id = %s",
            (pattern_id, tenant_id)
        )
        return cur.rowcount > 0


# ═══════════════════════════════════════════════════════════════════════════
# Memory A/B Tests (Phase 8)
# ═══════════════════════════════════════════════════════════════════════════

def record_ab_session(
    session_id: str,
    tenant_id: str,
    workspace_id: str,
    memory_enabled: bool,
    patterns_count: int = 0,
    task_type: str = "general",
) -> None:
    """Record the memory flag for this session at task start."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO memory_ab_tests
                (session_id, tenant_id, workspace_id, memory_enabled, patterns_count, task_type, outcome)
            VALUES (%s, %s, %s, %s, %s, %s, 'pending')
            ON CONFLICT (session_id) DO NOTHING
        """, (session_id, tenant_id, workspace_id, memory_enabled, patterns_count, task_type))


def update_ab_outcome(session_id: str, outcome: str) -> None:
    """Mark a session's outcome (success / failed) when it completes."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE memory_ab_tests
            SET outcome = %s, completed_at = NOW()
            WHERE session_id = %s
        """, (outcome, session_id))


def get_ab_stats(tenant_id: str = None, days: int = 30) -> dict:
    """Return A/B success rates for memory-on vs memory-off groups."""
    with get_cursor() as cur:
        tenant_clause = "AND tenant_id = %s" if tenant_id else ""
        params = [days] + ([tenant_id] if tenant_id else [])
        cur.execute(f"""
            SELECT
                memory_enabled,
                COUNT(*)                                          AS total,
                SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS successes
            FROM memory_ab_tests
            WHERE created_at >= NOW() - INTERVAL '%s days'
              AND outcome IN ('success', 'failed')
              {tenant_clause}
            GROUP BY memory_enabled
        """, params)
        rows = {bool(r["memory_enabled"]): dict(r) for r in cur.fetchall()}

    def _rate(r):
        if not r or r["total"] == 0:
            return 0.0
        return round(r["successes"] / r["total"], 4)

    with_mem = rows.get(True, {})
    without_mem = rows.get(False, {})
    return {
        "with_memory":    {"total": with_mem.get("total", 0),    "success_rate": _rate(with_mem)},
        "without_memory": {"total": without_mem.get("total", 0), "success_rate": _rate(without_mem)},
        "lift": round(_rate(with_mem) - _rate(without_mem), 4),
    }


# Initialize on import
if __name__ == "__main__":
    init_schema()
    migrate_from_json()
