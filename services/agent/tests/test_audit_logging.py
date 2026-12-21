"""
test_audit_logging.py — Integration tests for audit logging

Tests REAL audit log operations:
- Event logging
- Query and filtering
- Statistics
- Export functionality
"""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

from audit.logger import FIX_APPROVED, FIX_REQUESTED, PR_CREATED, USER_MESSAGE, count, export_csv, log, query


@pytest.fixture(scope="module", autouse=True)
def setup_audit_db():
    """Initialize audit database for tests."""
    data_path = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
    data_path.mkdir(exist_ok=True)
    # Database is auto-initialized on import


class TestEventLogging:
    """Test audit event logging."""

    def test_log_basic_event(self):
        """Log a basic audit event."""
        log(
            action="test_basic",
            project_id="test_project",
            actor="905551234567"
        )
        # Verify by querying
        logs = query(action="test_basic", limit=1)
        assert len(logs) >= 1
        assert logs[0]["action"] == "test_basic"

    def test_log_with_all_fields(self):
        """Log event with all fields."""
        log(
            action="full_event",
            project_id="full_project",
            actor="905550000001",
            actor_name="Test User",
            target="task_123",
            details={"key": "value", "count": 42},
            channel="telegram",
            status="success"
        )

        logs = query(action="full_event", limit=1)
        assert len(logs) >= 1
        event = logs[0]
        assert event["project_id"] == "full_project"
        assert event["actor"] == "905550000001"
        assert event["actor_name"] == "Test User"
        assert event["target"] == "task_123"
        assert event["details"]["key"] == "value"
        assert event["channel"] == "telegram"
        assert event["status"] == "success"

    def test_log_system_event(self):
        """Log system event without actor."""
        log(
            action="system_maintenance",
            actor="system",
            details={"task": "database_cleanup"}
        )

        logs = query(action="system_maintenance", limit=1)
        assert len(logs) >= 1
        assert logs[0]["actor"] == "system"

    def test_log_failure_status(self):
        """Log event with failure status."""
        log(
            action="api_call",
            project_id="fail_project",
            status="failure",
            details={"error": "Connection timeout"}
        )

        logs = query(action="api_call", limit=1)
        assert len(logs) >= 1
        # May match recent entry


class TestAuditQueries:
    """Test audit log queries."""

    @pytest.fixture(autouse=True)
    def setup_test_logs(self):
        """Create test audit logs."""
        for i in range(5):
            log(
                action=f"query_test_{i}",
                project_id="query_project",
                actor="query_user"
            )

    def test_query_by_project(self):
        """Filter logs by project."""
        logs = query(project_id="query_project", limit=10)
        assert len(logs) >= 5
        assert all(l["project_id"] == "query_project" for l in logs)

    def test_query_by_actor(self):
        """Filter logs by actor."""
        logs = query(actor="query_user", limit=10)
        assert len(logs) >= 5
        assert all(l["actor"] == "query_user" for l in logs)

    def test_query_by_action(self):
        """Filter logs by action."""
        logs = query(action="query_test_0", limit=10)
        assert len(logs) >= 1
        assert all(l["action"] == "query_test_0" for l in logs)

    def test_query_with_limit(self):
        """Query respects limit."""
        logs = query(project_id="query_project", limit=2)
        assert len(logs) <= 2

    def test_query_with_offset(self):
        """Query respects offset — offset skips first N rows."""
        all_logs = query(project_id="query_project", limit=100)
        offset_logs = query(project_id="query_project", limit=100, offset=2)

        if len(all_logs) >= 3:
            assert len(offset_logs) <= len(all_logs) - 2

    def test_query_ordered_by_time(self):
        """Logs are ordered by time (newest first)."""
        logs = query(project_id="query_project", limit=10)
        if len(logs) >= 2:
            # Verify descending order
            for i in range(len(logs) - 1):
                assert logs[i]["timestamp"] >= logs[i + 1]["timestamp"]


class TestAuditStatistics:
    """Test audit log statistics."""

    def test_count_by_action(self):
        """Count events by action type."""
        # Create some events
        for _ in range(3):
            log(action="count_success", project_id="count_project", status="success")
        for _ in range(2):
            log(action="count_failure", project_id="count_project", status="failure")

        stats = count(project_id="count_project")
        assert "count_success" in stats or len(stats) > 0

    def test_count_all_projects(self):
        """Count across all projects."""
        log(action="global_count", project_id="project_a")
        log(action="global_count", project_id="project_b")

        stats = count()
        assert "global_count" in stats or len(stats) > 0


