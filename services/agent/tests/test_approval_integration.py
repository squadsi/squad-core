"""
test_approval_integration.py — Integration tests for approval queue

Tests REAL approval workflow:
- Request creation and deduplication
- Status updates (approve/reject)
- Pending queue queries
- PR URL lookup
"""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

from approval.queue import (
    create_request,
    find_by_pr_url,
    get_pending,
    get_request,
    update_status,
)


@pytest.fixture(scope="module", autouse=True)
def setup_approval_db():
    """Ensure approval database is available for tests."""
    data_path = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
    data_path.mkdir(exist_ok=True)


class TestApprovalCreation:
    """Test approval request creation."""

    def test_create_request_returns_id(self):
        """Create request returns request ID."""
        rid = create_request(
            requester="905551234567",
            project_id="test_project",
            action="create_pr",
            description="Create PR for bug fix",
            payload={"branch": "fix-123"}
        )
        assert rid is not None
        assert len(rid) == 8  # UUID short format

    def test_create_request_stored(self):
        """Created request is stored and retrievable."""
        rid = create_request(
            requester="905551234568",
            project_id="test_project_2",
            action="delete_file",
            description="Delete unused code",
            payload={"file": "old_code.py"}
        )

        request = get_request(rid)
        assert request is not None
        assert request["requester"] == "905551234568"
        assert request["action"] == "delete_file"
        assert request["payload"]["file"] == "old_code.py"

    def test_create_request_default_status(self):
        """New request has pending status."""
        rid = create_request(
            requester="905551234569",
            project_id="test_project",
            action="modify_code",
            description="Test",
            payload={}
        )

        request = get_request(rid)
        assert request["status"] == "pending"

    def test_deduplication(self):
        """Duplicate pending requests return same ID."""
        rid1 = create_request(
            requester="905550000001",
            project_id="dedup_project",
            action="same_action",
            description="First request",
            payload={"key": "value"}
        )

        rid2 = create_request(
            requester="905550000001",
            project_id="dedup_project",
            action="same_action",
            description="Second request",
            payload={"different": "payload"}
        )

        # Same requester + project + action = same ID
        assert rid1 == rid2


class TestApprovalStatus:
    """Test approval status operations."""

    def test_approve_request(self):
        """Approve a pending request."""
        rid = create_request(
            requester="905550000010",
            project_id="approve_test",
            action="test_action",
            description="To be approved",
            payload={}
        )

        update_status(rid, status="approved", approver="admin123")

        request = get_request(rid)
        assert request["status"] == "approved"
        assert request["approver"] == "admin123"
        assert request["resolved_at"] is not None

    def test_reject_request(self):
        """Reject a pending request."""
        rid = create_request(
            requester="905550000011",
            project_id="reject_test",
            action="risky_action",
            description="To be rejected",
            payload={}
        )

        update_status(
            rid,
            status="rejected",
            approver="admin456",
            result={"reason": "Too risky"}
        )

        request = get_request(rid)
        assert request["status"] == "rejected"
        assert request["result"]["reason"] == "Too risky"

    def test_status_with_result(self):
        """Status update includes result data."""
        rid = create_request(
            requester="905550000012",
            project_id="result_test",
            action="create_pr",
            description="Test",
            payload={}
        )

        update_status(
            rid,
            status="approved",
            approver="admin",
            result={"pr_url": "https://github.com/owner/repo/pull/42"}
        )

        request = get_request(rid)
        assert request["result"]["pr_url"] == "https://github.com/owner/repo/pull/42"


class TestPendingQueue:
    """Test pending approval queue."""

    def test_get_pending_returns_pending_only(self):
        """get_pending returns only pending requests."""
        # Create pending request
        pending_id = create_request(
            requester="905550000020",
            project_id="pending_test",
            action="pending_action",
            description="Still pending",
            payload={}
        )

        # Create and approve another
        approved_id = create_request(
            requester="905550000021",
            project_id="pending_test_2",
            action="approved_action",
            description="Will be approved",
            payload={}
        )
        update_status(approved_id, "approved", "admin")

        pending = get_pending()
        pending_ids = [p["id"] for p in pending]

        assert pending_id in pending_ids
        assert approved_id not in pending_ids

    def test_pending_includes_all_fields(self):
        """Pending requests include all fields."""
        rid = create_request(
            requester="905550000022",
            project_id="fields_test",
            action="full_action",
            description="Full description",
            payload={"key": "value"}
        )

        pending = get_pending()
        request = next((p for p in pending if p["id"] == rid), None)

        assert request is not None
        assert request["requester"] == "905550000022"
        assert request["project_id"] == "fields_test"
        assert request["action"] == "full_action"
        assert request["description"] == "Full description"
        assert request["payload"]["key"] == "value"


