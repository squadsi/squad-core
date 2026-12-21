"""
test_approval_queue.py — Tests for approval/queue.py

Coverage:
  1. create_request() — creates new requests
  2. get_request() — retrieves by ID
  3. update_status() — updates status
  4. get_pending() — lists pending requests
  5. find_by_pr_url() — searches by PR URL
  6. Deduplication — same requester+project+action
  7. _load() / _save() — compatibility shims
  8. update_field() — partial updates
  9. Payload/Result JSON handling
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _make_cursor_ctx(mock_cursor):
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_cursor)
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


# In-memory store to simulate DB across cursor calls
class FakeApprovalDB:
    def __init__(self):
        self.rows = {}  # id -> dict

    def make_cursor(self):
        mock_cursor = MagicMock()
        db_ref = self

        def execute_side_effect(sql, params=None):
            sql_upper = sql.strip().upper()
            if sql_upper.startswith("SELECT ID FROM APPROVALS") or sql_upper.startswith("SELECT ID"):
                # Dedup check
                if params and len(params) >= 3:
                    requester, project_id, action = params[0], params[1], params[2]
                    for rid, row in db_ref.rows.items():
                        if (row["status"] == "pending" and row["requester"] == requester
                                and row["project_id"] == project_id and row["action"] == action):
                            mock_cursor.fetchone.return_value = {"id": rid}
                            return
                mock_cursor.fetchone.return_value = None
            elif sql_upper.startswith("INSERT INTO APPROVALS"):
                if params:
                    rid = params[0]
                    payload = params[5]
                    # Extract Json wrapper value
                    payload_val = payload.adapted if hasattr(payload, 'adapted') else payload
                    if isinstance(payload_val, str):
                        try:
                            payload_val = json.loads(payload_val)
                        except Exception:
                            payload_val = {}
                    db_ref.rows[rid] = {
                        "id": rid,
                        "requester": params[1],
                        "project_id": params[2],
                        "action": params[3],
                        "description": params[4],
                        "payload": payload_val,
                        "status": "pending" if len(params) <= 7 else (params[6] if isinstance(params[6], str) else "pending"),
                        "approver": None,
                        "result": None,
                        "created_at": params[7] if len(params) > 7 else datetime.now(timezone.utc),
                        "resolved_at": None,
                    }
            elif sql_upper.startswith("SELECT * FROM APPROVALS WHERE ID"):
                rid = params[0] if params else None
                row = db_ref.rows.get(rid)
                if row:
                    mock_row = MagicMock()
                    mock_row.__getitem__ = lambda s, k, r=dict(row): r[k]
                    mock_row.keys = lambda r=dict(row): r.keys()
                    mock_row.__iter__ = lambda s, r=dict(row): iter(r)
                    mock_cursor.fetchone.return_value = mock_row
                else:
                    mock_cursor.fetchone.return_value = None
            elif sql_upper.startswith("SELECT * FROM APPROVALS WHERE STATUS"):
                pending = [r for r in db_ref.rows.values() if r["status"] == "pending"]
                mock_rows = []
                for row in pending:
                    m = MagicMock()
                    m.__getitem__ = lambda s, k, r=dict(row): r[k]
                    m.keys = lambda r=dict(row): r.keys()
                    m.__iter__ = lambda s, r=dict(row): iter(r)
                    mock_rows.append(m)
                mock_cursor.fetchall.return_value = mock_rows
            elif sql_upper.startswith("SELECT * FROM APPROVALS ORDER"):
                all_rows = sorted(db_ref.rows.values(), key=lambda r: str(r.get("created_at", "")), reverse=True)
                mock_rows = []
                for row in all_rows:
                    m = MagicMock()
                    m.__getitem__ = lambda s, k, r=dict(row): r[k]
                    m.keys = lambda r=dict(row): r.keys()
                    m.__iter__ = lambda s, r=dict(row): iter(r)
                    mock_rows.append(m)
                mock_cursor.fetchall.return_value = mock_rows
            elif sql_upper.startswith("SELECT * FROM APPROVALS") and "WHERE" not in sql_upper:
                mock_rows = []
                for row in db_ref.rows.values():
                    m = MagicMock()
                    m.__getitem__ = lambda s, k, r=dict(row): r[k]
                    m.keys = lambda r=dict(row): r.keys()
                    m.__iter__ = lambda s, r=dict(row): iter(r)
                    mock_rows.append(m)
                mock_cursor.fetchall.return_value = mock_rows
            elif sql_upper.startswith("UPDATE APPROVALS"):
                if "SET STATUS" in sql_upper:
                    # update_status: status, approver, resolved_at, result, id
                    status, approver, resolved_at = params[0], params[1], params[2]
                    result_val = params[3]
                    if hasattr(result_val, 'adapted'):
                        result_val = result_val.adapted
                    rid = params[4]
                    if rid in db_ref.rows:
                        db_ref.rows[rid]["status"] = status
                        db_ref.rows[rid]["approver"] = approver
                        db_ref.rows[rid]["resolved_at"] = resolved_at
                        db_ref.rows[rid]["result"] = result_val
                elif "SET PAYLOAD" in sql_upper:
                    # update_field
                    payload_val = params[0]
                    if hasattr(payload_val, 'adapted'):
                        payload_val = payload_val.adapted
                    rid = params[5]
                    if rid in db_ref.rows:
                        db_ref.rows[rid]["payload"] = payload_val
                        db_ref.rows[rid]["status"] = params[1]
                        db_ref.rows[rid]["approver"] = params[2]
                        result_val = params[3]
                        if hasattr(result_val, 'adapted'):
                            result_val = result_val.adapted
                        db_ref.rows[rid]["result"] = result_val
                        db_ref.rows[rid]["resolved_at"] = params[4]

        mock_cursor.execute.side_effect = execute_side_effect
        return mock_cursor


@pytest.fixture(autouse=True)
def patch_db():
    fake = FakeApprovalDB()
    with patch("approval.queue.db") as mock_db:
        mock_db.get_cursor.side_effect = lambda: _make_cursor_ctx(fake.make_cursor())
        yield mock_db, fake


# ─────────────────────────────────────────────
# 1. create_request() — Basic Creation
# ─────────────────────────────────────────────

class TestCreateRequest:
    def test_returns_request_id(self, patch_db):
        from approval.queue import create_request
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Deploy to production",
            payload={"branch": "main"}
        )
        assert isinstance(rid, str)
        assert len(rid) == 8

    def test_creates_retrievable_request(self, patch_db):
        from approval.queue import create_request, get_request
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Deploy to production",
            payload={}
        )
        req = get_request(rid)
        assert req is not None
        assert req["requester"] == "905348707240"
        assert req["project_id"] == "proj_api"
        assert req["action"] == "deploy"
        assert req["status"] == "pending"

    def test_stores_payload(self, patch_db):
        from approval.queue import create_request, get_request
        payload = {"branch": "main", "commit": "abc123"}
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload=payload
        )
        req = get_request(rid)
        assert req["payload"] == payload


# ─────────────────────────────────────────────
# 2. Deduplication
# ─────────────────────────────────────────────

class TestDeduplication:
    def test_duplicate_request_returns_same_id(self, patch_db):
        from approval.queue import create_request
        rid1 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="First request",
            payload={}
        )
        rid2 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Second request",
            payload={}
        )
        assert rid1 == rid2

    def test_different_action_creates_new_request(self, patch_db):
        from approval.queue import create_request
        rid1 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Deploy",
            payload={}
        )
        rid2 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="rollback",
            description="Rollback",
            payload={}
        )
        assert rid1 != rid2

    def test_different_requester_creates_new_request(self, patch_db):
        from approval.queue import create_request
        rid1 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Deploy",
            payload={}
        )
        rid2 = create_request(
            requester="1111111111",
            project_id="proj_api",
            action="deploy",
            description="Deploy",
            payload={}
        )
        assert rid1 != rid2


# ─────────────────────────────────────────────
# 3. get_request()
# ─────────────────────────────────────────────

class TestGetRequest:
    def test_returns_dict(self, patch_db):
        from approval.queue import create_request, get_request
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        req = get_request(rid)
        assert isinstance(req, dict)

    def test_unknown_id_returns_none(self, patch_db):
        from approval.queue import get_request
        req = get_request("nonexistent")
        assert req is None

    def test_has_required_fields(self, patch_db):
        from approval.queue import create_request, get_request
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        req = get_request(rid)
        assert "id" in req
        assert "requester" in req
        assert "project_id" in req
        assert "action" in req
        assert "status" in req
        assert "created_at" in req


# ─────────────────────────────────────────────
# 4. update_status()
# ─────────────────────────────────────────────

class TestUpdateStatus:
    def test_updates_to_approved(self, patch_db):
        from approval.queue import create_request, get_request, update_status
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_status(rid, "approved", approver="1111111111")
        req = get_request(rid)
        assert req["status"] == "approved"
        assert req["approver"] == "1111111111"

    def test_updates_to_rejected(self, patch_db):
        from approval.queue import create_request, get_request, update_status
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_status(rid, "rejected", approver="1111111111")
        req = get_request(rid)
        assert req["status"] == "rejected"

    def test_stores_result(self, patch_db):
        from approval.queue import create_request, get_request, update_status
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        result = {"pr_url": "https://github.com/org/repo/pull/123"}
        update_status(rid, "approved", approver="1111111111", result=result)
        req = get_request(rid)
        assert req["result"] == result

    def test_sets_resolved_at(self, patch_db):
        from approval.queue import create_request, get_request, update_status
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_status(rid, "approved", approver="1111111111")
        req = get_request(rid)
        assert req["resolved_at"] is not None


# ─────────────────────────────────────────────
# 5. get_pending()
# ─────────────────────────────────────────────

class TestGetPending:
    def test_returns_list(self, patch_db):
        from approval.queue import get_pending
        pending = get_pending()
        assert isinstance(pending, list)

    def test_includes_pending_requests(self, patch_db):
        from approval.queue import create_request, get_pending
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        pending = get_pending()
        ids = [r["id"] for r in pending]
        assert rid in ids

    def test_excludes_approved_requests(self, patch_db):
        from approval.queue import create_request, get_pending, update_status
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_status(rid, "approved", approver="1111111111")
        pending = get_pending()
        ids = [r["id"] for r in pending]
        assert rid not in ids


# ─────────────────────────────────────────────
# 6. find_by_pr_url()
# ─────────────────────────────────────────────

class TestFindByPrUrl:
    def test_finds_by_payload_pr_url(self, patch_db):
        from approval.queue import create_request, find_by_pr_url
        pr_url = "https://github.com/org/repo/pull/123"
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={"pr_url": pr_url}
        )
        found = find_by_pr_url(pr_url)
        assert found is not None
        assert found["id"] == rid

    def test_not_found_returns_none(self, patch_db):
        from approval.queue import find_by_pr_url
        found = find_by_pr_url("https://github.com/org/repo/pull/999")
        assert found is None

    def test_empty_url_returns_none(self):
        from approval.queue import find_by_pr_url
        assert find_by_pr_url("") is None
        assert find_by_pr_url(None) is None


# ─────────────────────────────────────────────
# 7. _load() — Compatibility Shim
# ─────────────────────────────────────────────

class TestLoadCompat:
    def test_returns_dict(self, patch_db):
        from approval.queue import _load
        data = _load()
        assert isinstance(data, dict)

    def test_includes_all_requests(self, patch_db):
        from approval.queue import _load, create_request
        rid1 = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test 1",
            payload={}
        )
        rid2 = create_request(
            requester="1111111111",
            project_id="proj_api",
            action="rollback",
            description="Test 2",
            payload={}
        )
        data = _load()
        assert rid1 in data
        assert rid2 in data


# ─────────────────────────────────────────────
# 8. update_field()
# ─────────────────────────────────────────────

class TestUpdateField:
    def test_updates_payload_field(self, patch_db):
        from approval.queue import create_request, get_request, update_field
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_field(rid, preview_url="https://preview.example.com")
        req = get_request(rid)
        assert req["payload"]["preview_url"] == "https://preview.example.com"

    def test_updates_status_field(self, patch_db):
        from approval.queue import create_request, get_request, update_field
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_field(rid, status="in_progress")
        req = get_request(rid)
        assert req["status"] == "in_progress"

    def test_unknown_id_no_error(self, patch_db):
        from approval.queue import update_field
        update_field("nonexistent", status="approved")

    def test_no_fields_no_error(self, patch_db):
        from approval.queue import create_request, update_field
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        update_field(rid)


# ─────────────────────────────────────────────
# 9. Payload/Result JSON Handling
# ─────────────────────────────────────────────

class TestPayloadJsonHandling:
    def test_complex_payload_roundtrip(self, patch_db):
        from approval.queue import create_request, get_request
        payload = {
            "changes": [
                {"file": "src/app.py", "action": "modify"},
                {"file": "src/utils.py", "action": "create"}
            ],
            "metadata": {
                "branch": "feature/123",
                "commit": "abc123def456"
            }
        }
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload=payload
        )
        req = get_request(rid)
        assert req["payload"] == payload

    def test_empty_payload(self, patch_db):
        from approval.queue import create_request, get_request
        rid = create_request(
            requester="905348707240",
            project_id="proj_api",
            action="deploy",
            description="Test",
            payload={}
        )
        req = get_request(rid)
        assert req["payload"] == {}
