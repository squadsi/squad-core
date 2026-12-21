"""The requester gets the final verdict (first live PR, 2026-12-21): a web / CLI session has no thread anchor,
and the late verdict was dropped (gate_send_policy.no_anchor_not_sent) while the PR said «Result sent»."""
import asyncio

from v2 import owner_minimal as om
from v2 import pr_body_v2 as v
from v2.orchestration import gate_send_policy as gsp


def _run(coro):
    return asyncio.run(coro)


def test_web_session_without_anchor_is_delivered():
    got = []

    async def send(phone, msg, channel, chat):
        got.append((phone, msg, channel, chat))
        return "id1"

    sess = {"id": "s1", "phone": "web:u1", "channel": "web", "chat_id": "web:u1", "data": {}}
    ok = _run(gsp.anchored_send({"id": "spec_1"}, {"phone": "-"}, "⚠️ verdict", send, session_of=lambda s: sess))
    assert ok is True and got == [("web:u1", "⚠️ verdict", "web", "web:u1")]


def test_threaded_session_without_anchor_still_refused(monkeypatch):
    import channels
    monkeypatch.setattr(channels, "capability", lambda ch, cap: cap == "threads" and ch == "slack")
    got = []

    async def send(*a):
        got.append(a)

    sess = {"id": "s2", "phone": "U1", "channel": "slack", "chat_id": "C1", "data": {}}
    assert _run(gsp.anchored_send({"id": "spec_2"}, {}, "x", send, session_of=lambda s: sess)) is False
    assert got == []


def test_no_session_refused():
    async def send(*a):
        raise AssertionError("must not send")

    assert _run(gsp.anchored_send({"id": "spec_3"}, {}, "x", send, session_of=lambda s: None)) is False


def test_explicit_refusal_reported():
    async def send(*a):
        return False

    sess = {"id": "s4", "phone": "web:u1", "channel": "web", "data": {}}
    assert _run(gsp.anchored_send({"id": "spec_4"}, {}, "x", send, session_of=lambda s: sess)) is False


def test_updates_comment_kinds_are_honest():
    base = {"at": "2026-12-21 17:07 UTC", "text": "⚠️ Update: not verified"}
    assert "Result sent to the requester" in v.entry_line({**base, "where": "result"}, "en")
    pend = v.entry_line({**base, "where": "result_pending"}, "en")
    assert "Result sent" not in pend and "final verdict goes to the requester" in pend
    uns = v.entry_line({**base, "where": "result_unsent"}, "en")
    assert "could not be delivered" in uns and "Result sent" not in uns


def test_send_final_marks_result_after_the_send(monkeypatch):
    order = []
    monkeypatch.setattr(om, "divert", lambda spec, text, where, **k: order.append(("divert", where)) or True)
    monkeypatch.setattr(om, "_build_needed", lambda *a: False)
    monkeypatch.setattr(om, "compose_final", lambda *a, **k: "✅ Done")

    async def send(text):
        order.append(("send", text))
        return False

    _run(om.send_final(spec_id="spec_5", rec={}, session={}, send=send, details="card",
                       get_spec=lambda s: {"id": s}, update_spec=lambda *a, **k: None))
    assert order == [("send", "✅ Done"), ("divert", "result_unsent")]


def test_gate_verdict_sent_once_and_marked_on_the_pr(monkeypatch):
    from v2.orchestration import spec_status as ss
    from v2.orchestration import success_gate as sg
    sent, entries = [], []

    async def fake_send(rec, msg, send, spec=None, where="success_gate"):
        sent.append(msg)
        return True

    monkeypatch.setattr(sg, "_send", fake_send)
    monkeypatch.setattr(ss, "allow", lambda *a, **k: (True, ""))
    monkeypatch.setattr(ss, "record", lambda *a, **k: None)
    monkeypatch.setattr(om, "divert", lambda spec, text, where, **k: entries.append(where) or True)

    async def send(*a):
        return "id"

    spec = {"id": "spec_dup1"}
    for _ in range(2):    # two resolves of the same verdict (sweep + deferred build end)
        _run(ss.gate_say({}, "✅ Done — build verified", send, spec, {}, {}, 0.0, [], lambda *a, **k: None))
    assert sent == ["✅ Done — build verified"] and entries == ["result"]


def test_header_cache_invalidated():
    v._CACHE["https://github.com/o/r/pull/9"] = (1e18, {"reasons": [{"kind": "journey_running"}]})
    v.invalidate("https://github.com/o/r/pull/9")
    assert "https://github.com/o/r/pull/9" not in v._CACHE
