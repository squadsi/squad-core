"""021_entities_hierarchy — feature → user_story → bug/task → milestone

Replaces the JSONB-buried per-project entries in v2_task_specs.projects[]
with first-class rows that can be queried, indexed, reviewed independently,
and foreign-keyed from llm_decisions / prs.

Five physical tables (features, user_stories, bugs, tasks, milestones)
share a common column set:
  - id, parent_id (polymorphic on milestones via parent_kind)
  - owner_id, reviewer_id
  - project_id, repo_id, tenant_id, workspace_id
  - title, original_text, language
  - analysis, plan, summary, pr_url
  - status (type-specific enum — see table comments)
  - progress_pct (NUMERIC(5,2), 0-100, binary on leaves, averaged on parents)
  - added_at, updated_at, solved_at, reopened_at
  - input_tokens, output_tokens, cost_usd
  - session_id, data

One `entity_history` table audits every status transition across all
five kinds.

Status rollup is via trigger cascade:
  milestone UPDATE → recompute parent bug/task → recompute user_story →
  recompute feature.

Rollup rule (same at every level):
  - all children complete            → status='complete',     progress=100
  - all children cancelled/skipped   → status='cancelled',    progress=0
  - any child failed                 → status='failed',       progress=avg
  - any child in active middle state → status='in_progress',  progress=avg
  - no children yet                  → status='intake',       progress=0

progress_pct of a leaf (milestone) is binary:
  complete  → 100
  anything else → 0

progress_pct of a parent is AVG(children's progress_pct).

Revision ID: 021
Revises: 020
"""
from alembic import op

revision = "021"
down_revision = "020"
branch_labels = None
depends_on = None


# Column set shared by all five entity tables. Extracted into a Python
# string so the schema stays identical across tables — any diff is an
# explicit, reviewable change to this constant.
_COMMON_COLUMNS = """
    -- identity
    id                TEXT PRIMARY KEY,

    -- people
    owner_id          TEXT NOT NULL,
    reviewer_id       TEXT,

    -- target (nullable at top levels, required at milestone)
    project_id        TEXT,
    repo_id           TEXT,
    tenant_id         TEXT,
    workspace_id      TEXT,

    -- content
    title             TEXT DEFAULT '',
    original_text     TEXT DEFAULT '',
    language          TEXT DEFAULT 'en',
    analysis          TEXT DEFAULT '',
    plan              TEXT DEFAULT '',
    summary           TEXT DEFAULT '',
    pr_url            TEXT DEFAULT '',
    pr_branch         TEXT DEFAULT '',
    commit_sha        TEXT DEFAULT '',

    -- lifecycle — table-specific CHECK constraint added below per kind
    status            TEXT NOT NULL,
    progress_pct      NUMERIC(5, 2) NOT NULL DEFAULT 0
        CHECK (progress_pct >= 0 AND progress_pct <= 100),

    -- dates
    added_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    solved_at         TIMESTAMPTZ,
    reopened_at       TIMESTAMPTZ,

    -- token + cost rollup
    input_tokens      INTEGER NOT NULL DEFAULT 0,
    output_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd          NUMERIC(12, 6) NOT NULL DEFAULT 0,

    -- link back to the state-machine session (for the orchestrator) and
    -- an opaque blob for future fields without schema changes
    session_id        TEXT,
    data              JSONB NOT NULL DEFAULT '{}'::jsonb
"""


