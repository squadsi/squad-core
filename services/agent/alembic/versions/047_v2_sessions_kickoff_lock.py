"""047_v2_sessions_kickoff_lock — session-level dedup for _kickoff_todo_v2

Founder incident 2026-05-17: same todo posted both "✅ Done" and
"⚙️ hit a snag — retrying (2/3)" in succession on a 5/5 SCORM todo
($10.77 spec). Two `_kickoff_todo_v2(sid, idx)` calls fired in
parallel across containers — one finished ok=True, the other
ok=False, both rendered their outcome.

044 added milestone-level claims, but _kickoff_todo_v2 itself runs
the full analyzer + planner stages BEFORE any milestone claim
fires. Two parallel kickoffs burn LLM rounds, both update v2 state,
and both call _after_todo_pipeline_result_v2 → conflicting customer
messages and ~2× cost on the same todo.

This migration adds a session-level claim so only one container can
be inside `_kickoff_todo_v2` for a given session at a time:

  kickoff_lock TEXT
      Container fingerprint that currently holds the lock. NULL = free.

  kickoff_locked_at TIMESTAMPTZ
      When the lock was acquired (or last heartbeated). The heartbeat
      loop (v2/heartbeat.py) bumps this every 30s for any v2_sessions
      row this container holds. Stale claims expire after
      SQ_KICKOFF_STALE_AFTER_S (default 1800s = 30min) so a dead
      container can't permanently jam a session.

Partial index keeps the recovery-style scan (used to identify stuck
locks) O(active-locks) instead of O(all-sessions-ever).

Idempotent: ADD COLUMN IF NOT EXISTS + CREATE INDEX IF NOT EXISTS.
Safe to run against fresh or existing DBs.
"""
from alembic import op

revision = "047"
down_revision = "046"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE v2_sessions
            ADD COLUMN IF NOT EXISTS kickoff_lock      TEXT,
            ADD COLUMN IF NOT EXISTS kickoff_locked_at TIMESTAMPTZ
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_v2_sessions_kickoff_lock
        ON v2_sessions (kickoff_lock, kickoff_locked_at)
        WHERE kickoff_lock IS NOT NULL
    """)


def downgrade():
    op.execute("DROP INDEX IF EXISTS idx_v2_sessions_kickoff_lock")
    op.execute("""
        ALTER TABLE v2_sessions
            DROP COLUMN IF EXISTS kickoff_locked_at,
            DROP COLUMN IF EXISTS kickoff_lock
    """)