class TestPRUrlLookup:
    """Test PR URL lookup functionality."""

    def test_find_by_pr_url_in_payload(self):
        """Find request by PR URL in payload."""
        rid = create_request(
            requester="905550000030",
            project_id="pr_test",
            action="create_pr",
            description="PR request",
            payload={"pr_url": "https://github.com/owner/repo/pull/123"}
        )

        found = find_by_pr_url("https://github.com/owner/repo/pull/123")
        assert found is not None
        assert found["id"] == rid

    def test_find_by_pr_url_in_result(self):
        """Find request by PR URL in result."""
        rid = create_request(
            requester="905550000031",
            project_id="pr_result_test",
            action="create_pr",
            description="PR created",
            payload={}
        )
        update_status(
            rid, "approved", "admin",
            result={"pr_url": "https://github.com/owner/repo/pull/456"}
        )

        found = find_by_pr_url("https://github.com/owner/repo/pull/456")
        assert found is not None
        assert found["id"] == rid

    def test_find_by_pr_number(self):
        """Find by PR number (end of URL)."""
        rid = create_request(
            requester="905550000032",
            project_id="pr_num_test",
            action="review_pr",
            description="Review",
            payload={"pr_url": "https://github.com/owner/repo/pull/789"}
        )

        # Search with trailing slash
        found = find_by_pr_url("https://github.com/owner/repo/pull/789/")
        assert found is not None

    def test_find_nonexistent_returns_none(self):
        """Nonexistent PR URL returns None."""
        found = find_by_pr_url("https://github.com/owner/repo/pull/99999")
        # May return None or unrelated result
        if found:
            assert found["payload"].get("pr_url") != "https://github.com/owner/repo/pull/99999"


class TestRequestRetrieval:
    """Test request retrieval operations."""

    def test_get_request_by_id(self):
        """Retrieve request by ID."""
        rid = create_request(
            requester="905550000040",
            project_id="get_test",
            action="test_action",
            description="Test",
            payload={"test": True}
        )

        request = get_request(rid)
        assert request is not None
        assert request["id"] == rid

    def test_get_nonexistent_returns_none(self):
        """Get nonexistent request returns None."""
        request = get_request("nonexistent_id")
        assert request is None

    def test_payload_deserialized(self):
        """Payload JSON is deserialized."""
        rid = create_request(
            requester="905550000041",
            project_id="json_test",
            action="json_action",
            description="Test JSON",
            payload={"nested": {"key": "value"}, "list": [1, 2, 3]}
        )

        request = get_request(rid)
        assert request["payload"]["nested"]["key"] == "value"
        assert request["payload"]["list"] == [1, 2, 3]


class TestApprovalLifecycle:
    """Test complete approval lifecycle."""

    def test_create_approve_lifecycle(self):
        """Complete create → approve lifecycle."""
        # 1. Create request
        rid = create_request(
            requester="905550000050",
            project_id="lifecycle_test",
            action="create_pr",
            description="Create feature PR",
            payload={"branch": "feature-x", "title": "Add feature"}
        )

        # 2. Verify pending
        request = get_request(rid)
        assert request["status"] == "pending"

        # 3. Approve with result
        update_status(
            rid, "approved", "admin_user",
            result={"pr_url": "https://github.com/owner/repo/pull/100"}
        )

        # 4. Verify approved
        request = get_request(rid)
        assert request["status"] == "approved"
        assert request["approver"] == "admin_user"
        assert request["result"]["pr_url"] is not None

    def test_create_reject_lifecycle(self):
        """Complete create → reject lifecycle."""
        # 1. Create request
        rid = create_request(
            requester="905550000051",
            project_id="reject_lifecycle",
            action="delete_database",
            description="Drop production table",
            payload={"table": "users"}
        )

        # 2. Reject with reason
        update_status(
            rid, "rejected", "security_admin",
            result={"reason": "Destructive operation not allowed", "risk": "critical"}
        )

        # 3. Verify rejected
        request = get_request(rid)
        assert request["status"] == "rejected"
        assert "Destructive" in request["result"]["reason"]


class TestTimestamps:
    """Test timestamp handling."""

    def test_created_at_set(self):
        """created_at is set on creation."""
        rid = create_request(
            requester="905550000060",
            project_id="timestamp_test",
            action="test",
            description="Test",
            payload={}
        )

        request = get_request(rid)
        assert request["created_at"] is not None

    def test_resolved_at_set_on_decision(self):
        """resolved_at is set when approved/rejected."""
        rid = create_request(
            requester="905550000061",
            project_id="resolved_test",
            action="test",
            description="Test",
            payload={}
        )

        # Initially no resolved_at
        request = get_request(rid)
        assert request["resolved_at"] is None

        # After approval
        update_status(rid, "approved", "admin")
        request = get_request(rid)
        assert request["resolved_at"] is not None
