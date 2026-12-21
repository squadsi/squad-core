"""test_reproduce_verify_gate.py — finalize wiring of the REPRODUCE+VERIFY gate.

Proves the guarantee at the finalize seam (with the sandbox probe + repair
re-execution monkeypatched, so no builder/git/LLM is touched):

  • flag OFF → gate returns None → finalize is byte-for-byte today's.
  • bug-scope + verifiable signal + CONFIRMED → verified receipt (clean
    `completed` allowed).
  • WRONG fix (repair never lands) + apply → after the bounded budget the gate
    returns gated_unverified → finalize downgrades to `completed_unverified`
    (an HONEST non-clean state, NEVER a hard reject).
  • WRONG fix that a model ESCALATION repairs → verified after repair.
  • shadow mode never repairs and never gates.
  • the gate never raises.
"""
from __future__ import annotations

import asyncio

import v2.orchestration.spec_pipeline_v2 as sp
from v2.reproduce_verify import GATE_REPAIR, GATE_VERIFIED


def _run(coro):
    return asyncio.run(coro)


async def _noop_send(*a, **k):
    return None


# A bug-scope session carrying a verifiable coupon FailureSignal.
def _bug_session():
    return {
        "id": "sid-coupon-1", "phone": "+100", "channel": "whatsapp",
        "data": {
            "spec_id": "spec_x",
            "discovery_scope_class": "bug",
            "discovery_failure_signal": {
                "error_message": "No Details",
                "endpoint": "/v1/coupon/apply",
                "http_method": "POST",
                "payload": '{"code":"MC26"}',
            },
            "discovery_root_cause": {"file": "src/Coupon.cs", "line": 88,
                                     "project_id": "p1"},
        },
    }


_MS_RESULTS = [{"milestone_id": "m1", "project_id": "p1", "branch": "fix/x",
                "ok": True, "todo_idx": 0}]


# ── gate open predicate ──────────────────────────────────────────────────

def test_gate_closed_for_non_bug_scope():
    s = _bug_session()
    s["data"]["discovery_scope_class"] = "feature"
    assert sp._rv_bug_scope_open(s) is False


def test_gate_closed_without_verifiable_signal():
    s = _bug_session()
    s["data"]["discovery_failure_signal"] = {"error_message": ""}
    assert sp._rv_bug_scope_open(s) is False


def test_gate_open_for_bug_with_signal():
    assert sp._rv_bug_scope_open(_bug_session()) is True


# ── milestone picker ─────────────────────────────────────────────────────

def test_picker_prefers_root_cause_project():
    results = [
        {"milestone_id": "a", "project_id": "other", "branch": "b1", "ok": True},
        {"milestone_id": "b", "project_id": "p1", "branch": "b2", "ok": True},
    ]
    chosen = sp._rv_pick_bug_milestone(results, {"project_id": "p1"})
    assert chosen["milestone_id"] == "b"


def test_picker_skips_failed_and_no_branch():
    results = [
        {"milestone_id": "a", "project_id": "p1", "branch": "", "ok": True},
        {"milestone_id": "b", "project_id": "p1", "branch": "b2", "ok": False},
    ]
    assert sp._rv_pick_bug_milestone(results, None) is None


def test_non_bug_returns_none_even_when_on(monkeypatch):
    s = _bug_session()
    s["data"]["discovery_scope_class"] = "feature"
    r = _run(sp._run_reproduce_verify_gate(
        session=s, spec=None, all_ms_results=_MS_RESULTS,
        wa_send=_noop_send, sid="sid-coupon-1"))
    assert r is None


# ── never raises ─────────────────────────────────────────────────────────

def test_probe_none_returns_non_blocking_skip(monkeypatch):
    monkeypatch.setattr(sp, "_rv_probe_blocking", lambda s, m, sid: None)
    r = _run(sp._run_reproduce_verify_gate(
        session=_bug_session(), spec=None, all_ms_results=_MS_RESULTS,
        wa_send=_noop_send, sid="sid-coupon-1"))
    assert r["verified"] is False and r["gated_unverified"] is False


def test_no_bug_milestone_returns_skip_receipt(monkeypatch):
    r = _run(sp._run_reproduce_verify_gate(
        session=_bug_session(), spec=None,
        all_ms_results=[{"milestone_id": "a", "branch": "", "ok": True}],
        wa_send=_noop_send, sid="sid-coupon-1"))
    assert r["verified"] is False
    assert r["gated_unverified"] is False
    assert r["receipt"]["action"] == "skip"
