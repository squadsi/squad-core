"""Tests for identity.approvers — owner + super_admin resolution."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from identity.approvers import (
    Approver,
    get_primary_approver,
    is_approver,
    list_approvers,
    pick_channel,
)


class _FakeCursor:
    """Stand-in for db.get_cursor()'s context-managed cursor."""

    def __init__(self, queries: list[tuple[str, list[dict]]]):
        # queries: list of (substring-to-match, rows-to-return)
        self._queries = queries
        self._last_rows: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql: str, params=None):
        sql_norm = " ".join(sql.split())
        for needle, rows in self._queries:
            if needle in sql_norm:
                self._last_rows = list(rows)
                return
        self._last_rows = []

    def fetchone(self):
        return self._last_rows[0] if self._last_rows else None

    def fetchall(self):
        return list(self._last_rows)


def _fake_db_with(queries: list[tuple[str, list[dict]]]):
    """Build a patched `db` module whose `get_cursor()` returns our fake."""
    fake = MagicMock()
    fake.get_cursor = lambda: _FakeCursor(queries)
    return fake


def test_list_approvers_empty_tenant() -> None:
    assert list_approvers("") == []
    assert list_approvers("   ") == []


def test_list_approvers_returns_owner_and_super_admins() -> None:
    queries = [
        # tenants.owner_id lookup
        ("FROM tenants WHERE id", [{"owner_id": "u_owner_123"}]),
        # users lookup (role IN owner, super_admin) — owner first per ORDER BY
        ("FROM users WHERE tenant_id", [
            {"id": "u_owner_123", "email": "owner@x.com", "name": "Owner",
             "role": "owner", "phone": ""},
            {"id": "u_admin_1", "email": "admin1@x.com", "name": "Admin One",
             "role": "super_admin", "phone": "905111111111"},
            {"id": "u_admin_2", "email": "admin2@x.com", "name": "",
             "role": "super_admin", "phone": "905222222222"},
        ]),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        approvers = list_approvers("tenant_abc")
    finally:
        del sys.modules["db"]

    assert len(approvers) == 3
    assert approvers[0].user_id == "u_owner_123"
    assert approvers[0].role == "owner"
    assert approvers[0].email == "owner@x.com"
    assert approvers[1].role == "super_admin"
    # Name fallback: u_admin_2 had blank name → email local-part used.
    assert approvers[2].name == "admin2"


def test_list_approvers_dedupes_when_owner_in_users_table() -> None:
    """tenants.owner_id matches a user already returned by the users
    query — we must not return the owner twice."""
    queries = [
        ("FROM tenants WHERE id", [{"owner_id": "u_owner_x"}]),
        ("FROM users WHERE tenant_id", [
            {"id": "u_owner_x", "email": "o@x.com", "name": "O",
             "role": "owner", "phone": ""},
            {"id": "u_admin_y", "email": "a@x.com", "name": "A",
             "role": "super_admin", "phone": ""},
        ]),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        approvers = list_approvers("t_x")
    finally:
        del sys.modules["db"]
    # u_owner_x must appear exactly once.
    user_ids = [a.user_id for a in approvers]
    assert user_ids.count("u_owner_x") == 1


def test_list_approvers_handles_orphan_tenant_owner() -> None:
    """tenants.owner_id points at a user whose `role` was never set —
    they should still be returned as the canonical owner."""
    queries = [
        ("FROM tenants WHERE id", [{"owner_id": "u_legacy_owner"}]),
        # users query returns NO owner row (role wasn't set)
        ("FROM users WHERE tenant_id", [
            {"id": "u_admin_z", "email": "z@x.com", "name": "Z",
             "role": "super_admin", "phone": ""},
        ]),
        # canonical-owner backfill lookup
        ("FROM users WHERE id", [
            {"id": "u_legacy_owner", "email": "legacy@x.com", "name": "Legacy",
             "role": "", "phone": ""},
        ]),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        approvers = list_approvers("t_y")
    finally:
        del sys.modules["db"]
    # Legacy owner is prepended at position 0.
    assert approvers[0].user_id == "u_legacy_owner"
    assert approvers[0].role == "owner"  # default fallback when blank
    assert approvers[1].role == "super_admin"


def test_get_primary_approver_returns_first() -> None:
    queries = [
        ("FROM tenants WHERE id", [{"owner_id": "u_owner"}]),
        ("FROM users WHERE tenant_id", [
            {"id": "u_owner", "email": "o@x", "name": "O", "role": "owner", "phone": ""},
            {"id": "u_admin", "email": "a@x", "name": "A", "role": "super_admin", "phone": ""},
        ]),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        primary = get_primary_approver("t")
    finally:
        del sys.modules["db"]
    assert primary is not None
    assert primary.user_id == "u_owner"


def test_get_primary_approver_none_when_empty() -> None:
    queries = [
        ("FROM tenants WHERE id", []),
        ("FROM users WHERE tenant_id", []),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        assert get_primary_approver("t") is None
    finally:
        del sys.modules["db"]


def test_is_approver_security_check() -> None:
    """A non-approver replying `approve <ref>` must NOT be authorized."""
    queries = [
        ("FROM tenants WHERE id", [{"owner_id": "u_owner"}]),
        ("FROM users WHERE tenant_id", [
            {"id": "u_owner", "email": "o@x", "name": "O", "role": "owner", "phone": ""},
        ]),
    ]
    import sys
    sys.modules["db"] = _fake_db_with(queries)
    try:
        assert is_approver("u_owner", "t") is True
        assert is_approver("u_random_attacker", "t") is False
        assert is_approver("", "t") is False
        assert is_approver("u_owner", "") is False
    finally:
        del sys.modules["db"]


def test_pick_channel_email_when_no_linked_chat() -> None:
    # No linked chat identity → email (a phone alone is not a channel in core)
    import sys
    sys.modules["db"] = _fake_db_with([("FROM channel_identities", [])])
    try:
        assert pick_channel({"id": "u1", "phone": "905348707240", "email": "x@x.com"}) == "email"
    finally:
        del sys.modules["db"]


def test_pick_channel_email_when_no_phone() -> None:
    import sys
    sys.modules["db"] = _fake_db_with([("FROM channel_identities", [])])
    try:
        assert pick_channel({"id": "u1", "phone": "", "email": "owner@x.com"}) == "email"
    finally:
        del sys.modules["db"]


def test_pick_channel_linked_chat_takes_precedence() -> None:
    import sys
    # a linked identity on an installed chat add-on wins over email.
    sys.modules["db"] = _fake_db_with([
        ("FROM channel_identities", [{"channel": "slack"}]),
    ])
    try:
        assert pick_channel({"id": "u1", "phone": "905348707240", "email": "x@x.com"}) == "slack"
    finally:
        del sys.modules["db"]
