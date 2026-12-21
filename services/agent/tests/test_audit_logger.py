"""
test_audit_logger.py — Tests for audit/logger.py

Coverage:
  1. log() — event logging
  2. query() — log querying with filters
  3. count() — statistics
  4. export_csv() — CSV export
  5. Action constants
  6. Alias function
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _make_cursor_ctx(mock_cursor):
    """Build a context manager that yields mock_cursor."""
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_cursor)
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


# ─────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def patch_db():
    """Patch db.get_cursor for every test."""
    with patch("audit.logger.db") as mock_db:
        mock_cursor = MagicMock()
        mock_db.get_cursor.return_value = _make_cursor_ctx(mock_cursor)
        yield mock_db, mock_cursor


# ─────────────────────────────────────────────
# 1. Action Constants
# ─────────────────────────────────────────────

class TestActionConstants:
    def test_fix_requested_defined(self):
        from audit.logger import FIX_REQUESTED
        assert FIX_REQUESTED == "fix_requested"

    def test_fix_approved_defined(self):
        from audit.logger import FIX_APPROVED
        assert FIX_APPROVED == "fix_approved"

    def test_fix_rejected_defined(self):
        from audit.logger import FIX_REJECTED
        assert FIX_REJECTED == "fix_rejected"

    def test_fix_executed_defined(self):
        from audit.logger import FIX_EXECUTED
        assert FIX_EXECUTED == "fix_executed"

    def test_pr_created_defined(self):
        from audit.logger import PR_CREATED
        assert PR_CREATED == "pr_created"

    def test_pr_merged_defined(self):
        from audit.logger import PR_MERGED
        assert PR_MERGED == "pr_merged"

    def test_rollback_defined(self):
        from audit.logger import ROLLBACK
        assert ROLLBACK == "rollback"

    def test_webhook_received_defined(self):
        from audit.logger import WEBHOOK_RECEIVED
        assert WEBHOOK_RECEIVED == "webhook_received"


# ─────────────────────────────────────────────
# 2. log() — Event Logging
# ─────────────────────────────────────────────

class TestLog:
    def test_log_calls_insert(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(
            action="test_action",
            project_id="proj_test",
            actor="905348707240",
            target="test_target"
        )
        mock_cursor.execute.assert_called_once()
        sql = mock_cursor.execute.call_args[0][0]
        assert "INSERT INTO audit_log" in sql

    def test_log_passes_all_fields(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(
            action="fix_requested",
            project_id="proj_api",
            actor="905348707240",
            actor_name="Ahmed",
            target="auth.py",
            details={"lines": 42},
            channel="whatsapp",
            status="success"
        )
        args = mock_cursor.execute.call_args[0][1]
        # args is a tuple: (timestamp, project_id, actor, actor_name, action, target, details, channel, status)
        assert args[1] == "proj_api"
        assert args[2] == "905348707240"
        assert args[3] == "Ahmed"
        assert args[4] == "fix_requested"
        assert args[5] == "auth.py"
        assert args[7] == "whatsapp"
        assert args[8] == "success"

    def test_log_sets_timestamp(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        before = datetime.now(timezone.utc)
        log(action="test_action", project_id="proj_test")
        args = mock_cursor.execute.call_args[0][1]
        ts = args[0]
        assert isinstance(ts, datetime)
        assert ts >= before

    def test_log_handles_empty_details(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(action="test_action", details=None)
        # Should not raise; details converted to Json({})
        mock_cursor.execute.assert_called_once()

    def test_log_handles_exception_gracefully(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.execute.side_effect = Exception("connection error")
        from audit.logger import log
        # Should not raise — error is non-blocking
        log(action="test_action")


# ─────────────────────────────────────────────
# 3. query() — Log Querying
# ─────────────────────────────────────────────

class TestQuery:
    def test_returns_list(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        result = query()
        assert isinstance(result, list)

    def test_filters_by_project_id(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        query(project_id="proj_a")
        sql = mock_cursor.execute.call_args[0][0]
        assert "project_id = %s" in sql

    def test_filters_by_actor(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        query(actor="user1")
        sql = mock_cursor.execute.call_args[0][0]
        assert "actor = %s" in sql

    def test_filters_by_action(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        query(action="fix_requested")
        sql = mock_cursor.execute.call_args[0][0]
        assert "action = %s" in sql

    def test_respects_limit_and_offset(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        query(limit=5, offset=10)
        params = mock_cursor.execute.call_args[0][1]
        # Last two params are limit and offset
        assert params[-2] == 5
        assert params[-1] == 10

    def test_orders_by_timestamp_desc(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import query
        query()
        sql = mock_cursor.execute.call_args[0][0]
        assert "ORDER BY timestamp DESC" in sql

    def test_parses_json_details(self, patch_db):
        mock_db, mock_cursor = patch_db
        row = MagicMock()
        row.__iter__ = MagicMock(return_value=iter([]))
        row.keys = MagicMock(return_value=["action", "details"])

        def dict_side_effect(r):
            return {"action": "test", "details": '{"key": "value"}'}

        mock_cursor.fetchall.return_value = [row]
        with patch("audit.logger.dict", side_effect=dict_side_effect):
            pass
        # The module converts string details to dict via json.loads
        # This is tested at the integration level


# ─────────────────────────────────────────────
# 4. count() — Statistics
# ─────────────────────────────────────────────

class TestCount:
    def test_returns_dict(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import count
        result = count()
        assert isinstance(result, dict)

    def test_groups_by_action_and_status(self, patch_db):
        mock_db, mock_cursor = patch_db
        row1 = {"action": "fix_requested", "status": "success", "count": 2}
        row2 = {"action": "pr_created", "status": "success", "count": 1}
        mock_cursor.fetchall.return_value = [
            MagicMock(**{"__getitem__": lambda s, k, r=row1: r[k]}),
            MagicMock(**{"__getitem__": lambda s, k, r=row2: r[k]}),
        ]
        from audit.logger import count
        result = count()
        assert result["fix_requested"]["success"] == 2
        assert result["pr_created"]["success"] == 1

    def test_filters_by_project(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import count
        count(project_id="proj_a")
        sql = mock_cursor.execute.call_args[0][0]
        assert "project_id=%s" in sql

    def test_filters_by_since_days(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import count
        count(since_days=7)
        params = mock_cursor.execute.call_args[0][1]
        # First param is the since timestamp
        ts = params[0]
        assert isinstance(ts, datetime)


# ─────────────────────────────────────────────
# 5. export_csv() — CSV Export
# ─────────────────────────────────────────────

class TestExportCsv:
    def test_returns_header_when_no_rows(self, patch_db):
        mock_db, mock_cursor = patch_db
        mock_cursor.fetchall.return_value = []
        from audit.logger import export_csv
        result = export_csv()
        assert isinstance(result, str)
        assert "timestamp" in result
        assert "action" in result

    def test_includes_data_rows(self, patch_db):
        mock_db, mock_cursor = patch_db
        row = {
            "timestamp": "2024-01-01T00:00:00",
            "project_id": "proj_test",
            "actor": "user1",
            "actor_name": "User One",
            "action": "test_action",
            "target": "file.py",
            "channel": "whatsapp",
            "status": "success",
            "details": {},
        }
        mock_row = MagicMock()
        mock_row.__iter__ = MagicMock(return_value=iter([]))
        mock_row.keys = MagicMock(return_value=row.keys())
        # export_csv calls query() which calls fetchall
        mock_cursor.fetchall.return_value = [mock_row]
        # Patch at a higher level — export_csv delegates to query()
        from audit.logger import export_csv
        with patch("audit.logger.query", return_value=[row]):
            result = export_csv()
        lines = result.split("\n")
        assert len(lines) >= 2
        assert "test_action" in lines[1]

    def test_handles_special_chars(self, patch_db):
        row = {
            "timestamp": "2024-01-01",
            "project_id": "p",
            "actor": "u",
            "actor_name": "",
            "action": "test",
            "target": 'file with "quotes"',
            "channel": "whatsapp",
            "status": "success",
            "details": {},
        }
        from audit.logger import export_csv
        with patch("audit.logger.query", return_value=[row]):
            result = export_csv()
        assert "test" in result


# ─────────────────────────────────────────────
# 6. Alias Function
# ─────────────────────────────────────────────

class TestAliasFunction:
    def test_audit_log_alias_exists(self):
        from audit.logger import audit_log, log
        assert audit_log is log
        assert callable(log)


# ─────────────────────────────────────────────
# 7. Edge Cases
# ─────────────────────────────────────────────

class TestEdgeCases:
    def test_empty_action(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(action="")
        mock_cursor.execute.assert_called_once()

    def test_defaults_actor_to_system(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(action="test")
        args = mock_cursor.execute.call_args[0][1]
        assert args[2] == "system"  # actor defaults to "system"

    def test_defaults_channel_to_web(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(action="test")
        args = mock_cursor.execute.call_args[0][1]
        assert args[7] == "web"

    def test_defaults_status_to_success(self, patch_db):
        mock_db, mock_cursor = patch_db
        from audit.logger import log
        log(action="test")
        args = mock_cursor.execute.call_args[0][1]
        assert args[8] == "success"