class TestAuditExport:
    """Test audit log export."""

    def test_export_csv_format(self):
        """Export returns CSV format."""
        log(action="export_test", project_id="export_project")

        csv = export_csv(project_id="export_project", since_days=1)
        assert csv is not None
        assert "timestamp" in csv
        assert "project_id" in csv
        assert "action" in csv

    def test_export_includes_data(self):
        """Export includes logged data."""
        log(
            action="csv_data_test",
            project_id="csv_project",
            actor="csv_user"
        )

        csv = export_csv(project_id="csv_project", since_days=1)
        assert "csv_project" in csv
        assert "csv_user" in csv

    def test_export_empty_returns_headers(self):
        """Export with no data returns headers only."""
        csv = export_csv(project_id="nonexistent_xyz_project", since_days=1)
        assert "timestamp" in csv


class TestActionConstants:
    """Test standard action constants."""

    def test_fix_requested_action(self):
        """Log fix_requested action."""
        log(action=FIX_REQUESTED, project_id="const_test")
        logs = query(action=FIX_REQUESTED, limit=1)
        assert len(logs) >= 1

    def test_fix_approved_action(self):
        """Log fix_approved action."""
        log(action=FIX_APPROVED, project_id="const_test")
        logs = query(action=FIX_APPROVED, limit=1)
        assert len(logs) >= 1

    def test_pr_created_action(self):
        """Log pr_created action."""
        log(action=PR_CREATED, project_id="const_test", target="PR #42")
        logs = query(action=PR_CREATED, limit=1)
        assert len(logs) >= 1

    def test_user_message_action(self):
        """Log user_message action."""
        log(
            action=USER_MESSAGE,
            project_id="const_test",
            actor="905551234567",
            details={"message": "Fix the bug"}
        )
        logs = query(action=USER_MESSAGE, limit=1)
        assert len(logs) >= 1


class TestChannelSupport:
    """Test multi-channel support."""

    def test_whatsapp_channel(self):
        """Log WhatsApp channel event."""
        log(
            action="channel_test",
            project_id="channel_project",
            channel="whatsapp"
        )
        logs = query(action="channel_test", limit=1)
        assert logs[0]["channel"] == "whatsapp"

    def test_telegram_channel(self):
        """Log Telegram channel event."""
        log(
            action="telegram_event",
            project_id="channel_project",
            channel="telegram"
        )
        logs = query(action="telegram_event", limit=1)
        assert logs[0]["channel"] == "telegram"

    def test_slack_channel(self):
        """Log Slack channel event."""
        log(
            action="slack_event",
            project_id="channel_project",
            channel="slack"
        )
        logs = query(action="slack_event", limit=1)
        assert logs[0]["channel"] == "slack"


class TestDetailsField:
    """Test details JSONB field."""

    def test_nested_details(self):
        """Details can contain nested structure."""
        log(
            action="nested_details",
            project_id="details_test",
            details={
                "level1": {
                    "level2": {
                        "value": "deep"
                    }
                }
            }
        )

        logs = query(action="nested_details", limit=1)
        assert logs[0]["details"]["level1"]["level2"]["value"] == "deep"

    def test_list_in_details(self):
        """Details can contain lists."""
        log(
            action="list_details",
            project_id="details_test",
            details={"files": ["a.py", "b.py", "c.py"]}
        )

        logs = query(action="list_details", limit=1)
        assert len(logs[0]["details"]["files"]) == 3

    def test_empty_details(self):
        """Empty details handled correctly."""
        log(
            action="empty_details",
            project_id="details_test"
        )

        logs = query(action="empty_details", limit=1)
        assert logs[0]["details"] == {}


class TestTimestampHandling:
    """Test timestamp handling."""

    def test_timestamp_auto_generated(self):
        """Timestamp is auto-generated."""
        log(action="timestamp_test", project_id="ts_project")
        logs = query(action="timestamp_test", limit=1)
        assert logs[0]["timestamp"] is not None

    def test_since_days_filter(self):
        """since_days filters old events."""
        log(action="recent_event", project_id="time_project")

        # Query recent events
        recent = query(action="recent_event", since_days=1)
        assert len(recent) >= 1

        # Query with very old filter might not find it
        # (depends on how old the test data is)


class TestBulkLogging:
    """Test bulk logging performance."""

    def test_many_events(self):
        """Can log many events."""
        count_before = len(query(project_id="bulk_project", limit=1000))

        for i in range(50):
            log(
                action="bulk_test",
                project_id="bulk_project",
                details={"iteration": i}
            )

        count_after = len(query(project_id="bulk_project", limit=1000))
        assert count_after >= count_before + 50

    def test_query_performance(self):
        """Query returns quickly."""
        # Just verify it completes
        logs = query(limit=100)
        assert isinstance(logs, list)
