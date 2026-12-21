"""Unit tests for v2.approval_gate.

Covers the pure pieces — reply parsing, request building, message
formatting, ref-code generation. The DB-touching paths
(open_gate, handle_approval_decision, find_pending_by_ref_code) live
in the integration-test layer because they need a real Postgres.
"""
from __future__ import annotations

from v2.approval_gate import (
    ApprovalRequest,
    _format_approver_message,
    _format_customer_pause_message,
    _group_hits_by_category,
    _make_ref_code,
    parse_approval_reply,
)

# ─── reply parser ────────────────────────────────────────────────────


def test_parse_approve_simple() -> None:
    r = parse_approval_reply("approve S-B421")
    assert r == ("approved", "S-B421", "")


def test_parse_approve_with_todo_suffix() -> None:
    r = parse_approval_reply("approve S-B421/T5")
    assert r == ("approved", "S-B421/T5", "")


def test_parse_deny_with_reason() -> None:
    r = parse_approval_reply("deny S-B421/T5 the migration is wrong, fix the type cast")
    assert r is not None
    decision, ref, reason = r
    assert decision == "denied"
    assert ref == "S-B421/T5"
    assert "migration is wrong" in reason


def test_parse_case_insensitive() -> None:
    """Owners typing on mobile aren't going to capitalize cleanly."""
    assert parse_approval_reply("APPROVE S-B421") is not None
    assert parse_approval_reply("Approve s-b421") is not None
    assert parse_approval_reply("deny S-B421 ...") is not None


def test_parse_embedded_in_reply() -> None:
    """`approve S-B421` inside a longer message still parses."""
    r = parse_approval_reply("ok looks fine, approve S-B421 please")
    assert r and r[0] == "approved"
    assert r[1] == "S-B421"


def test_parse_rejects_random_text() -> None:
    assert parse_approval_reply("yeah looks good") is None
    assert parse_approval_reply("") is None
    assert parse_approval_reply("approve") is None  # no ref code
    assert parse_approval_reply("deny") is None
    assert parse_approval_reply(None) is None  # type: ignore[arg-type]


# ─── ref-code generation ─────────────────────────────────────────────


def test_make_ref_code_with_spec_ref_code() -> None:
    spec = {"ref_code": "S-B421"}
    todo = {"order_idx": 4}  # 5th todo (0-indexed)
    assert _make_ref_code(spec, todo) == "S-B421/T5"


def test_make_ref_code_falls_back_to_spec_id_slug() -> None:
    spec = {"id": "spec_b421126b5fd44584"}  # no ref_code
    todo = {"order_idx": 0}
    assert _make_ref_code(spec, todo) == "S-B421/T1"


def test_make_ref_code_safe_when_idx_missing() -> None:
    spec = {"ref_code": "S-X"}
    todo = {}  # no order_idx
    # Falls through to idx=0 → T1
    assert _make_ref_code(spec, todo) == "S-X/T1"


# ─── hit grouping + formatting ───────────────────────────────────────


def test_group_hits_by_category() -> None:
    hits = [
        {"category": "db_schema", "category_label": "DB schema migration", "path": "a.cs"},
        {"category": "db_schema", "category_label": "DB schema migration", "path": "b.cs"},
        {"category": "deployment", "category_label": "deployment / IaC", "path": "Dockerfile"},
    ]
    grouped = _group_hits_by_category(hits)
    assert set(grouped.keys()) == {"DB schema migration", "deployment / IaC"}
    assert grouped["DB schema migration"] == ["a.cs", "b.cs"]
    assert grouped["deployment / IaC"] == ["Dockerfile"]


def _sample_request(scope_hits=None, approvers=None) -> ApprovalRequest:
    return ApprovalRequest(
        request_id="appr_test",
        spec_id="spec_test",
        todo_id="todo_test",
        milestone_id="ms_test",
        project_id="proj_test",
        ref_code="S-X/T1",
        tenant_id="t_test",
        requested_by_user_id="phone_or_uid",
        requested_by_email="owner@example.com",
        todo_description="Update SCORM progress aggregation",
        requested_at="2026-05-15T08:00:00Z",
        scope_hits=scope_hits or [{
            "category": "db_schema",
            "category_label": "DB schema migration",
            "path": "MAS.Data/Migrations/20260515_change_progress.cs",
        }],
        approvers=approvers or [{
            "user_id": "u_owner",
            "email": "owner@example.com",
            "name": "Alex",
            "role": "owner",
            "channel": "slack",
        }],
        status="pending",
    )


