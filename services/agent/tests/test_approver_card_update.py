"""Approver DM card: click -> card updated IN PLACE (buttons gone, outcome +
time + who decided), idempotent, other approvers' cards closed, requester told
once, self-test (sq_selftest) is a no-op; HTTP + Socket Mode routing.
(Owner feedback 2026-10-21 18:35: clicks posted an ephemeral 3x instead of
updating the card.)"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest

from addons.slack import approver as slack_api
from addons.slack import approver_dm as slack_dm
from v2 import approver_delivery as ad
from v2 import approver_dm_actions as acts
from v2.approval_gate import ApprovalRequest

AR_DESC = "ضيف عمود جديد لجدول المدفوعات مع migration"


def _req(**kw):
    base = dict(
        request_id="appr_abc", spec_id="spec_1", todo_id="t1", milestone_id="m1",
        project_id="p1", ref_code="S-AB12/T1", tenant_id="tenant_x",
        requested_by_user_id="u_req", requested_by_email="req@x.com",
        todo_description=AR_DESC, requested_at="2026-10-21T00:00:00+00:00",
        scope_hits=[{"category": "db", "category_label": "DB migrations", "path": "migrations/1.sql"}],
        approvers=[{"user_id": "u_alex", "email": "owner@example.com", "name": "Alex", "role": "super_admin"},
                   {"user_id": "u_owner", "email": "owner@x.com", "name": "Owner", "role": "owner"}],
        status="pending",
        deliveries=[{"user_id": "u_alex", "name": "Alex", "channel": "slack", "dm_channel": "D_N", "ts": "111.222"},
                    {"user_id": "u_owner", "name": "Owner", "channel": "slack", "dm_channel": "D_O", "ts": "333.444"}],
    )
    base.update(kw)
    return ApprovalRequest(**base)


def _decided(req, decision="approved", by="u_alex"):
    return dataclasses.replace(req, status=decision, decided_by_user_id=by,
                               decided_at="2026-10-21T18:40:00+00:00")


def _payload(action_id=ad.ACTION_APPROVE, value="appr_abc", user="U_ALEX", lang="ar", ch="D_N", ts="111.222"):
    text = ("*طلب موافقة — SquadCode*\nخطة الوكيل بتلمس أجزاء حساسة" if lang == "ar"
            else "*Approval needed — SquadCode*\nThe plan touches sensitive paths")
    return {"type": "block_actions", "user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x",
            "container": {"type": "message", "channel_id": ch, "message_ts": ts},
            "channel": {"id": ch},
            "message": {"ts": ts, "blocks": slack_api.approval_blocks(text, value, lang, ref_code="S-AB12/T1")},
            "actions": [{"action_id": action_id, "value": value}]}


class _Env:
    def __init__(self):
        self.slack: list = []
        self.responds: list = []
        self.wa: list = []
        self.events: list = []
        self.update_ok = True

    def updates(self, ch=None):
        return [b for m, b in self.slack if m == "chat.update" and (ch is None or b["channel"] == ch)]

    def posts(self):
        return [b for m, b in self.slack if m == "chat.postMessage"]


@pytest.fixture
def env(monkeypatch):
    e = _Env()

    async def fake_slack(token, method, *, params=None, body=None):
        e.slack.append((method, body if body is not None else params))
        if method == "chat.update":
            e.events.append(("card", body["channel"]))
            return {"ok": True} if e.update_ok else {"ok": False, "error": "cant_update_message"}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D_N"}}
        if method == "chat.postMessage":
            return {"ok": True, "ts": "999.000"}
        return {"ok": True}
    monkeypatch.setattr(slack_api, "_slack", fake_slack)

    async def tok(tid):
        return "xoxb-t"
    monkeypatch.setattr(slack_api, "tenant_slack_token", tok)

    async def respond(url, text, *, replace, blocks=None):
        e.responds.append({"url": url, "text": text, "replace": replace, "blocks": blocks})
    monkeypatch.setattr(slack_dm, "_respond", respond)

    async def clicker(tid, sid, tok):
        return {"U_ALEX": "u_alex", "U_OWNER": "u_owner"}.get(sid, "")
    monkeypatch.setattr(slack_dm, "clicker_approver_user_id", clicker)
    import identity.approvers as ia
    monkeypatch.setattr(ia, "list_approvers", lambda tid: [])

    async def wa_send(phone, text, channel="", chat_id=""):
        e.wa.append(text)
        e.events.append(("requester", text))
    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(wa_send=wa_send))
    return e


def _store(monkeypatch, env, req, *, winner_by="u_alex", resume="mock"):
    """A one-row approval store: first handle_approval_decision wins (CAS),
    later ones return None; _load_pending returns the current row."""
    import v2.approval_reply_handler as rh
    state = {"req": req}

    def hand(*, decision, request_id, decided_by_user_id, tenant_id, reason="", channel=""):
        if state["req"].status != "pending":
            return None
        state["req"] = _decided(state["req"], decision, decided_by_user_id)
        return state["req"]
    monkeypatch.setattr(rh, "handle_approval_decision", hand)
    monkeypatch.setattr(acts, "_load_pending", lambda tid, rid: {"session_id": "s1", "request": state["req"]})
    calls = {"resume": 0, "fail": 0}
    if resume == "mock":
        async def res(**kw):
            calls["resume"] += 1
            env.events.append(("resume", kw["decider"]))
        async def fail(**kw):
            calls["fail"] += 1
        monkeypatch.setattr(rh, "_resume_parked_milestone", res)
        monkeypatch.setattr(rh, "_fail_todo_after_denial", fail)
    return state, calls


def _no_actions(blocks):
    return all(b.get("type") != "actions" for b in blocks)


# ── 1. click -> card updated in place, buttons gone ───────────────────









def test_real_respond_replace_original_body(monkeypatch):
    """_respond(replace=True) sends replace_original=true + blocks, never ephemeral."""
    import httpx
    sent = []

    class C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            sent.append((url, json))
    monkeypatch.setattr(httpx, "AsyncClient", C)
    asyncio.run(slack_dm._respond("https://hooks/x", "t", replace=True, blocks=[{"type": "section"}]))
    assert sent[0][1]["replace_original"] is True and "response_type" not in sent[0][1]
    assert sent[0][1]["blocks"] == [{"type": "section"}]


# ── 2. idempotent ─────────────────────────────────────────────────────









# ── 4. requester thread told exactly once ─────────────────────────────



# ── gate: compare-and-set decision ────────────────────────────────────

class _GateCur:
    def __init__(self, returning):
        self.sql, self.returning, self.last = [], returning, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self.sql.append(q)
        self.last = q

    def fetchone(self):
        if self.last.startswith("SELECT id, state, approval_request"):
            return {"id": "s1", "state": "awaiting_approval", "approval_request": _req().to_jsonb()}
        if self.last.startswith("UPDATE v2_sessions"):
            return {"id": "s1"} if self.returning else None
        return None


@pytest.mark.parametrize("won", [True, False])
def test_handle_approval_decision_is_compare_and_set(monkeypatch, won):
    from v2.approval_gate import handle_approval_decision
    cur = _GateCur(won)
    fake_db = MagicMock()
    fake_db.get_cursor = lambda: cur
    monkeypatch.setitem(sys.modules, "db", fake_db)
    out = handle_approval_decision(decision="approved", request_id="appr_abc", decided_by_user_id="u_alex",
                                   tenant_id="tenant_x", channel="slack_dm")
    upd = next(q for q in cur.sql if q.startswith("UPDATE v2_sessions"))
    assert "approval_request->>'status' = 'pending'" in upd and "RETURNING id" in upd
    inserts = [q for q in cur.sql if q.startswith("INSERT INTO approval_decisions")]
    if won:
        assert out is not None and out.status == "approved" and len(inserts) == 1
    else:
        assert out is None and inserts == []


# ── self-test request kind: real card format, no side effect ──────────

def test_selftest_card_format():
    text, blocks = slack_dm.selftest_card("S-TESTAB12/T1", "ab12cd")
    assert text.startswith("🧪 *اختبار — ما في طلب حقيقي*")
    btns = [b for b in blocks if b["type"] == "actions"][0]["elements"]
    assert [b["action_id"] for b in btns] == [ad.ACTION_APPROVE, ad.ACTION_REJECT]
    assert all(b["value"] == "selftest:ab12cd:S-TESTAB12/T1" for b in btns)
    assert ad.text_lang(json.dumps(blocks, ensure_ascii=False)) == "ar"




def test_selftest_click_by_non_approver_rejected(monkeypatch, env):
    from utils import once
    once._reset_for_tests()
    asyncio.run(slack_dm.handle_slack_dm_action("tenant_x", "xoxb-t",
                                            _payload(value="selftest:zz:S-TESTZZ/T1", user="U_STRANGER")))
    assert env.updates() == [] and "صلاحية" in env.responds[0]["text"]




def test_apply_decision_selftest_gate_kind_has_no_side_effect(monkeypatch, env):
    import v2.approval_reply_handler as rh
    req = _req(gate_kind=ad.GATE_KIND_SELFTEST, deliveries=None)
    _, calls = _store(monkeypatch, env, req)
    out = asyncio.run(rh.apply_decision(pending={"session_id": "s1", "request": req}, ref_code=req.ref_code,
                                        decision="approved", user_id="u_alex", tenant_id="tenant_x", reason="",
                                        channel="slack_dm", wa_send_func=None))
    assert "no side effect" in out and calls == {"resume": 0, "fail": 0}


def test_legacy_test_button_replaced_in_place(monkeypatch, env):
    asyncio.run(slack_dm.handle_slack_dm_action("tenant_x", "xoxb-t", _payload(value="test:selfcheck", lang="en")))
    u = env.updates()
    assert len(u) == 1 and "nothing was approved" in u[0]["text"] and _no_actions(u[0]["blocks"])
    assert env.responds == [] and env.posts() == []


def test_once_claim_value_first_writer_wins():
    from utils import once
    once._reset_for_tests()
    assert once.claim_value("k1", "a", 60) == (True, "a")
    assert once.claim_value("k1", "b", 60) == (False, "a")
    once._reset_for_tests()


# ── transports: HTTP webhook + Socket Mode ────────────────────────────

def _sign(secret, ts, body):
    return "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body.decode()}".encode(), hashlib.sha256).hexdigest()




