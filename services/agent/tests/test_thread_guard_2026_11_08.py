"""thread-guard (2026-11-08, forensic-offthread S-9ZMQFN): a request-scoped Slack send
stays in the request's anchor thread, whatever chat the caller passes.

Live case: session 60103c05 — v2_sessions.chat_id = the requester's DM (D0B2XF1HEKC), the
anchor = the channel thread (C0CAXSNK5M0 / 1794143859.298489). The worker's finalize card
(chat = session chat, no inbound context) failed chat_matches → resolve_for_send None →
shared._slack_send posted TOP-LEVEL in the DM. shadow = log only; on (default since deploy 3) = redirect;
force_thread exempt; every Slack post logs ts + thread_ts + channel. Synthetic fixtures.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shared  # noqa: E402
from v2 import request_anchor as ra  # noqa: E402

DM, CH, ROOT = "D0B2XF1HEKC", "C0CAXSNK5M0", "1794143859.298489"
SID = "60103c05-c001-4dcb-acb4-9183d41a7c81"


def _session(chat=DM, anchor_chat=CH, legacy=False, tenant="tenant_aa43b315816d96fe"):
    a = {"channel": "slack", "chat_id": anchor_chat, "root": ROOT, "msg_id": ROOT}
    if legacy:
        a["legacy"] = True
    return {"id": SID, "tenant_id": tenant, "channel": "slack", "chat_id": chat,
            "state": "spec_executing_parallel", "phone": "user_5a446d973911b80c",
            "thread_ts": ROOT, "data": {"anchor": a, "spec_id": "spec_d1e09dbd9ddb43ba"}}


class _Log:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda event, **kw: self.lines.append((level, event, kw))

    def events(self, name):
        return [kw for _lv, ev, kw in self.lines if ev == name]


@pytest.fixture
def log(monkeypatch):
    rec = _Log()
    monkeypatch.setattr(ra, "_log", rec)
    return rec


# ── the pure decision ───────────────────────────────────────────────────

def test_60103c05_reproduced_resolve_for_send_goes_top_level():
    """The bug: worker send (no inbound context) with the session's DM chat → None."""
    assert ra.resolve_for_send(_session(), "slack", DM) is None


def test_guard_target_is_the_anchor_for_60103c05():
    a = ra.guard_target(_session(), "slack", DM, None)
    assert a and a["chat_id"] == CH and a["root"] == ROOT


@pytest.mark.parametrize("sess, chat, ts", [
    (_session(chat=CH), CH, ROOT),                    # channel session, same chat, threaded
    (_session(chat=DM, anchor_chat=DM), DM, None),    # DM session, DM anchor
    (_session(legacy=True), DM, None),                # legacy thread-only anchor
    (_session(), DM, "1794144836.777569"),            # the send has its own thread (inbound reply)
    (None, DM, None),                                 # no session = not request-scoped
    ({"id": "s", "channel": "slack", "chat_id": DM, "data": {}}, DM, None),   # no anchor
])
def test_guard_target_none_when_not_leaving_the_thread(sess, chat, ts):
    assert ra.guard_target(sess, "slack", chat, ts) is None


def test_guard_other_channel_never_redirects():
    assert ra.guard_target(_session(), "whatsapp", DM, None) is None


def test_apply_never_raises(monkeypatch, log):
    monkeypatch.setattr(ra, "anchor_of", lambda s: 1 / 0)
    assert ra.apply_thread_guard(_session(), "slack", DM, None) == (DM, None)
    assert log.events("thread_guard_failed")


# ── shared._slack_send end to end (Slack at the HTTP boundary) ──────────

class _Resp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class _Client:
    def __init__(self):
        self.posts = []

    async def post(self, url, headers=None, json=None):
        self.posts.append(json)
        return _Resp({"ok": True, "ts": "1794145000.000100", "channel": json["channel"]})


@pytest.fixture
def slack(monkeypatch):
    client = _Client()
    monkeypatch.setattr(shared, "_slack_send_token_sync",
                        lambda u, c: ("xoxb-test", "tenant_aa43b315816d96fe"))
    import api.slack_oauth as so

    async def _fresh(_t):
        return None
    monkeypatch.setattr(so, "ensure_fresh_slack_token", _fresh)
    monkeypatch.setattr(shared, "_get_wa_client", lambda: client)
    from initiatives import threads

    async def _prep(token, payload, session=None, override=False):
        return payload, None

    async def _after(p, data):
        return False
    monkeypatch.setattr(threads, "slack_prepare", _prep)
    monkeypatch.setattr(threads, "slack_after", _after)
    import addons.slack.blocks as sf
    monkeypatch.setattr(sf, "format_for_slack", lambda m, sid: {"text": m})
    return client


def _send(**kw):
    return asyncio.run(shared._slack_send("user_5a446d973911b80c", "📋 result card", DM, **kw))
















def test_log_chat_post_never_raises(log):
    ra.log_chat_post("x", channel=None, thread_ts=None, resp=None)
    assert log.events("chat_post")[0]["ok"] is False


# ── offline replay (7 days of prod Slack sessions: ids / chat ids / anchors only) ──
# The prod dump is NOT in the repo (ops box only): SQ_TG_REPLAY=<path to the json dump>.

_REPLAY = os.getenv("SQ_TG_REPLAY", "")


@pytest.mark.skipif(not (_REPLAY and os.path.exists(_REPLAY)), reason="ops-only replay dump")
def test_replay_only_60103c05_would_redirect():
    rows = json.load(open(_REPLAY))
    hits = [r["id"] for r in rows
            if ra.guard_target({"id": r["id"], "channel": "slack", "chat_id": r["chat_id"],
                                "thread_ts": r.get("thread_ts"),
                                "data": {"anchor": r["anchor"]} if r.get("anchor") else {}},
                               "slack", r["chat_id"], None)]
    assert len(rows) >= 50 and hits == [SID]
