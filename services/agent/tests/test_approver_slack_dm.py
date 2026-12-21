"""Approver reach — Slack DM with buttons, channel fallback, reminders
(approver-slack-dm, 2026-10-21 owner complaint: super-admins got no
Slack DM for approval requests)."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from addons.slack import approver as slack_api
from addons.slack import approver_dm as slack_dm
from identity.approvers import Approver
from v2 import approver_delivery as ad
from v2.approval_gate import ApprovalRequest


class _Cur:
    def __init__(self, routes, log):
        self.routes, self.log, self.rows = routes, log, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self.log.append((q, params))
        for needle, rows in self.routes:
            if needle in q:
                self.rows = list(rows(params) if callable(rows) else rows)
                return
        self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


def _db(monkeypatch, routes, tenant=None):
    log: list = []
    fake = MagicMock()
    fake.get_cursor = lambda: _Cur(routes, log)
    fake.get_tenant = lambda tid: tenant if tenant is not None else {"id": tid, "slack_bot_token": "xoxb-t"}
    monkeypatch.setitem(sys.modules, "db", fake)
    return log


def _req(desc="Add a migration for the payments table", **kw):
    base = dict(
        request_id="appr_abc", spec_id="spec_1", todo_id="t1", milestone_id="m1",
        project_id="p1", ref_code="S-AB12/T1", tenant_id="tenant_x",
        requested_by_user_id="u_req", requested_by_email="req@x.com",
        todo_description=desc, requested_at="2026-10-21T00:00:00+00:00",
        scope_hits=[{"category": "db", "category_label": "DB migrations", "path": "migrations/1.sql"}],
        approvers=[{"user_id": "u_alex", "email": "owner@example.com", "name": "Alex", "role": "super_admin", "channel": "whatsapp"}],
        status="pending",
    )
    base.update(kw)
    return ApprovalRequest(**base)


def _appr(**kw):
    base = dict(user_id="u_alex", role="super_admin", email="owner@example.com", name="Alex",
                phone="", primary_channel="", tenant_id="tenant_x")
    base.update(kw)
    return Approver(**base)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    slack_api._resolve_cache.clear()
    monkeypatch.delenv("SQ_APPROVER_REMINDER_MINUTES", raising=False)

    async def _tok(tid):
        return "xoxb-t"
    monkeypatch.setattr(slack_api, "tenant_slack_token", _tok)
    yield
    slack_api._resolve_cache.clear()


def _fake_slack(monkeypatch, users, *, post_error=None, lookup=None):
    calls = []

    async def fake(token, method, *, params=None, body=None):
        calls.append((method, params, body))
        if method == "users.info":
            u = users.get(params["user"])
            return {"ok": True, "user": u} if u else {"ok": False, "error": "user_not_found"}
        if method == "users.lookupByEmail":
            return {"ok": True, "user": lookup} if lookup else {"ok": False, "error": "users_not_found"}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D123"}}
        if method == "chat.postMessage":
            return {"ok": False, "error": post_error} if post_error else {"ok": True, "ts": "111.222"}
        return {"ok": True}
    monkeypatch.setattr(slack_api, "_slack", fake)
    return calls


# ── root cause: pick_channel column ───────────────────────────────────

def test_pick_channel_queries_real_column(monkeypatch):
    from identity.approvers import pick_channel
    log = _db(monkeypatch, [("FROM channel_identities", [{"channel": "slack"}])])
    assert pick_channel({"id": "u1", "phone": "", "email": "a@b.c"}) == "slack"   # the slack add-on is installed
    assert "FROM channel_identities WHERE user_id" in log[0][0]


# ── Slack DM ───────────────────────────────────────────────────────────













def test_hydrate_restores_phone_dropped_by_gate(monkeypatch):
    _db(monkeypatch, [("SELECT email, name, phone FROM users", [{"email": "n@x.com", "name": "N", "phone": "905000000000"}])])
    a = ad.hydrate(_appr(phone="", email="", name=""))
    assert a.phone == "905000000000" and a.email == "n@x.com"


# ── open_gate: requester sees who/where; unreachable is never silent ──

def test_open_gate_tells_requester_who_and_where(monkeypatch):
    from v2 import approval_gate as g
    monkeypatch.setattr(g, "_persist_request_and_state", lambda *a, **k: None)
    persisted = []
    monkeypatch.setattr(g, "_persist_request_only", lambda sid, r: persisted.append(r.deliveries))

    async def adapter(a, msg, *, request=None):
        return ad.Delivery(user_id=a.user_id, name="Alex", channel="slack", target="U1", dm_channel="D1", ts="1.2")
    adapter.returns_delivery = True
    told = []

    async def cust(m):
        told.append(m)
    req = _req(desc="بدي اضيف ملف هجرة لجدول الدفعات في قاعدة البيانات")
    ok = asyncio.run(g.open_gate(request=req, session={"id": "s1"}, send_to_approver=adapter, send_to_customer=cust))
    assert ok is True
    assert "بعتت طلب الموافقة لـ @Alex على Slack" in told[0]
    assert persisted and persisted[0][0]["ts"] == "1.2"


def test_open_gate_unreachable_tells_requester(monkeypatch):
    from v2 import approval_gate as g
    monkeypatch.setattr(g, "_persist_request_and_state", lambda *a, **k: None)
    monkeypatch.setattr(g, "_persist_request_only", lambda *a, **k: None)

    async def adapter(a, msg, *, request=None):
        raise ad.ApproverUnreachable(a, ["slack: no Slack account", "email: rejected"])
    adapter.returns_delivery = True
    told = []

    async def cust(m):
        told.append(m)
    ok = asyncio.run(g.open_gate(request=_req(), session={"id": "s1"}, send_to_approver=adapter, send_to_customer=cust))
    assert ok is False and "couldn't reach any approver" in told[0] and "Alex" in told[0]


def test_plain_adapter_contract_unchanged(monkeypatch):
    from v2 import approval_gate as g
    monkeypatch.setattr(g, "_persist_request_and_state", lambda *a, **k: None)
    got = []

    async def adapter(a, msg):
        got.append(msg)

    async def cust(m):
        got.append(m)
    assert asyncio.run(g.open_gate(request=_req(), session={"id": "s1"}, send_to_approver=adapter, send_to_customer=cust))
    assert "Approval needed" in got[0] and "Alex" in got[1]




# ── DM buttons: authorization + routing ───────────────────────────────

def _payload(action_id=ad.ACTION_APPROVE, value="appr_abc", user="U07GOOD"):
    return {"type": "block_actions", "user": {"id": user}, "response_url": "https://hooks/x",
            "actions": [{"action_id": action_id, "value": value}],
            "message": {"ts": "111.222", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]}}


def _patch_actions(monkeypatch, clicker_uid, pending):
    from v2 import approver_dm_actions as acts
    responses, decisions = [], []

    async def respond(url, text, *, replace, blocks=None):
        responses.append((text, replace))

    async def clicker(tid, sid, tok):
        return clicker_uid
    monkeypatch.setattr(slack_dm, "_respond", respond)
    monkeypatch.setattr(slack_dm, "clicker_approver_user_id", clicker)
    monkeypatch.setattr(acts, "_load_pending", lambda tid, rid: pending)
    import v2.approval_reply_handler as rh

    async def apply(**kw):
        decisions.append(kw)
        if kw.get("on_recorded"):
            import dataclasses
            await kw["on_recorded"](dataclasses.replace(
                kw["pending"]["request"], status=kw["decision"], decided_by_user_id=kw["user_id"],
                decided_at="2026-10-21T18:40:00+00:00"))
        return "ok"
    monkeypatch.setattr(rh, "apply_decision", apply)
    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(wa_send=lambda *a, **k: None))
    return acts, responses, decisions


def test_button_click_by_non_approver_is_rejected(monkeypatch):
    acts, responses, decisions = _patch_actions(monkeypatch, "", {"session_id": "s1", "request": _req()})
    assert asyncio.run(slack_dm.handle_slack_dm_action("tenant_x", "xoxb", _payload())) is True
    assert decisions == [] and "not authorized" in responses[0][0]




def test_test_button_does_nothing(monkeypatch):
    acts, responses, decisions = _patch_actions(monkeypatch, "u_alex", None)
    assert asyncio.run(slack_dm.handle_slack_dm_action("tenant_x", "xoxb", _payload(value="test:selfcheck"))) is True
    assert decisions == [] and "nothing was approved" in responses[0][0]
    assert responses[0][1] is True  # replaced in place, not an ephemeral






# ── reminder: exactly once ────────────────────────────────────────────

def test_reminder_sent_once(monkeypatch):
    import v2.approval_channels as ch
    from v2 import approver_dm_actions as acts
    claimed = {"done": False}

    def claim(params):
        if claimed["done"]:
            return []
        claimed["done"] = True
        return [{"approval_request": _req().to_jsonb()}]
    _db(monkeypatch, [("SELECT id FROM v2_sessions", [{"id": "s1"}]), ("UPDATE v2_sessions", claim)])
    sent = []

    async def send(a, m, *, request=None, reminder=False):
        sent.append((a.user_id, reminder))
    monkeypatch.setattr(ch, "send_to_approver", send)
    assert asyncio.run(acts.sweep_approval_reminders()) == 1
    assert asyncio.run(acts.sweep_approval_reminders()) == 0
    assert sent == [("u_alex", True)]


def test_reminder_disabled_by_zero(monkeypatch):
    from v2 import approver_dm_actions as acts
    monkeypatch.setenv("SQ_APPROVER_REMINDER_MINUTES", "0")
    assert asyncio.run(acts.sweep_approval_reminders()) == 0


# ── text command keeps working, incl. approvers without a phone ───────

def test_text_approve_from_slack_user_id_without_phone(monkeypatch):
    import v2.approval_reply_handler as rh
    monkeypatch.setattr(rh, "_resolve_user_id_by_phone", lambda p, t="": "")
    monkeypatch.setattr(rh, "_resolve_user_id_any", lambda p, t: "u_alex" if p == "u_alex" else "")
    monkeypatch.setattr(rh, "is_approver", lambda uid, tid: uid == "u_alex")
    monkeypatch.setattr(rh, "find_pending_by_ref_code", lambda tid, ref: {"session_id": "s1", "request": _req()})
    got = []

    async def apply(**kw):
        got.append(kw)
        return "done"
    monkeypatch.setattr(rh, "apply_decision", apply)
    out = asyncio.run(rh.try_handle_approval_reply(phone="u_alex", text="approve S-AB12/T1", channel="slack",
                                                   chat_id="D1", tenant_id="tenant_x", wa_send_func=None))
    assert out == "done" and got[0]["decision"] == "approved"


# ── legacy notifier: no longer WhatsApp-only ──────────────────────────

def test_legacy_notifier_routes_multichannel(monkeypatch):
    import approval.notifier as n
    monkeypatch.setattr(n, "format_approval_message", lambda r: "msg")
    monkeypatch.setattr(n, "_resolve_approver", lambda ident, tid="": _appr(phone=""))
    posted = []

    async def wa(phone, msg):
        posted.append(phone)
    monkeypatch.setattr(n, "_wa_post", wa)

    async def deliver(a, *, text="", request=None, reminder=False):
        return ad.Delivery(user_id=a.user_id, name=a.name, channel="slack")
    monkeypatch.setattr(ad, "deliver", deliver)
    out = asyncio.run(n.notify_approvers(["owner@example.com"], {"id": "r1"}))
    assert out == [("owner@example.com", "slack")] and posted == []




def test_notified_summary_en():
    s = ad.notified_summary([{"name": "Alex", "channel": "slack"}, {"name": "Ali", "channel": "whatsapp"}], "en")
    assert s == "📨 Sent the approval request to @Alex on Slack, @Ali on WhatsApp"
