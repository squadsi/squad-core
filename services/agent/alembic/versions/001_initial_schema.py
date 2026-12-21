"""Initial schema — all tables as of Phase 0

Revision ID: 001
Revises:
Create Date: 2026-03-27
"""
from typing import Sequence, Union
from alembic import op

revision: str = "001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
    -- ── Multi-tenant core ──────────────────────────────────────────────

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

    CREATE TABLE IF NOT EXISTS workspaces (
        id TEXT PRIMARY KEY,
        tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        settings JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_workspaces_tenant ON workspaces(tenant_id);

    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
        workspace_id TEXT REFERENCES workspaces(id) ON DELETE SET NULL,
        name TEXT NOT NULL,
        repos JSONB DEFAULT '{}',
        allowed_tools TEXT[] DEFAULT '{}',
        requires_approval TEXT[] DEFAULT '{}',
        default_branch TEXT DEFAULT 'main',
        settings JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_projects_tenant ON projects(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_projects_workspace ON projects(workspace_id);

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

    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        tenant_id TEXT REFERENCES tenants(id) ON DELETE CASCADE,
        user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
        token TEXT UNIQUE,
        data JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        expires_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token);
    CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

    -- ── Chat & Identity ─────────────────────────────────────────────

    CREATE TABLE IF NOT EXISTS chat_sessions (
        phone TEXT PRIMARY KEY,
        project_id TEXT,
        history JSONB DEFAULT '[]',
        meta JSONB DEFAULT '{}',
        last_active TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_chat_sessions_project ON chat_sessions(project_id);

    CREATE TABLE IF NOT EXISTS identities (
        jid TEXT PRIMARY KEY,
        canonical_phone TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_identities_phone ON identities(canonical_phone);

    -- ── Agent tasks & approvals ─────────────────────────────────────

    CREATE TABLE IF NOT EXISTS agent_tasks (
        id           TEXT PRIMARY KEY,
        phone        TEXT NOT NULL,
        project_id   TEXT NOT NULL,
        project_name TEXT,
        task_text    TEXT NOT NULL,
        lang         TEXT DEFAULT 'en',
        channel      TEXT DEFAULT 'whatsapp',
        chat_id      TEXT,
        status       TEXT DEFAULT 'pending',
        created_at   TIMESTAMPTZ DEFAULT NOW(),
        started_at   TIMESTAMPTZ,
        finished_at  TIMESTAMPTZ,
        error        TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_phone  ON agent_tasks(phone);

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

    -- ── Audit log ───────────────────────────────────────────────────

    CREATE TABLE IF NOT EXISTS audit_log (
        id          SERIAL PRIMARY KEY,
        timestamp   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        project_id  TEXT DEFAULT '',
        actor       TEXT DEFAULT 'system',
        actor_name  TEXT DEFAULT '',
        action      TEXT NOT NULL,
        target      TEXT DEFAULT '',
        details     JSONB DEFAULT '{}',
        channel     TEXT DEFAULT 'whatsapp',
        status      TEXT DEFAULT 'success'
    );
    CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp);
    CREATE INDEX IF NOT EXISTS idx_audit_project   ON audit_log(project_id);
    CREATE INDEX IF NOT EXISTS idx_audit_actor     ON audit_log(actor);
    CREATE INDEX IF NOT EXISTS idx_audit_action    ON audit_log(action);

    -- ── Workflow state machine ──────────────────────────────────────

    CREATE TABLE IF NOT EXISTS workflow_tasks (
        task_id      TEXT PRIMARY KEY,
        phone        TEXT NOT NULL,
        project_id   TEXT,
        workspace_id TEXT,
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
    CREATE INDEX IF NOT EXISTS idx_workflow_tasks_phone ON workflow_tasks(phone);
    CREATE INDEX IF NOT EXISTS idx_workflow_tasks_state ON workflow_tasks(state);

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
    CREATE INDEX IF NOT EXISTS idx_workflow_traces_task ON workflow_traces(task_id);

    CREATE TABLE IF NOT EXISTS workflow_payloads (
        id         SERIAL PRIMARY KEY,
        task_id    TEXT NOT NULL,
        state      TEXT NOT NULL,
        payload    JSONB NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_payloads_task ON workflow_payloads(task_id);

    -- ── Knowledge base ──────────────────────────────────────────────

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

    -- ── Fix memory & workspace memory ───────────────────────────────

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

    -- ── Status tracking ─────────────────────────────────────────────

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

    -- ── Quality & telemetry ─────────────────────────────────────────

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

    CREATE TABLE IF NOT EXISTS quality_sessions (
        session_id TEXT PRIMARY KEY,
        phone TEXT,
        project_id TEXT,
        started_at TIMESTAMPTZ,
        ended_at TIMESTAMPTZ,
        events_count INTEGER DEFAULT 0,
        tool_calls INTEGER DEFAULT 0,
        fix_success BOOLEAN,
        ci_passed BOOLEAN,
        overall_score REAL,
        summary TEXT
    );

    CREATE TABLE IF NOT EXISTS telemetry (
        id                     SERIAL PRIMARY KEY,
        session_id             TEXT NOT NULL,
        phone                  TEXT DEFAULT '',
        task_type              TEXT DEFAULT 'unknown',
        project_id             TEXT DEFAULT '',
        mode                   TEXT DEFAULT 'autopilot',
        start_time             DOUBLE PRECISION,
        end_time               DOUBLE PRECISION,
        duration_seconds       DOUBLE PRECISION,
        tool_calls             INTEGER DEFAULT 0,
        evidence_count         INTEGER DEFAULT 0,
        evidence_quality       DOUBLE PRECISION DEFAULT 0,
        execution_blocked      BOOLEAN DEFAULT FALSE,
        block_reason           TEXT DEFAULT '',
        pr_created             BOOLEAN DEFAULT FALSE,
        pr_url                 TEXT DEFAULT '',
        error                  TEXT DEFAULT '',
        hallucination_detected BOOLEAN DEFAULT FALSE,
        task_text              TEXT DEFAULT '',
        created_at             TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_telemetry_session ON telemetry(session_id);

    -- ── Stats & token usage ─────────────────────────────────────────

    CREATE TABLE IF NOT EXISTS token_usage (
        id            SERIAL PRIMARY KEY,
        project_id    TEXT DEFAULT '',
        phone         TEXT DEFAULT '',
        request_id    TEXT DEFAULT '',
        model         TEXT DEFAULT '',
        input_tokens  INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        total_tokens  INTEGER DEFAULT 0,
        cost_usd      DOUBLE PRECISION DEFAULT 0,
        rounds        INTEGER DEFAULT 0,
        created_at    TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_token_usage_project ON token_usage(project_id);
    CREATE INDEX IF NOT EXISTS idx_token_usage_created ON token_usage(created_at);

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

    -- ── Integrations & settings ─────────────────────────────────────

    CREATE TABLE IF NOT EXISTS integrations (
        platform     TEXT NOT NULL,
        external_key TEXT NOT NULL,
        project_id   TEXT NOT NULL,
        secret       TEXT DEFAULT '',
        extra        JSONB DEFAULT '{}',
        connected_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (platform, external_key)
    );

    CREATE TABLE IF NOT EXISTS user_settings (
        phone          TEXT PRIMARY KEY,
        mode           TEXT DEFAULT 'autopilot',
        workspace_mode TEXT DEFAULT 'per_task',
        updated_at     TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS routing_preferences (
        phone      TEXT PRIMARY KEY,
        patterns   JSONB NOT NULL DEFAULT '[]',
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS jira_seen (
        ticket_id    TEXT PRIMARY KEY,
        project_id   TEXT,
        status       TEXT DEFAULT 'queued',
        first_seen   TIMESTAMPTZ DEFAULT NOW(),
        processed_at TIMESTAMPTZ
    );

    CREATE TABLE IF NOT EXISTS tenant_skills (
        tenant_id  TEXT NOT NULL,
        filename   TEXT NOT NULL,
        data       JSONB NOT NULL DEFAULT '{}',
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (tenant_id, filename)
    );

    -- ── V2 sessions ─────────────────────────────────────────────────

    CREATE TABLE IF NOT EXISTS v2_sessions (
        id               TEXT PRIMARY KEY,
        phone            TEXT NOT NULL,
        tenant_id        TEXT,
        workspace_id     TEXT,
        project_id       TEXT,
        state            TEXT NOT NULL DEFAULT 'active',
        task_id          TEXT,
        messages         JSONB DEFAULT '[]'::jsonb,
        context_summary  TEXT DEFAULT '',
        project_detection JSONB DEFAULT '{}'::jsonb,
        channel          TEXT DEFAULT 'whatsapp',
        chat_id          TEXT DEFAULT '',
        created_at       TIMESTAMPTZ DEFAULT NOW(),
        updated_at       TIMESTAMPTZ DEFAULT NOW(),
        completed_at     TIMESTAMPTZ,
        expires_at       TIMESTAMPTZ DEFAULT NOW() + INTERVAL '30 minutes',
        roi_data         JSONB DEFAULT '{}'::jsonb
    );
    CREATE INDEX IF NOT EXISTS idx_v2_sessions_phone ON v2_sessions(phone);
    CREATE INDEX IF NOT EXISTS idx_v2_sessions_state ON v2_sessions(state);

    -- ── Background task queue ───────────────────────────────────────

    CREATE TABLE IF NOT EXISTS task_queue (
        id           SERIAL PRIMARY KEY,
        task_type    TEXT NOT NULL,
        payload      JSONB NOT NULL,
        status       TEXT DEFAULT 'pending',
        priority     INTEGER DEFAULT 0,
        retries      INTEGER DEFAULT 0,
        max_retries  INTEGER DEFAULT 3,
        error        TEXT,
        created_at   TIMESTAMPTZ DEFAULT NOW(),
        started_at   TIMESTAMPTZ,
        completed_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_task_queue_status ON task_queue(status, priority DESC);
    """)


def downgrade() -> None:
    # Drop in reverse dependency order
    tables = [
        "task_queue", "v2_sessions", "tenant_skills", "jira_seen",
        "routing_preferences", "user_settings", "integrations",
        "stats_events", "token_usage", "telemetry", "quality_sessions",
        "quality_events", "repo_status", "project_status", "workspace_status",
        "workspace_memory", "fix_memory", "knowledge_hotspots",
        "knowledge_patterns", "knowledge_fixes", "workflow_payloads",
        "workflow_traces", "workflow_tasks", "audit_log", "approvals",
        "agent_tasks", "identities", "chat_sessions", "sessions",
        "memberships", "projects", "workspaces", "users", "tenants",
    ]
    for table in tables:
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