def test_format_approver_message_contains_essentials() -> None:
    req = _sample_request()
    msg = _format_approver_message(req)
    assert "Approval needed" in msg
    assert "owner@example.com" in msg
    assert "Update SCORM progress aggregation" in msg
    assert "DB schema migration" in msg
    assert "Migrations/20260515_change_progress.cs" in msg
    assert "approve S-X/T1" in msg
    assert "deny S-X/T1" in msg
    # Must communicate no-timeout policy.
    assert "no timeout" in msg.lower() or "take your time" in msg.lower()


def test_format_customer_pause_no_file_paths() -> None:
    """Customer-facing pause message must NOT leak file paths or
    technical jargon — feedback_acceptance_check_customer_facing.md."""
    req = _sample_request()
    msg = _format_customer_pause_message(req)
    assert "paused" in msg.lower()
    assert "Alex" in msg  # approver name surfaced for transparency
    # No file paths
    assert "/" not in msg or "MAS.Data" not in msg
    assert "approve S-X" not in msg  # customer doesn't need the keyword
    # Must reassure no action needed
    assert "no action" in msg.lower()


def test_format_approver_message_truncates_long_path_list() -> None:
    """A plan with 20 sensitive files shouldn't blast all 20 paths
    into the approver's chat — show the first 5 + a count."""
    many_paths = [
        {"category": "db_schema", "category_label": "DB schema migration",
         "path": f"Migrations/{i:04d}.cs"}
        for i in range(20)
    ]
    req = _sample_request(scope_hits=many_paths)
    msg = _format_approver_message(req)
    assert "0000.cs" in msg
    assert "0004.cs" in msg
    # 0005.cs is the 6th item — should be truncated.
    assert "0005.cs" not in msg
    assert "and 15 more" in msg


# ─── ApprovalRequest serialization round-trip ────────────────────────


def test_approval_request_jsonb_roundtrip() -> None:
    req = _sample_request()
    raw = req.to_jsonb()
    assert isinstance(raw, dict)
    assert raw["request_id"] == "appr_test"
    assert raw["scope_hits"][0]["category"] == "db_schema"
    # And back
    req2 = ApprovalRequest.from_jsonb(raw)
    assert req2.request_id == req.request_id
    assert req2.ref_code == req.ref_code
    assert req2.scope_hits == req.scope_hits


# ─── Auto-approve when requester is themselves an approver ──────────


def _sample_inputs(machine_plan: dict, requester_phone: str = "9999"):
    """Build the kwargs for build_request — the path that should
    short-circuit when requester IS an approver."""
    return {
        "session": {"id": "sid_x", "phone": requester_phone, "tenant_id": "t_emast"},
        "spec":    {"id": "spec_x", "phone": requester_phone, "ref_code": "S-X"},
        "todo":    {"id": "todo_x", "order_idx": 0, "description": "delete migration"},
        "milestone": {"id": "ms_x", "project_id": "proj_x", "tenant_id": "t_emast"},
        "project": {"id": "proj_x", "tenant_id": "t_emast"},
        "machine_plan": machine_plan,
    }


def test_build_request_skips_gate_when_requester_is_owner() -> None:
    """If the spec requester's phone resolves to a tenant owner, the
    gate must return None (no pause) and log an audit row instead."""
    from unittest.mock import patch

    from identity.approvers import Approver
    from v2 import approval_gate

    fake_approver = Approver(
        user_id="u_owner_42", role="owner", email="owner@example.com",
        name="Nur", phone="905348707240", primary_channel="email",
        tenant_id="t_emast",
    )
    plan = {"files_to_modify": [{"path": "MAS.Data/Migrations/X.cs"}]}
    inputs = _sample_inputs(plan, requester_phone="905348707240")

    audit_calls = []
    with patch("identity.approvers.resolve_requester_as_approver", return_value=fake_approver), \
         patch("v2.approval_gate._record_auto_approval_audit",
               side_effect=lambda **kw: audit_calls.append(kw)):
        req = approval_gate.build_request(**inputs)

    assert req is None, "should auto-approve, not return a pending request"
    assert len(audit_calls) == 1
    assert audit_calls[0]["requester"] == fake_approver
    assert audit_calls[0]["tenant_id"] == "t_emast"


