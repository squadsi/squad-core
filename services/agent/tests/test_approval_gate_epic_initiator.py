"""Projects (Phase 3 gap): the approval gate must see the RACI A behind an
epic-spec session (synthetic sink key `epic:<epic>:<spec>`), intersected with
the tenant's approver list — the A never exceeds their global role."""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from identity.approvers import Approver


class _Cur:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None


def _fake_db(rows):
    cur = _Cur(list(rows))

    @contextmanager
    def get_cursor(*a, **kw):
        yield cur
    return cur, get_cursor


def _inputs(phone: str):
    plan = {"files_to_modify": [{"path": "alembic/versions/001_x.py"}]}
    return {
        "session": {"id": "sid_e", "phone": phone, "tenant_id": "t_int"},
        "spec": {"id": "spec_e", "phone": phone, "ref_code": "S-E"},
        "todo": {"id": "todo_e", "order_idx": 0, "description": "add a migration"},
        "milestone": {"id": "ms_e", "project_id": "proj_e", "tenant_id": "t_int"},
        "project": {"id": "proj_e", "tenant_id": "t_int"},
        "machine_plan": plan,
    }


OWNER_A = Approver(user_id="user_A", role="owner", email="a@sq.ai", name="A",
                   phone="", primary_channel="slack", tenant_id="t_int")
OTHER = Approver(user_id="user_other", role="super_admin", email="o@sq.ai", name="O",
                 phone="", primary_channel="slack", tenant_id="t_int")


def test_resolve_epic_initiator_ignores_non_epic_phones_without_db():
    from identity import approvers
    with patch("db.get_cursor", side_effect=AssertionError("no DB for non-epic")):
        assert approvers.resolve_epic_initiator("905111", "t_int") == ""
        assert approvers.resolve_epic_initiator("user_A", "t_int") == ""
        assert approvers.resolve_epic_initiator("epic:12:3", "") == ""


def test_resolve_epic_initiator_is_tenant_and_initiative_scoped():
    from identity import approvers
    cur, gc = _fake_db([{"initiator_user_id": " user_A "}])
    with patch("db.get_cursor", gc):
        assert approvers.resolve_epic_initiator("epic:12:3", "t_int") == "user_A"
    sql, params = cur.calls[0]
    assert "tenant_id = %s" in sql and "source_kind = 'initiative'" in sql
    assert params == (12, "t_int")
    # plain epic / other tenant → no row → ''
    _, gc2 = _fake_db([])
    with patch("db.get_cursor", gc2):
        assert approvers.resolve_epic_initiator("epic:12:3", "t_other") == ""


def test_epic_session_auto_approves_when_the_A_is_an_approver():
    from v2 import approval_gate
    audit = []
    with patch("identity.approvers.resolve_epic_initiator", return_value="user_A"), \
         patch("identity.approvers.list_approvers", return_value=[OTHER, OWNER_A]), \
         patch("identity.approvers.resolve_user_id_by_phone", return_value=""), \
         patch("v2.approval_gate._record_auto_approval_audit",
               side_effect=lambda **kw: audit.append(kw)):
        req = approval_gate.build_request(**_inputs("epic:12:3"))
    assert req is None
    assert audit and audit[0]["requester"].user_id == "user_A"


def test_epic_session_gate_fires_when_the_A_is_not_an_approver():
    """Permission intersection: RACI A with a member role → no auto-approve."""
    from v2 import approval_gate
    with patch("identity.approvers.resolve_epic_initiator", return_value="user_member"), \
         patch("identity.approvers.list_approvers", return_value=[OWNER_A]), \
         patch("identity.approvers.resolve_user_id_by_phone", return_value=""), \
         patch("v2.approval_gate.list_approvers", return_value=[OWNER_A]), \
         patch("v2.approval_gate._requester_email", return_value="member@sq.ai"), \
         patch("v2.approval_gate._record_auto_approval_audit",
               side_effect=AssertionError("must not auto-approve")):
        req = approval_gate.build_request(**_inputs("epic:12:3"))
    assert req is not None and req.status == "pending"
    # the human shown on the approval card is the A, never the sink key
    assert req.requested_by_user_id == "user_member"
    assert req.requested_by_email == "member@sq.ai"


def test_epic_session_without_initiator_keeps_old_behaviour():
    from v2 import approval_gate
    with patch("identity.approvers.resolve_epic_initiator", return_value=""), \
         patch("identity.approvers.list_approvers", return_value=[OWNER_A]), \
         patch("identity.approvers.resolve_user_id_by_phone", return_value=""), \
         patch("v2.approval_gate.list_approvers", return_value=[OWNER_A]), \
         patch("v2.approval_gate._record_auto_approval_audit",
               side_effect=AssertionError("must not auto-approve")):
        req = approval_gate.build_request(**_inputs("epic:12:3"))
    assert req is not None and req.requested_by_user_id == "epic:12:3"


def test_requester_email_shows_the_A_for_epic_sessions():
    from v2 import approval_gate
    cur, gc = _fake_db([{"email": "a@sq.ai"}])
    with patch("identity.approvers.resolve_epic_initiator", return_value="user_A"), \
         patch("db.get_cursor", gc):
        got = approval_gate._requester_email({"phone": "epic:1:2", "tenant_id": "t_int"}, {})
    assert got == "a@sq.ai"
    assert cur.calls[0][1] == ("user_A", "t_int")
