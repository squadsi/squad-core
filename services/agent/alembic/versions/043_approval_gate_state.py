"""043_approval_gate_state — sensitive-scope approval gate schema

Founder rule 2026-05-15 (replaces feedback_infra_files_forbidden.md):
when the agent's plan touches sensitive scope (DB migrations,
deployment, CI/CD, secrets, prod config, repo governance), the
pipeline pauses and asks the tenant owner or a super_admin for
explicit approval. The request can sit pending indefinitely — never
auto-approved, never silently failed.

This migration adds the persistence layer:

  1. `v2_sessions.approval_request` (JSONB) — the pending request
     payload. Schema (not enforced by DB, populated by the gate):
       {
         "request_id":  "appr_<uuid>",
         "spec_id":     "spec_...",
         "todo_id":     "todo_...",
         "milestone_id":"ms_...",
         "ref_code":    "S-AB12",        # human-typeable
         "scope_hits": [{                 # from sensitive_scope.scan_*
             "category": "db_schema",
             "category_label": "...",
             "path": "MAS.Data/Migrations/..."
         }, ...],
         "requested_by_user_id": "...",
         "requested_at": "2026-05-15T08:00:00Z",
         "approvers":   [{"user_id":"...","email":"...","name":"...","channel":"slack"}, ...],
         "status":      "pending" | "approved" | "denied",
         "decided_by_user_id": "..." | null,
         "decided_at":  "..." | null,
         "decision_reason": "..." | null
       }

  2. `approval_decisions` table — append-only audit log. One row per
     approve/deny action. Decoupled from v2_sessions so we can join
     against historical decisions without re-reading session blobs.

The session `state` field is plain TEXT (no enum), so the new value
'awaiting_approval' needs no DDL — code uses it directly. We add a
CHECK comment to v2_sessions.state via COMMENT ON so future readers
see the valid-state set.

Idempotent: both ADD COLUMN IF NOT EXISTS and CREATE TABLE IF NOT
EXISTS. Safe to run against a freshly-bootstrapped or existing DB.
"""
from alembic import op


revision = "043"
down_revision = "042"
branch_labels = None
depends_on = None


def upgrade():
    # ── 1) Pending-request payload on the session ────────────────────
    op.execute("""
        ALTER TABLE v2_sessions
            ADD COLUMN IF NOT EXISTS approval_request JSONB
    """)
    # Index for the recovery agent / "show me sessions awaiting approval"
    # admin views. Partial index keeps it tiny (~99% of sessions are NOT
    # waiting on approval at any moment).
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_awaiting_approval
        ON v2_sessions (tenant_id, updated_at DESC)
        WHERE state = 'awaiting_approval'
    """)

    # ── 2) Append-only decisions audit log ───────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS approval_decisions (
            id              TEXT PRIMARY KEY,           -- 'apdec_<uuid>'
            request_id      TEXT NOT NULL,              -- 'appr_<uuid>'
            session_id      TEXT NOT NULL,
            spec_id         TEXT,
            todo_id         TEXT,
            milestone_id    TEXT,
            tenant_id       TEXT NOT NULL,
            project_id      TEXT,

            -- decision
            decision        TEXT NOT NULL,              -- 'approved'|'denied'
            decided_by_user_id TEXT NOT NULL,           -- who clicked the button
            decided_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reason          TEXT,                       -- denial reason, optional

            -- snapshot of what was approved (so audit survives session purge)
            scope_hits_json JSONB,                      -- list[{category, path}]
            channel         TEXT,                       -- 'slack'|'whatsapp'|'email'

            CONSTRAINT approval_decisions_decision_chk
                CHECK (decision IN ('approved', 'denied'))
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_approval_decisions_tenant_ts
        ON approval_decisions (tenant_id, decided_at DESC)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_approval_decisions_request
        ON approval_decisions (request_id)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_approval_decisions_session
        ON approval_decisions (session_id, decided_at DESC)
    """)

    # ── 3) Document the valid v2_sessions.state values for readers ───
    # Plain comment, not a CHECK constraint — pipeline writes many
    # intermediate states and a CHECK would cause hard-to-debug breaks
    # on legacy rows.
    op.execute("""
        COMMENT ON COLUMN v2_sessions.state IS
        'Session state. Valid: idle, executing, completed, expired, failed, '
        'cancelled, awaiting_approval (added in 043 — pipeline parked '
        'on a sensitive-scope plan, waiting for owner/super_admin reply).'
    """)


def downgrade():
    op.execute("DROP INDEX IF EXISTS idx_approval_decisions_session")
    op.execute("DROP INDEX IF EXISTS idx_approval_decisions_request")
    op.execute("DROP INDEX IF EXISTS idx_approval_decisions_tenant_ts")
    op.execute("DROP TABLE IF EXISTS approval_decisions")
    op.execute("DROP INDEX IF EXISTS idx_v2_sessions_awaiting_approval")
    op.execute("ALTER TABLE v2_sessions DROP COLUMN IF EXISTS approval_request")
