"""Pre-PR 'build round' review gate — additive foundation.

Covers ONLY the pure, side-effect-free pieces added 2026-06-26:
  - ApprovalRequest.gate_kind / .verdict (new fields, back-compat)
  - build_finalize_review_request (always fires, no auto-skip, carries verdict)

The pipeline wiring (trigger at finalize + resumer branch) is tested
separately once it lands.
"""
from __future__ import annotations

from types import SimpleNamespace

import v2.approval_gate as G
from v2.approval_gate import ApprovalRequest, build_finalize_review_request


def _req(**kw) -> ApprovalRequest:
    base = dict(
        request_id="appr_x", spec_id="s", todo_id="t", milestone_id="m",
        project_id="p", ref_code="S-X/T1", tenant_id="ten",
        requested_by_user_id="u", requested_by_email="e@x.com",
        todo_description="d", requested_at="2026-01-01T00:00:00Z",
        scope_hits=[], approvers=[], status="pending",
    )
    base.update(kw)
    return ApprovalRequest(**base)


def test_gate_kind_defaults_to_sensitive_scope():
    r = _req()
    assert r.gate_kind == "sensitive_scope"
    assert r.verdict is None


def test_gate_kind_roundtrips_through_jsonb():
    r = _req(gate_kind="finalize_build", verdict={"summary": "ok"})
    raw = r.to_jsonb()
    assert raw["gate_kind"] == "finalize_build"
    assert raw["verdict"] == {"summary": "ok"}
    back = ApprovalRequest.from_jsonb(raw)
    assert back.gate_kind == "finalize_build"
    assert back.verdict == {"summary": "ok"}


def test_legacy_request_without_gate_kind_deserializes():
    # A row persisted before gate_kind/verdict existed.
    raw = _req().to_jsonb()
    raw.pop("gate_kind")
    raw.pop("verdict")
    back = ApprovalRequest.from_jsonb(raw)
    # missing → None; every caller MUST treat None as sensitive_scope.
    assert back.gate_kind is None
    assert back.verdict is None


def test_build_finalize_review_request(monkeypatch):
    fake = SimpleNamespace(
        user_id="u1", role="owner", email="a@x.com", name="Admin",
        primary_channel="whatsapp",
    )
    monkeypatch.setattr(G, "list_approvers", lambda tid: [fake])
    req = build_finalize_review_request(
        session={"tenant_id": "ten", "phone": "p1"},
        spec={"id": "spec_1", "user_message": "build me X"},
        todo={"id": "t9", "description": "todo nine"},
        milestone={"id": "m9", "project_id": "proj"},
        project={"id": "proj"},
        verdict={"contracts": {"ok": True}, "summary": "1 contract verified"},
    )
    assert req.gate_kind == "finalize_build"
    assert req.status == "pending"
    assert req.scope_hits == []
    assert req.verdict["summary"] == "1 contract verified"
    assert req.todo_id == "t9"
    assert req.milestone_id == "m9"
    assert req.tenant_id == "ten"
    assert len(req.approvers) == 1
    assert req.approvers[0]["channel"] == "whatsapp"


def test_finalize_request_always_fires_even_if_requester_is_approver(monkeypatch):
    # The sensitive-scope gate auto-skips when the requester is an
    # approver; the finalize gate must NOT — it always returns pending.
    fake = SimpleNamespace(
        user_id="p1", role="owner", email="a@x.com", name="Admin",
        primary_channel="whatsapp",
    )
    monkeypatch.setattr(G, "list_approvers", lambda tid: [fake])
    req = build_finalize_review_request(
        session={"tenant_id": "ten", "phone": "p1"},
        spec={"id": "spec_1", "phone": "p1", "user_message": "x"},
        todo={"id": "t1"}, milestone={"id": "m1"}, project={"id": "p"},
    )
    assert req is not None
    assert req.status == "pending"
    assert req.gate_kind == "finalize_build"


def test_approver_message_for_finalize_gate():
    from v2.approval_gate import _format_approver_message
    req = _req(
        gate_kind="finalize_build", todo_description="build me X",
        verdict={"summary": "2 contract(s) · 1 project(s) · 9 file(s)"},
    )
    msg = _format_approver_message(req)
    assert "Build review" in msg
    assert "2 contract(s)" in msg
    assert "approve S-X/T1" in msg
    assert "deny S-X/T1" in msg
    assert "build round" in msg.lower()


def test_customer_pause_message_for_finalize_gate():
    from v2.approval_gate import _format_customer_pause_message
    req = _req(
        gate_kind="finalize_build",
        approvers=[{"name": "Admin", "channel": "whatsapp"}],
    )
    msg = _format_customer_pause_message(req)
    assert "build review" in msg.lower()
    assert "Admin" in msg


def test_sensitive_scope_messages_unchanged():
    # The original deny-list gate (sensitive_scope) still renders hits.
    from v2.approval_gate import (
        _format_approver_message,
        _format_customer_pause_message,
    )
    req = _req(scope_hits=[
        {"category": "secrets", "category_label": "Secrets", "path": ".env"},
    ])
    msg = _format_approver_message(req)
    assert "sensitive scope" in msg.lower()
    assert ".env" in msg
    cust = _format_customer_pause_message(req)
    assert "awaiting admin approval" in cust.lower()


# ── no-op (NO_CHANGES_NEEDED) fake-success detection ─────────────────


def test_finalize_message_flags_no_ops():
    from v2.approval_gate import _format_approver_message
    req = _req(
        gate_kind="finalize_build", todo_description="fix broken category page",
        verdict={
            "summary": "1 contract(s) · 2 project(s) · 3 file(s) · ⚠️ 1 NO-CHANGE todo(s)",
            "no_ops": [
                {"project_id": "proj_frontend", "reason": "already wired correctly"},
            ],
            "no_op_count": 1,
        },
    )
    msg = _format_approver_message(req)
    assert "NO code changes" in msg
    assert "already wired correctly" in msg
    assert "proj_frontend" in msg


def test_finalize_message_no_noop_block_when_clean():
    from v2.approval_gate import _format_approver_message
    req = _req(gate_kind="finalize_build",
               verdict={"summary": "1 contract · clean", "no_ops": []})
    msg = _format_approver_message(req)
    assert "NO code changes" not in msg


def test_build_round_verdict_includes_no_ops():
    from v2.orchestration.spec_pipeline_v2 import _build_round_verdict
    v = _build_round_verdict(
        {"id": "s", "contracts": []},
        [{"project_id": "p1", "files_changed": ["a.ts"]}],
        no_ops=[{"project_id": "p2", "reason": "already correct"}],
    )
    assert v["no_op_count"] == 1
    assert "NO-CHANGE" in v["summary"]
    assert v["no_ops"][0]["project_id"] == "p2"


def test_build_round_verdict_clean_when_no_no_ops():
    from v2.orchestration.spec_pipeline_v2 import _build_round_verdict
    v = _build_round_verdict({"id": "s", "contracts": []}, [], no_ops=[])
    assert v["no_op_count"] == 0
    assert "NO-CHANGE" not in v["summary"]