def test_build_request_skips_gate_when_requester_is_super_admin() -> None:
    """super_admin gets the same treatment as owner — they're on the
    approver list, no peer-notification needed."""
    from unittest.mock import patch

    from identity.approvers import Approver
    from v2 import approval_gate

    fake_approver = Approver(
        user_id="u_sa_99", role="super_admin", email="owner@example.com",
        name="Alex", phone="905111", primary_channel="whatsapp",
        tenant_id="t_emast",
    )
    plan = {"files_to_modify": [{"path": "Dockerfile"}]}
    inputs = _sample_inputs(plan, requester_phone="905111")

    with patch("identity.approvers.resolve_requester_as_approver", return_value=fake_approver), \
         patch("v2.approval_gate._record_auto_approval_audit"):
        req = approval_gate.build_request(**inputs)
    assert req is None


def test_build_request_creates_pending_request_when_requester_is_not_approver() -> None:
    """Regular user (not on approver list) → normal pending gate fires."""
    from unittest.mock import patch

    from identity.approvers import Approver
    from v2 import approval_gate

    # No requester-is-approver match; one real approver exists.
    plan = {"files_to_modify": [{"path": "Dockerfile"}]}
    inputs = _sample_inputs(plan, requester_phone="905-regular-user")

    # `identity.approvers.resolve_requester_as_approver` is imported
    # lazily inside build_request, so the module-level patch works.
    # But `list_approvers` is imported at module-load time into
    # v2.approval_gate's namespace, so we must patch THERE.
    with patch("identity.approvers.resolve_requester_as_approver", return_value=None), \
         patch("v2.approval_gate.list_approvers", return_value=[
             Approver(user_id="u_owner", role="owner", email="o@x", name="O",
                      phone="", primary_channel="email", tenant_id="t_emast"),
         ]):
        req = approval_gate.build_request(**inputs)
    assert req is not None, "must build a pending request for non-approver requester"
    assert req.status == "pending"
    assert len(req.approvers) == 1


def test_build_request_auto_approves_slack_session_carrying_user_id() -> None:
    """Regression: prod 2026-05-22 S-XJXEPD/T2 — Slack channel handler
    stamps `users.id` into `session.phone`, owner row has phone=NULL,
    so the legacy phone-only lookup returned nothing and the gate
    fell through to peer notification (which then died because no
    email channel was configured). The new identity-first resolver
    must catch the user_id directly off `session.phone` and auto-
    approve when that user is on the approver list.
    """
    from unittest.mock import patch

    from identity.approvers import Approver
    from v2 import approval_gate

    owner = Approver(
        user_id="user_5a446d973911b80c", role="owner",
        email="admin@example.com", name="Alex Example",
        phone="", primary_channel="email", tenant_id="t_emast",
    )
    plan = {"files_to_modify": [{"path": "ACA.Data/Migrations/Add.cs"}]}
    inputs = _sample_inputs(plan, requester_phone="user_5a446d973911b80c")

    # No mock on the resolver — exercise the real identity-first
    # lookup. Only `list_approvers` is patched (DB-less test).
    audit_calls: list = []
    with patch("identity.approvers.list_approvers", return_value=[owner]), \
         patch("v2.approval_gate._record_auto_approval_audit",
               side_effect=lambda **kw: audit_calls.append(kw)):
        req = approval_gate.build_request(**inputs)

    assert req is None, (
        "auto-approve must fire when session carries the approver's "
        "user_id in the phone column (Slack-channel data shape)"
    )
    assert len(audit_calls) == 1
    assert audit_calls[0]["requester"].user_id == "user_5a446d973911b80c"


def test_build_request_returns_none_when_no_sensitive_files() -> None:
    """Sanity: the new auto-approve check fires only AFTER the scope
    scan finds hits. A clean plan still bypasses the gate entirely
    without checking requester role."""
    from v2 import approval_gate

    plan = {"files_to_modify": [{"path": "src/normal.py"}]}
    inputs = _sample_inputs(plan, requester_phone="905-anyone")
    req = approval_gate.build_request(**inputs)
    assert req is None
