"""
tests/test_entities.py — Unit tests for v2/entities.py.

These tests cover the deterministic parts of the helper module:
  - ID prefix generation per kind
  - Status enum validation
  - Column projection (_return_columns) per kind
  - create() requires parent_kind/parent_id for milestones
  - transition() payload construction and field gating

The rollup triggers + actual DB writes are tested in
test_entities_integration.py against a real Postgres instance (in CI
or locally via docker-compose up postgres).
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from v2 import entities

# ═════════════════════════════════════════════════════════════════════
# Status enum validation
# ═════════════════════════════════════════════════════════════════════


class TestValidateStatus:
    @pytest.mark.parametrize("kind,status", [
        ("feature", "intake"),
        ("feature", "decomposing"),
        ("feature", "complete"),
        ("user_story", "planning"),
        ("user_story", "in_progress"),
        ("bug", "analyzing"),
        ("bug", "plan_ready"),
        ("bug", "executing"),
        ("task", "analysis_approved"),
        ("task", "complete"),
        ("milestone", "analyzing"),
        ("milestone", "skipped"),
        ("milestone", "complete"),
    ])
    def test_valid_statuses_accepted(self, kind, status):
        entities._validate_status(kind, status)  # no raise

    @pytest.mark.parametrize("kind,status", [
        ("feature", "analyzing"),          # not a feature state
        ("user_story", "executing"),       # not a user_story state
        ("bug", "decomposing"),            # not a bug state
        ("task", "decomposed"),            # not a task state
        ("milestone", "planning_phase"),   # not in enum
    ])
    def test_invalid_statuses_rejected(self, kind, status):
        with pytest.raises(entities.EntityError) as exc:
            entities._validate_status(kind, status)
        assert "invalid status" in str(exc.value)

    def test_unknown_kind_rejected(self):
        with pytest.raises(entities.EntityError) as exc:
            entities._validate_status("epic", "intake")
        assert "unknown entity kind" in str(exc.value)


# ═════════════════════════════════════════════════════════════════════
# ID generation — prefixed UUIDs
# ═════════════════════════════════════════════════════════════════════


class TestNewId:
    def test_feature_prefix(self):
        assert entities._new_id("feature").startswith("feat_")

    def test_user_story_prefix(self):
        assert entities._new_id("user_story").startswith("us_")

    def test_bug_prefix(self):
        assert entities._new_id("bug").startswith("bug_")

    def test_task_prefix(self):
        assert entities._new_id("task").startswith("tsk_")

    def test_milestone_prefix(self):
        assert entities._new_id("milestone").startswith("ms_")

    def test_ids_are_unique(self):
        ids = {entities._new_id("bug") for _ in range(100)}
        assert len(ids) == 100


# ═════════════════════════════════════════════════════════════════════
# Column projection — each kind's table-specific columns
# ═════════════════════════════════════════════════════════════════════


class TestReturnColumns:
    def test_feature_has_no_parent_id(self):
        cols = entities._return_columns("feature")
        assert "parent_id" not in cols
        assert "parent_kind" not in cols
        assert "id" in cols and "status" in cols

    def test_user_story_has_parent_id(self):
        cols = entities._return_columns("user_story")
        assert "parent_id" in cols
        assert "parent_kind" not in cols

    def test_bug_has_parent_id(self):
        cols = entities._return_columns("bug")
        assert "parent_id" in cols
        assert "parent_kind" not in cols

    def test_task_has_parent_id(self):
        cols = entities._return_columns("task")
        assert "parent_id" in cols
        assert "parent_kind" not in cols

    def test_milestone_has_parent_id_and_parent_kind(self):
        cols = entities._return_columns("milestone")
        assert "parent_id" in cols
        assert "parent_kind" in cols

    def test_common_columns_present_everywhere(self):
        # Every table must have the audit columns
        for kind in ("feature", "user_story", "bug", "task", "milestone"):
            cols = entities._return_columns(kind)
            for expected in (
                "owner_id", "reviewer_id", "status", "progress_pct",
                "added_at", "updated_at", "input_tokens",
                "output_tokens", "cost_usd", "session_id", "data",
            ):
                assert expected in cols, f"{kind} missing {expected}"


# ═════════════════════════════════════════════════════════════════════
# create() — milestone polymorphic parent validation
# ═════════════════════════════════════════════════════════════════════


class TestCreateMilestonePolymorphism:
    def test_milestone_without_parent_kind_rejected(self):
        with pytest.raises(entities.EntityError) as exc:
            entities.create(
                "milestone",
                owner_id="905x",
                original_text="fix it",
                parent_id="bug_abc",
                # no parent_kind
            )
        assert "parent_kind" in str(exc.value)

    def test_milestone_without_parent_id_rejected(self):
        with pytest.raises(entities.EntityError) as exc:
            entities.create(
                "milestone",
                owner_id="905x",
                original_text="fix it",
                parent_kind="bug",
                # no parent_id
            )
        assert "parent_id" in str(exc.value)

    def test_milestone_with_invalid_parent_kind_rejected(self):
        with pytest.raises(entities.EntityError) as exc:
            entities.create(
                "milestone",
                owner_id="905x",
                original_text="fix it",
                parent_kind="feature",   # invalid — milestones only attach to bug/task
                parent_id="feat_abc",
            )
        assert "parent_kind" in str(exc.value)


# ═════════════════════════════════════════════════════════════════════
# create() — default status per kind + DB call shape (mocked)
# ═════════════════════════════════════════════════════════════════════


class TestCreateDefaults:
    @pytest.fixture
    def mock_db(self):
        with patch("v2.entities.db") as mock_db:
            cur = MagicMock()
            cur.__enter__ = lambda self: self
            cur.__exit__ = lambda self, *a: None
            cur.fetchone.return_value = {
                "id": "ms_xxx", "status": "analyzing", "progress_pct": 0,
            }
            mock_db.get_cursor.return_value = cur
            yield mock_db, cur

    def test_feature_defaults_to_intake(self, mock_db):
        _, cur = mock_db
        entities.create("feature", owner_id="905x", original_text="add thing")
        # Inspect the values passed — 'intake' must be the status
        call_args = cur.execute.call_args
        sql, values = call_args[0]
        # find status position by looking at the SQL
        assert "intake" in values

    def test_user_story_defaults_to_intake(self, mock_db):
        _, cur = mock_db
        entities.create("user_story", owner_id="905x", original_text="story")
        _, values = cur.execute.call_args[0]
        assert "intake" in values

    def test_bug_defaults_to_analyzing(self, mock_db):
        _, cur = mock_db
        entities.create("bug", owner_id="905x", original_text="broken")
        _, values = cur.execute.call_args[0]
        assert "analyzing" in values

    def test_task_defaults_to_analyzing(self, mock_db):
        _, cur = mock_db
        entities.create("task", owner_id="905x", original_text="work")
        _, values = cur.execute.call_args[0]
        assert "analyzing" in values

    def test_milestone_defaults_to_analyzing(self, mock_db):
        _, cur = mock_db
        entities.create(
            "milestone",
            owner_id="905x",
            original_text="slice",
            parent_kind="bug",
            parent_id="bug_abc",
        )
        _, values = cur.execute.call_args[0]
        assert "analyzing" in values
        # Milestones also pass parent_kind and parent_id
        assert "bug" in values
        assert "bug_abc" in values


# ═════════════════════════════════════════════════════════════════════
# transition() — field gating + payload construction
# ═════════════════════════════════════════════════════════════════════


class TestTransition:
    @pytest.fixture
    def mock_db(self):
        with patch("v2.entities.db") as mock_db:
            cur = MagicMock()
            cur.__enter__ = lambda self: self
            cur.__exit__ = lambda self, *a: None
            cur.fetchone.return_value = {"id": "ms_xxx", "status": "complete"}
            mock_db.get_cursor.return_value = cur
            yield mock_db, cur

    def test_invalid_status_raises(self, mock_db):
        with pytest.raises(entities.EntityError):
            entities.transition("bug", "bug_x", "nonsense")

    def test_status_set_and_updated_at_always(self, mock_db):
        _, cur = mock_db
        entities.transition("milestone", "ms_x", "complete")
        sql, values = cur.execute.call_args[0]
        assert "status = %s" in sql
        assert "updated_at = NOW()" in sql
        assert "complete" in values

    def test_changed_by_and_reason_stashed_in_data(self, mock_db):
        _, cur = mock_db
        entities.transition(
            "bug", "bug_x", "analysis_ready",
            changed_by="905xxx", reason="analysis returned",
        )
        sql, values = cur.execute.call_args[0]
        # changed_by + reason get merged into data JSONB
        assert "jsonb_build_object" in sql
        assert "905xxx" in values
        assert "analysis returned" in values

    def test_milestone_complete_auto_sets_progress_to_100(self, mock_db):
        _, cur = mock_db
        entities.transition("milestone", "ms_x", "complete")
        sql, _ = cur.execute.call_args[0]
        assert "progress_pct = 100" in sql

    def test_milestone_cancelled_auto_sets_progress_to_0(self, mock_db):
        _, cur = mock_db
        entities.transition("milestone", "ms_x", "cancelled")
        sql, _ = cur.execute.call_args[0]
        assert "progress_pct = 0" in sql

    def test_non_milestone_does_not_auto_set_progress(self, mock_db):
        # Parents have progress set by triggers, not by this function.
        _, cur = mock_db
        entities.transition("bug", "bug_x", "complete")
        sql, _ = cur.execute.call_args[0]
        # Neither 100 nor 0 should appear as a progress literal for bugs
        assert "progress_pct = 100" not in sql
        assert "progress_pct = 0" not in sql

    def test_explicit_progress_overrides_default(self, mock_db):
        _, cur = mock_db
        entities.transition("milestone", "ms_x", "executing", progress_pct=60)
        sql, values = cur.execute.call_args[0]
        assert "progress_pct = %s" in sql
        assert 60 in values

    def test_content_fields_only_set_when_provided(self, mock_db):
        _, cur = mock_db
        entities.transition(
            "bug", "bug_x", "analysis_ready",
            analysis="some text",
        )
        sql, values = cur.execute.call_args[0]
        assert "analysis = %s" in sql
        assert "some text" in values
        # Fields NOT provided must not appear
        assert "plan = %s" not in sql
        assert "summary = %s" not in sql
        assert "pr_url = %s" not in sql

    def test_token_and_cost_are_incremental(self, mock_db):
        # Tokens and cost ADD to the current value, not overwrite
        _, cur = mock_db
        entities.transition(
            "milestone", "ms_x", "analysis_ready",
            input_tokens=500, output_tokens=200, cost_usd=0.003,
        )
        sql, values = cur.execute.call_args[0]
        assert "input_tokens = input_tokens + %s" in sql
        assert "output_tokens = output_tokens + %s" in sql
        assert "cost_usd = cost_usd + %s" in sql
        assert 500 in values
        assert 200 in values
        assert 0.003 in values

    def test_complete_sets_solved_at_coalesce(self, mock_db):
        _, cur = mock_db
        entities.transition("milestone", "ms_x", "complete")
        sql, _ = cur.execute.call_args[0]
        assert "solved_at = COALESCE(solved_at, NOW())" in sql

    def test_analyzing_triggers_reopened_at_if_previously_solved(self, mock_db):
        _, cur = mock_db
        entities.transition("bug", "bug_x", "analyzing")
        sql, _ = cur.execute.call_args[0]
        assert "reopened_at = CASE WHEN solved_at IS NOT NULL" in sql
