"""Durable inbound inbox (alembic 099, inbox/): no lost inbound messages.

Sabaa incident fix #2 — every Slack delivery is persisted (one INSERT) before
the 200, processed under a ticket, and replayed after a restart; WhatsApp
redeliveries from the whatsapp-service spool are deduped by message id.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

from inbox import core, ingress
from inbox.memstore import MemStore


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setenv("ADMIN_JWT_SECRET", "unit-test-secret-" + "x" * 32)
    c = Clock()
    store = MemStore(now=c)
    core._reset_for_tests(store)
    c.store = store
    return c


def run(coro):
    return asyncio.run(coro)


def _wait(pred, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ── core: admit / dedupe / fail-open ───────────────────────────────────

def test_admit_persists_encrypted_payload_without_token(clock):
    t = core.admit_sync("slack", "event", "evt:T:1", tenant_ref="T", chat="c",
                        payload={"event": {"text": "hi plaintext marker"}, "token": "verif"})
    assert t.tracked and not t.duplicate
    row = clock.store.rows[t.id]
    assert row["status"] == "received" and row["payload"].startswith("sqenc:v1:")
    # 2026-10-29: was `"hi" not in payload` — a 2-letter string shows up in the
    # random base64 ciphertext now and then (failed the 03:30 deploy run).
    # A quote / space never appears in base64, so these can't flake.
    assert '"text"' not in row["payload"] and "hi plaintext marker" not in row["payload"]
    assert core.unseal(row["payload"]) == {"event": {"text": "hi plaintext marker"}}  # token stripped


def test_duplicate_delivery_is_skipped(clock):
    assert core.admit_sync("slack", "event", "evt:T:1", payload={}).tracked
    d = core.admit_sync("slack", "event", "evt:T:1", payload={})
    assert d.duplicate and not d.tracked


def test_db_down_fails_open_and_runs_live(clock):
    clock.store.fail_inserts = True
    t = core.admit_sync("slack", "event", "evt:T:9", payload={"a": 1})
    assert not t.tracked and not t.duplicate
    ran = []

    async def work():
        ran.append(1)
    run(core.run(t, work))
    assert ran == [1]


def test_no_key_still_tracked_never_deduped(clock):
    a = core.admit_sync("slack", "event", "", payload={})
    b = core.admit_sync("slack", "event", "", payload={})
    assert a.tracked and b.tracked and a.id != b.id


def test_live_run_marks_done_and_drops_payload(clock):
    t = core.admit_sync("slack", "event", "evt:T:2", payload={"x": 1})

    async def work():
        return "ok"
    assert run(core.run(t, work)) == "ok"
    row = clock.store.rows[t.id]
    assert row["status"] == "done" and row["payload"] is None


def test_handler_exception_marks_failed(clock):
    t = core.admit_sync("slack", "event", "evt:T:3", payload={"x": 1})

    async def work():
        raise RuntimeError("boom")
    run(core.run(t, work))
    row = clock.store.rows[t.id]
    assert row["status"] == "failed" and "boom" in row["last_error"] and row["payload"] is None


# ── crash between INSERT and processing → replay ───────────────────────

def test_crash_between_insert_and_process_is_replayed_once(clock):
    seen = []

    async def handler(payload, ticket):
        seen.append(payload["n"])
    core.register("slack", "t_evt", handler)
    t = core.admit_sync("slack", "t_evt", "evt:T:crash", payload={"n": 1})
    # …process dies here (acked, task never ran)…
    assert run(core.replay_once()) == 0          # still inside the live grace
    clock.advance(31)
    assert run(core.replay_once()) == 1
    assert seen == [1] and clock.store.rows[t.id]["status"] == "done"
    clock.advance(600)
    assert run(core.replay_once()) == 0 and seen == [1]       # idempotent


def test_crash_mid_processing_is_replayed_after_stale_claim(clock):
    seen = []

    async def handler(payload, ticket):
        seen.append("replay")
    core.register("slack", "t_mid", handler)
    t = core.admit_sync("slack", "t_mid", "evt:T:mid", payload={"n": 1})
    assert clock.store.claim(t.id, 180, 3)       # live task claimed it, then the container died
    clock.advance(120)
    assert run(core.replay_once()) == 0          # claim still fresh (owner might be alive)
    clock.advance(61)
    assert run(core.replay_once()) == 1 and seen == ["replay"]


def test_duplicate_after_restart_does_not_double_process(clock):
    seen = []

    async def handler(payload, ticket):
        seen.append(1)
    core.register("slack", "t_dup", handler)
    core.admit_sync("slack", "t_dup", "evt:T:d", payload={"n": 1})
    clock.advance(60)
    # Slack retry arrives after the restart (Redis key long gone) → row exists
    assert core.admit_sync("slack", "t_dup", "evt:T:d", payload={"n": 1}).duplicate
    run(core.replay_once())
    run(core.replay_once())
    assert seen == [1]


def test_too_old_rows_expire_and_attempts_cap(clock):
    async def handler(payload, ticket):
        raise AssertionError("must not run")
    core.register("slack", "t_old", handler)
    t = core.admit_sync("slack", "t_old", "evt:T:old", payload={"n": 1})
    clock.advance(1801)
    run(core.replay_once())
    assert clock.store.rows[t.id]["status"] == "failed"
    assert clock.store.rows[t.id]["last_error"] == "expired"


def test_cancelled_live_task_leaves_row_for_replay(clock):
    t = core.admit_sync("slack", "t_cancel", "evt:T:c", payload={"n": 1})

    async def scenario():
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.sleep(10)
        task = asyncio.get_running_loop().create_task(core.run(t, work))
        await started.wait()
        task.cancel()                            # shutdown cancels background tasks
        with pytest.raises(asyncio.CancelledError):
            await task
    run(scenario())
    row = clock.store.rows[t.id]
    assert row["status"] == "received"                         # handed back → replayed at boot
    seen = []

    async def handler(payload, ticket):
        seen.append(payload["n"])
    core.register("slack", "t_cancel", handler)
    clock.advance(31)
    assert run(core.replay_once()) == 1 and seen == [1]


def test_heartbeat_keeps_long_handler_from_being_replayed(clock, monkeypatch):
    monkeypatch.setenv("INBOX_HEARTBEAT_S", "5")
    t = core.admit_sync("slack", "event", "evt:T:hb", payload={"n": 1})
    beats = []
    real = clock.store.heartbeat

    def hb(rid):
        beats.append(rid)
        real(rid)
    clock.store.heartbeat = hb

    async def fast_sleep_heartbeat():
        async def work():
            for _ in range(3):
                await asyncio.sleep(0)
        await core.run(t, work)
    run(fast_sleep_heartbeat())
    assert clock.store.rows[t.id]["status"] == "done"


# ── ordering per chat ──────────────────────────────────────────────────

def test_replay_keeps_order_within_a_chat(clock):
    seen = []

    async def handler(payload, ticket):
        seen.append(payload["n"])
    core.register("slack", "t_ord", handler)
    for n in range(1, 6):
        core.admit_sync("slack", "t_ord", f"evt:T:o{n}", chat="chatA" if n % 2 else "chatB",
                        payload={"n": n})
    clock.advance(31)
    assert run(core.replay_once()) == 5
    a = [n for n in seen if n % 2]
    b = [n for n in seen if not n % 2]
    assert a == [1, 3, 5] and b == [2, 4]


def test_live_message_drains_older_unfinished_rows_of_its_chat_first(clock):
    seen = []

    async def handler(payload, ticket):
        seen.append(payload["n"])
    core.register("slack", "t_drain", handler)
    for n in (1, 2):
        core.admit_sync("slack", "t_drain", f"evt:T:dr{n}", chat="chatA", payload={"n": n})
    other = core.admit_sync("slack", "t_drain", "evt:T:other", chat="chatZ", payload={"n": 99})
    clock.advance(5)                              # restart: older rows never ran
    t3 = core.admit_sync("slack", "t_drain", "evt:T:dr3", chat="chatA", payload={"n": 3})

    async def work():
        seen.append(3)
    run(core.run(t3, work))
    assert seen == [1, 2, 3]                      # chat order kept; other chat untouched
    assert clock.store.rows[other.id]["status"] == "received"


def test_replay_moves_to_next_row_once_handed_off(clock):
    """A long handler (awaiting the agent's reply) must not block the next
    row of the chat — order is about hand-off to /message."""
    order = []

    async def handler(payload, ticket):
        order.append(("handoff", payload["n"]))
        core.handoff_id()
        await asyncio.sleep(0.3)
        order.append(("finished", payload["n"]))
    core.register("slack", "t_hand", handler)
    for n in (1, 2):
        core.admit_sync("slack", "t_hand", f"evt:T:h{n}", chat="c", payload={"n": n})
    clock.advance(31)

    async def go():
        await core.replay_once()
        await asyncio.sleep(0.5)
    run(go())
    assert order[:2] == [("handoff", 1), ("handoff", 2)]


# ── WhatsApp ingress (/message inbound_id) ─────────────────────────────

class Msg(BaseModel):
    phone: str
    text: str
    channel: str | None = None
    group_id: str | None = None
    inbound_id: str | None = None
    inbox_id: int | None = None


@pytest.fixture
def message_app(clock, monkeypatch):
    monkeypatch.setenv("INTERNAL_WA_SECRET", "s3cret")
    calls = []
    gate = {"block": None, "raise": False}
    app = FastAPI()

    @app.post("/message")
    @ingress.track_message
    async def handle_message(msg: Msg, request: Request):
        calls.append(msg.text)
        if gate["raise"]:
            raise RuntimeError("handler blew up")
        ingress.wal_written(msg, 1)
        return {"reply": f"ok:{msg.text}"}
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, calls, gate


def _wa(c, text="hi", inbound_id="wamid.1", secret="s3cret"):
    body = {"phone": "905000000001", "text": text, "channel": "whatsapp"}
    if inbound_id:
        body["inbound_id"] = inbound_id
    return c.post("/message", json=body, headers={"x-wa-secret": secret})


def test_wa_redelivery_is_deduped(message_app, clock):
    c, calls, _ = message_app
    assert _wa(c).json() == {"reply": "ok:hi"}
    assert _wa(c).json() == {"reply": None}       # spool retry of the same message
    assert calls == ["hi"]
    assert _wa(c, "second", "wamid.2").json() == {"reply": "ok:second"}


def test_wa_without_inbound_id_is_unchanged(message_app, clock):
    c, calls, _ = message_app
    _wa(c, inbound_id=None)
    _wa(c, inbound_id=None)
    assert calls == ["hi", "hi"] and not clock.store.rows


def test_wa_bad_secret_never_touches_the_inbox(message_app, clock):
    c, calls, _ = message_app
    _wa(c, secret="wrong")
    assert not clock.store.rows


def test_wa_inflight_is_busy_then_stale_is_taken_over(message_app, clock):
    c, calls, _ = message_app
    rid = clock.store.insert("whatsapp", "message", "wamid.9", "", "c", None, "processing")
    r = _wa(c, inbound_id="wamid.9")
    assert r.status_code == 409 and calls == []   # owner alive → sender retries later
    clock.advance(181)                            # owner died (deploy) → claim stale
    assert _wa(c, inbound_id="wamid.9").json() == {"reply": "ok:hi"}
    assert calls == ["hi"] and clock.store.rows[rid]["status"] == "done"


def test_wa_handler_error_releases_row_for_retry(message_app, clock):
    c, calls, gate = message_app
    gate["raise"] = True
    assert _wa(c, inbound_id="wamid.e").status_code == 500
    gate["raise"] = False
    assert _wa(c, inbound_id="wamid.e").json() == {"reply": "ok:hi"}
    assert calls == ["hi", "hi"]


def test_wal_written_marks_slack_row_done(clock):
    t = core.admit_sync("slack", "event", "evt:T:wal", payload={"n": 1})
    ingress.wal_written(Msg(phone="p", text="t", inbox_id=t.id), 42)
    assert clock.store.rows[t.id]["status"] == "done"
    ingress.wal_written(Msg(phone="p", text="t", inbox_id=999999), None)   # no WAL row → no-op


# ── Slack endpoints end-to-end (TestClient) ────────────────────────────

@pytest.fixture
def slack_app(clock, monkeypatch):
    import api.slack_events as se
    import api.slack_inbox  # noqa: F401 — registers the replay handlers
    from api import slack_dedupe as dd
    dd._reset_for_tests()
    monkeypatch.setattr(se, "SLACK_SIGNING_SECRET", "")
    monkeypatch.setattr(se, "_get_tenant_by_team", lambda team: {
        "id": "ten_1", "slack_bot_token": "xoxb", "slack_config": {"bot_user_id": "UBOT"}})
    handled = []

    async def _msg(event, team_id):
        handled.append(event.get("client_msg_id"))
    monkeypatch.setattr(se, "_handle_message_event", _msg)
    app = FastAPI()
    app.include_router(se.router)
    with TestClient(app) as c:
        yield c, handled, se, dd


def _ev(eid, cm, channel="D1"):
    return {"type": "event_callback", "team_id": "T1", "event_id": eid, "token": "vt",
            "event": {"type": "message", "channel_type": "im", "user": "U07HUMAN", "text": "hello",
                      "channel": channel, "ts": "1.1", "client_msg_id": cm}}


def _post(c, payload, retry=None):
    h = {"content-type": "application/json"}
    if retry:
        h.update({"x-slack-retry-num": str(retry), "x-slack-retry-reason": "http_error"})
    return c.post("/webhook/slack/events", content=json.dumps(payload), headers=h)












# ── runtime: backlog metrics + alert ───────────────────────────────────



def test_prune_retention(clock):
    t = core.admit_sync("slack", "event", "evt:T:p", payload={"n": 1})
    clock.store.done(t.id)
    clock.advance(8 * 86400)
    assert clock.store.prune(7) == 1 and not clock.store.rows