def upgrade() -> None:
    # ═══════════════════════════════════════════════════════════════════
    # features — top of the hierarchy
    # ═══════════════════════════════════════════════════════════════════
    op.execute(f"""
    CREATE TABLE IF NOT EXISTS features (
{_COMMON_COLUMNS},
        -- no parent_id — features are always at the top
        CONSTRAINT features_status_valid CHECK (status IN (
            'intake', 'decomposing', 'decomposed',
            'in_progress', 'complete', 'cancelled', 'failed'
        ))
    );
    CREATE INDEX IF NOT EXISTS idx_features_owner     ON features(owner_id);
    CREATE INDEX IF NOT EXISTS idx_features_reviewer  ON features(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_features_status    ON features(status);
    CREATE INDEX IF NOT EXISTS idx_features_tenant    ON features(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_features_workspace ON features(workspace_id);
    CREATE INDEX IF NOT EXISTS idx_features_updated   ON features(updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_features_session   ON features(session_id);
    """)

    # ═══════════════════════════════════════════════════════════════════
    # user_stories — child of feature (optional) — parent of bugs/tasks
    # ═══════════════════════════════════════════════════════════════════
    op.execute(f"""
    CREATE TABLE IF NOT EXISTS user_stories (
{_COMMON_COLUMNS},
        parent_id         TEXT REFERENCES features(id) ON DELETE CASCADE,
        CONSTRAINT user_stories_status_valid CHECK (status IN (
            'intake', 'planning', 'in_progress',
            'complete', 'cancelled', 'failed'
        ))
    );
    CREATE INDEX IF NOT EXISTS idx_user_stories_parent    ON user_stories(parent_id);
    CREATE INDEX IF NOT EXISTS idx_user_stories_owner     ON user_stories(owner_id);
    CREATE INDEX IF NOT EXISTS idx_user_stories_reviewer  ON user_stories(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_user_stories_status    ON user_stories(status);
    CREATE INDEX IF NOT EXISTS idx_user_stories_tenant    ON user_stories(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_user_stories_workspace ON user_stories(workspace_id);
    CREATE INDEX IF NOT EXISTS idx_user_stories_updated   ON user_stories(updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_user_stories_session   ON user_stories(session_id);
    """)

    # ═══════════════════════════════════════════════════════════════════
    # bugs — child of user_story (optional — standalone /bug command
    # creates bug rows with parent_id=NULL) — parent of milestones
    # ═══════════════════════════════════════════════════════════════════
    op.execute(f"""
    CREATE TABLE IF NOT EXISTS bugs (
{_COMMON_COLUMNS},
        parent_id         TEXT REFERENCES user_stories(id) ON DELETE CASCADE,
        CONSTRAINT bugs_status_valid CHECK (status IN (
            'intake', 'analyzing', 'analysis_ready', 'analysis_approved',
            'analysis_revised', 'planning', 'plan_ready', 'plan_approved',
            'plan_revised', 'executing', 'in_progress',
            'complete', 'cancelled', 'failed'
        ))
    );
    CREATE INDEX IF NOT EXISTS idx_bugs_parent    ON bugs(parent_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_owner     ON bugs(owner_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_reviewer  ON bugs(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_status    ON bugs(status);
    CREATE INDEX IF NOT EXISTS idx_bugs_tenant    ON bugs(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_workspace ON bugs(workspace_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_project   ON bugs(project_id);
    CREATE INDEX IF NOT EXISTS idx_bugs_updated   ON bugs(updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_bugs_session   ON bugs(session_id);
    """)

    # ═══════════════════════════════════════════════════════════════════
    # tasks — sibling of bug (same status enum, same pipeline) — child
    # of user_story (optional) — parent of milestones
    # ═══════════════════════════════════════════════════════════════════
    op.execute(f"""
    CREATE TABLE IF NOT EXISTS tasks (
{_COMMON_COLUMNS},
        parent_id         TEXT REFERENCES user_stories(id) ON DELETE CASCADE,
        CONSTRAINT tasks_status_valid CHECK (status IN (
            'intake', 'analyzing', 'analysis_ready', 'analysis_approved',
            'analysis_revised', 'planning', 'plan_ready', 'plan_approved',
            'plan_revised', 'executing', 'in_progress',
            'complete', 'cancelled', 'failed'
        ))
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_parent    ON tasks(parent_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_owner     ON tasks(owner_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_reviewer  ON tasks(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_status    ON tasks(status);
    CREATE INDEX IF NOT EXISTS idx_tasks_tenant    ON tasks(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_workspace ON tasks(workspace_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_project   ON tasks(project_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_updated   ON tasks(updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_tasks_session   ON tasks(session_id);
    """)

    # ═══════════════════════════════════════════════════════════════════
    # milestones — leaf of the hierarchy. Polymorphic parent: either a
    # bug or a task. Enforced by CHECK constraint + application code.
    # Each milestone is one project's slice of work for its parent.
    # ═══════════════════════════════════════════════════════════════════
    op.execute(f"""
    CREATE TABLE IF NOT EXISTS milestones (
{_COMMON_COLUMNS},
        parent_kind       TEXT NOT NULL,
        parent_id         TEXT NOT NULL,
        CONSTRAINT milestones_parent_kind_valid CHECK (parent_kind IN ('bug', 'task')),
        CONSTRAINT milestones_status_valid CHECK (status IN (
            'intake', 'analyzing', 'analysis_ready', 'analysis_approved',
            'analysis_revised', 'planning', 'plan_ready', 'plan_approved',
            'plan_revised', 'executing',
            'complete', 'cancelled', 'skipped', 'failed'
        ))
    );
    CREATE INDEX IF NOT EXISTS idx_milestones_parent    ON milestones(parent_kind, parent_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_owner     ON milestones(owner_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_reviewer  ON milestones(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_status    ON milestones(status);
    CREATE INDEX IF NOT EXISTS idx_milestones_project   ON milestones(project_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_tenant    ON milestones(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_workspace ON milestones(workspace_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_updated   ON milestones(updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_milestones_session   ON milestones(session_id);
    CREATE INDEX IF NOT EXISTS idx_milestones_pr_url    ON milestones(pr_url) WHERE pr_url != '';
    """)

    # ═══════════════════════════════════════════════════════════════════
    # entity_history — audit trail for all status transitions
    # ═══════════════════════════════════════════════════════════════════
    op.execute("""
    CREATE TABLE IF NOT EXISTS entity_history (
        id            BIGSERIAL PRIMARY KEY,
        entity_kind   TEXT NOT NULL CHECK (entity_kind IN (
            'feature', 'user_story', 'bug', 'task', 'milestone'
        )),
        entity_id     TEXT NOT NULL,
        from_status   TEXT,
        to_status     TEXT NOT NULL,
        from_progress NUMERIC(5, 2),
        to_progress   NUMERIC(5, 2),
        changed_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        changed_by    TEXT DEFAULT 'system',
        reason        TEXT DEFAULT '',
        tokens_in     INTEGER DEFAULT 0,
        tokens_out    INTEGER DEFAULT 0,
        cost_usd      NUMERIC(12, 6) DEFAULT 0,
        data          JSONB DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS idx_entity_history_entity
        ON entity_history(entity_kind, entity_id);
    CREATE INDEX IF NOT EXISTS idx_entity_history_changed
        ON entity_history(changed_at DESC);
    """)

    # ═══════════════════════════════════════════════════════════════════
    # Rollup helper function — reusable across bug/task/user_story/feature
    # ═══════════════════════════════════════════════════════════════════
    # Computes the parent's (status, progress_pct) from a list of child
    # (status, progress_pct) rows passed in as JSON. Called by the
    # per-table trigger functions below.
    #
    # Rules:
    #   - no children          → (parent's current status, 0)  [do nothing]
    #   - all 'complete'       → ('complete',    100)
    #   - all 'cancelled'/'skipped' → ('cancelled', 0)
    #   - any 'failed'         → ('failed', avg(progress))
    #   - any in active middle → ('in_progress', avg(progress))
    #   - else (e.g. all 'intake') → ('intake', avg(progress))
    op.execute("""
    CREATE OR REPLACE FUNCTION _rollup_status_progress(
        p_total       INTEGER,
        p_complete    INTEGER,
        p_cancelled   INTEGER,
        p_failed      INTEGER,
        p_in_progress INTEGER,
        p_avg_progress NUMERIC
    ) RETURNS TABLE(rollup_status TEXT, rollup_progress NUMERIC) AS $$
    BEGIN
        IF p_total = 0 THEN
            rollup_status := 'intake';
            rollup_progress := 0;
        ELSIF p_complete = p_total THEN
            rollup_status := 'complete';
            rollup_progress := 100;
        ELSIF (p_cancelled + p_complete) = p_total AND p_cancelled > 0 THEN
            rollup_status := 'cancelled';
            rollup_progress := COALESCE(p_avg_progress, 0);
        ELSIF p_failed > 0 THEN
            rollup_status := 'failed';
            rollup_progress := COALESCE(p_avg_progress, 0);
        ELSIF p_in_progress > 0 OR p_complete > 0 THEN
            rollup_status := 'in_progress';
            rollup_progress := COALESCE(p_avg_progress, 0);
        ELSE
            rollup_status := 'intake';
            rollup_progress := COALESCE(p_avg_progress, 0);
        END IF;
        RETURN NEXT;
    END;
    $$ LANGUAGE plpgsql;
    """)

    # ═══════════════════════════════════════════════════════════════════
    # Trigger 1 — milestones → bugs / tasks rollup
    # ═══════════════════════════════════════════════════════════════════
    # Fires on milestones UPDATE OF status. Recomputes the parent
    # bug or task's status + progress from all sibling milestones.
    op.execute("""
    CREATE OR REPLACE FUNCTION _rollup_milestones_to_parent() RETURNS TRIGGER AS $$
    DECLARE
        _target_table TEXT;
        _parent_id    TEXT;
        _total        INTEGER;
        _complete     INTEGER;
        _cancelled    INTEGER;
        _failed       INTEGER;
        _in_progress  INTEGER;
        _avg_prog     NUMERIC;
        _new_status   TEXT;
        _new_progress NUMERIC;
    BEGIN
        _parent_id := COALESCE(NEW.parent_id, OLD.parent_id);
        IF COALESCE(NEW.parent_kind, OLD.parent_kind) = 'bug' THEN
            _target_table := 'bugs';
        ELSIF COALESCE(NEW.parent_kind, OLD.parent_kind) = 'task' THEN
            _target_table := 'tasks';
        ELSE
            RETURN NEW;
        END IF;

        -- Aggregate all siblings (including NEW's row state)
        SELECT
            COUNT(*),
            COUNT(*) FILTER (WHERE status = 'complete'),
            COUNT(*) FILTER (WHERE status IN ('cancelled', 'skipped')),
            COUNT(*) FILTER (WHERE status = 'failed'),
            COUNT(*) FILTER (WHERE status NOT IN ('complete', 'cancelled', 'skipped', 'failed', 'intake')),
            AVG(progress_pct)
        INTO _total, _complete, _cancelled, _failed, _in_progress, _avg_prog
        FROM milestones
        WHERE parent_kind = COALESCE(NEW.parent_kind, OLD.parent_kind)
          AND parent_id   = _parent_id;

        SELECT rollup_status, rollup_progress
        INTO _new_status, _new_progress
        FROM _rollup_status_progress(_total, _complete, _cancelled, _failed, _in_progress, _avg_prog);

        IF _target_table = 'bugs' THEN
            UPDATE bugs SET
                status       = _new_status,
                progress_pct = _new_progress,
                updated_at   = NOW(),
                solved_at    = CASE WHEN _new_status = 'complete' AND solved_at IS NULL
                                    THEN NOW() ELSE solved_at END
            WHERE id = _parent_id
              AND (status IS DISTINCT FROM _new_status
                   OR progress_pct IS DISTINCT FROM _new_progress);
        ELSE
            UPDATE tasks SET
                status       = _new_status,
                progress_pct = _new_progress,
                updated_at   = NOW(),
                solved_at    = CASE WHEN _new_status = 'complete' AND solved_at IS NULL
                                    THEN NOW() ELSE solved_at END
            WHERE id = _parent_id
              AND (status IS DISTINCT FROM _new_status
                   OR progress_pct IS DISTINCT FROM _new_progress);
        END IF;

        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_rollup_milestones_to_parent ON milestones;
    CREATE TRIGGER trg_rollup_milestones_to_parent
        AFTER INSERT OR UPDATE OR DELETE ON milestones
        FOR EACH ROW EXECUTE FUNCTION _rollup_milestones_to_parent();
    """)

    # ═══════════════════════════════════════════════════════════════════
    # Trigger 2 — bugs / tasks → user_stories rollup
    # ═══════════════════════════════════════════════════════════════════
    # Aggregates BOTH bugs and tasks under the same user_story parent.
    op.execute("""
    CREATE OR REPLACE FUNCTION _rollup_bug_task_to_user_story() RETURNS TRIGGER AS $$
    DECLARE
        _parent       TEXT;
        _total        INTEGER;
        _complete     INTEGER;
        _cancelled    INTEGER;
        _failed       INTEGER;
        _in_progress  INTEGER;
        _avg_prog     NUMERIC;
        _new_status   TEXT;
        _new_progress NUMERIC;
    BEGIN
        _parent := COALESCE(NEW.parent_id, OLD.parent_id);
        IF _parent IS NULL THEN
            RETURN NEW;  -- standalone bug/task, no parent to roll up to
        END IF;

        -- Aggregate bugs + tasks sharing the same parent user_story
        SELECT
            COUNT(*),
            COUNT(*) FILTER (WHERE status = 'complete'),
            COUNT(*) FILTER (WHERE status = 'cancelled'),
            COUNT(*) FILTER (WHERE status = 'failed'),
            COUNT(*) FILTER (WHERE status NOT IN ('complete', 'cancelled', 'failed', 'intake')),
            AVG(progress_pct)
        INTO _total, _complete, _cancelled, _failed, _in_progress, _avg_prog
        FROM (
            SELECT status, progress_pct FROM bugs  WHERE parent_id = _parent
            UNION ALL
            SELECT status, progress_pct FROM tasks WHERE parent_id = _parent
        ) combined;

        SELECT rollup_status, rollup_progress
        INTO _new_status, _new_progress
        FROM _rollup_status_progress(_total, _complete, _cancelled, _failed, _in_progress, _avg_prog);

        UPDATE user_stories SET
            status       = _new_status,
            progress_pct = _new_progress,
            updated_at   = NOW(),
            solved_at    = CASE WHEN _new_status = 'complete' AND solved_at IS NULL
                                THEN NOW() ELSE solved_at END
        WHERE id = _parent
          AND (status IS DISTINCT FROM _new_status
               OR progress_pct IS DISTINCT FROM _new_progress);

        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_rollup_bugs_to_user_story ON bugs;
    CREATE TRIGGER trg_rollup_bugs_to_user_story
        AFTER INSERT OR UPDATE OR DELETE ON bugs
        FOR EACH ROW EXECUTE FUNCTION _rollup_bug_task_to_user_story();

    DROP TRIGGER IF EXISTS trg_rollup_tasks_to_user_story ON tasks;
    CREATE TRIGGER trg_rollup_tasks_to_user_story
        AFTER INSERT OR UPDATE OR DELETE ON tasks
        FOR EACH ROW EXECUTE FUNCTION _rollup_bug_task_to_user_story();
    """)

    # ═══════════════════════════════════════════════════════════════════
    # Trigger 3 — user_stories → features rollup
    # ═══════════════════════════════════════════════════════════════════
    op.execute("""
    CREATE OR REPLACE FUNCTION _rollup_user_story_to_feature() RETURNS TRIGGER AS $$
    DECLARE
        _parent       TEXT;
        _total        INTEGER;
        _complete     INTEGER;
        _cancelled    INTEGER;
        _failed       INTEGER;
        _in_progress  INTEGER;
        _avg_prog     NUMERIC;
        _new_status   TEXT;
        _new_progress NUMERIC;
    BEGIN
        _parent := COALESCE(NEW.parent_id, OLD.parent_id);
        IF _parent IS NULL THEN
            RETURN NEW;  -- standalone user_story, no feature parent
        END IF;

        SELECT
            COUNT(*),
            COUNT(*) FILTER (WHERE status = 'complete'),
            COUNT(*) FILTER (WHERE status = 'cancelled'),
            COUNT(*) FILTER (WHERE status = 'failed'),
            COUNT(*) FILTER (WHERE status NOT IN ('complete', 'cancelled', 'failed', 'intake')),
            AVG(progress_pct)
        INTO _total, _complete, _cancelled, _failed, _in_progress, _avg_prog
        FROM user_stories
        WHERE parent_id = _parent;

        SELECT rollup_status, rollup_progress
        INTO _new_status, _new_progress
        FROM _rollup_status_progress(_total, _complete, _cancelled, _failed, _in_progress, _avg_prog);

        UPDATE features SET
            status       = _new_status,
            progress_pct = _new_progress,
            updated_at   = NOW(),
            solved_at    = CASE WHEN _new_status = 'complete' AND solved_at IS NULL
                                THEN NOW() ELSE solved_at END
        WHERE id = _parent
          AND (status IS DISTINCT FROM _new_status
               OR progress_pct IS DISTINCT FROM _new_progress);

        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_rollup_user_stories_to_feature ON user_stories;
    CREATE TRIGGER trg_rollup_user_stories_to_feature
        AFTER INSERT OR UPDATE OR DELETE ON user_stories
        FOR EACH ROW EXECUTE FUNCTION _rollup_user_story_to_feature();
    """)

    # ═══════════════════════════════════════════════════════════════════
    # Trigger 4 — entity_history audit log on every status change
    # ═══════════════════════════════════════════════════════════════════
    # Fires per table. Writes a row to entity_history whenever status or
    # progress_pct changes. The trigger knows its own entity_kind by being
    # wired to the matching table.
    op.execute("""
    CREATE OR REPLACE FUNCTION _log_entity_history() RETURNS TRIGGER AS $$
    DECLARE
        _kind TEXT := TG_ARGV[0];
    BEGIN
        IF OLD.status IS DISTINCT FROM NEW.status
           OR OLD.progress_pct IS DISTINCT FROM NEW.progress_pct THEN
            INSERT INTO entity_history (
                entity_kind, entity_id,
                from_status, to_status,
                from_progress, to_progress,
                changed_by, reason,
                tokens_in, tokens_out, cost_usd
            ) VALUES (
                _kind, NEW.id,
                OLD.status, NEW.status,
                OLD.progress_pct, NEW.progress_pct,
                COALESCE(NEW.data->>'_changed_by', 'system'),
                COALESCE(NEW.data->>'_change_reason', ''),
                GREATEST(NEW.input_tokens - OLD.input_tokens, 0),
                GREATEST(NEW.output_tokens - OLD.output_tokens, 0),
                GREATEST(NEW.cost_usd - OLD.cost_usd, 0)
            );
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_history_features ON features;
    CREATE TRIGGER trg_history_features AFTER UPDATE ON features
        FOR EACH ROW EXECUTE FUNCTION _log_entity_history('feature');

    DROP TRIGGER IF EXISTS trg_history_user_stories ON user_stories;
    CREATE TRIGGER trg_history_user_stories AFTER UPDATE ON user_stories
        FOR EACH ROW EXECUTE FUNCTION _log_entity_history('user_story');

    DROP TRIGGER IF EXISTS trg_history_bugs ON bugs;
    CREATE TRIGGER trg_history_bugs AFTER UPDATE ON bugs
        FOR EACH ROW EXECUTE FUNCTION _log_entity_history('bug');

    DROP TRIGGER IF EXISTS trg_history_tasks ON tasks;
    CREATE TRIGGER trg_history_tasks AFTER UPDATE ON tasks
        FOR EACH ROW EXECUTE FUNCTION _log_entity_history('task');

    DROP TRIGGER IF EXISTS trg_history_milestones ON milestones;
    CREATE TRIGGER trg_history_milestones AFTER UPDATE ON milestones
        FOR EACH ROW EXECUTE FUNCTION _log_entity_history('milestone');
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_rollup_milestones_to_parent ON milestones")
    op.execute("DROP TRIGGER IF EXISTS trg_rollup_bugs_to_user_story ON bugs")
    op.execute("DROP TRIGGER IF EXISTS trg_rollup_tasks_to_user_story ON tasks")
    op.execute("DROP TRIGGER IF EXISTS trg_rollup_user_stories_to_feature ON user_stories")
    op.execute("DROP TRIGGER IF EXISTS trg_history_features ON features")
    op.execute("DROP TRIGGER IF EXISTS trg_history_user_stories ON user_stories")
    op.execute("DROP TRIGGER IF EXISTS trg_history_bugs ON bugs")
    op.execute("DROP TRIGGER IF EXISTS trg_history_tasks ON tasks")
    op.execute("DROP TRIGGER IF EXISTS trg_history_milestones ON milestones")
    op.execute("DROP FUNCTION IF EXISTS _rollup_milestones_to_parent() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS _rollup_bug_task_to_user_story() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS _rollup_user_story_to_feature() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS _log_entity_history() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS _rollup_status_progress(INTEGER, INTEGER, INTEGER, INTEGER, INTEGER, NUMERIC) CASCADE")
    op.execute("DROP TABLE IF EXISTS milestones CASCADE")
    op.execute("DROP TABLE IF EXISTS tasks CASCADE")
    op.execute("DROP TABLE IF EXISTS bugs CASCADE")
    op.execute("DROP TABLE IF EXISTS user_stories CASCADE")
    op.execute("DROP TABLE IF EXISTS features CASCADE")
    op.execute("DROP TABLE IF EXISTS entity_history CASCADE")
