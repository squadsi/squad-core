"""Streaming renderer (pure) + customer_out door (logic).

render_chat is pure and tested directly. customer_out imports the DB-coupled
store, so its `send` logic is exercised via source-extraction with fakes —
the real DB path is CI. The key behaviors: a `progress` send REQUIRES a
curated event (persist+render+send), and prompt/error/result send text as-is.
"""
from __future__ import annotations

import asyncio
import pathlib
import re

from v2.streaming import render
from v2.streaming.curate import CustomerEvent

# customer_out imports the DB-coupled store; read its SOURCE from file so the
# door's logic is testable without a DB (works locally + CI).
_CUSTOMER_OUT_SRC = (
    pathlib.Path(__file__).resolve().parents[1]
    / "v2/streaming/customer_out.py"
).read_text()


# ── render_chat (pure) ─────────────────────────────────────────────────
def test_render_phases():
    assert render.render_chat(CustomerEvent("S", "understanding", "Looking at your project", "info")).startswith("🔍")
    assert render.render_chat(CustomerEvent("S", "done", "Done — your pull request is ready", "milestone")).startswith("🎉")
    assert render.render_chat(CustomerEvent("S", "stopped", "That didn't go through", "error")).startswith("⚠️")


def test_render_building_shows_step():
    ev = CustomerEvent("S", "building", "Building the gate", "milestone", pct=20, step={"i": 1, "n": 5})
    assert render.render_chat(ev) == "🔨 Building the gate (1/5)"


def test_render_total_on_garbage():
    assert render.render_chat(CustomerEvent("S", "building", "", "info", step={"i": "x", "n": None})) == "🔨 Working on it"


# ── customer_out.send logic (extracted; fakes for the DB-coupled deps) ──
def _load_send():
    """Exec `send` + `_KINDS` with fake store/render so we don't import the
    DB-coupled module."""
    src = _CUSTOMER_OUT_SRC
    # pull just the `send` coroutine + `_KINDS` literal
    ns: dict = {}
    seg_kinds = re.search(r"_KINDS = .*?\}\)", src, re.S).group(0)
    seg_send = src[src.index("async def send("):]
    calls = {"persist": [], "render": [], "sent": []}

    class _Store:
        @staticmethod
        def persist_event(t, ref, ev):
            calls["persist"].append((t, ref, ev))
            return ev

    class _Render:
        @staticmethod
        def render_chat(ev):
            calls["render"].append(ev)
            return f"R:{ev.label}"

    ns.update({
        "frozenset": frozenset, "isinstance": isinstance,
        "CustomerEvent": CustomerEvent, "store": _Store, "render": _Render,
        "Optional": object, "SendFn": object,
    })
    exec(seg_kinds + "\n" + seg_send, ns)
    return ns["send"], calls


def _fake_send_fn(calls):
    async def _f(phone, msg, channel, chat_id):
        calls["sent"].append((phone, msg, channel, chat_id))
    return _f


def _run(coro):
    # asyncio.run creates a fresh loop — get_event_loop() raises
    # "no current event loop" on Python 3.11 (CI) outside a running loop.
    return asyncio.run(coro)


def test_progress_requires_event_and_persists_renders_sends():
    send, calls = _load_send()
    fn = _fake_send_fn(calls)
    ev = CustomerEvent("S-1", "building", "Build A", "milestone", step={"i": 1, "n": 3})
    _run(send("progress", tenant_id="t", spec_ref="S-1", phone="p", channel="whatsapp",
              chat_id=None, send_fn=fn, event=ev))
    assert len(calls["persist"]) == 1 and len(calls["render"]) == 1
    assert calls["sent"] == [("p", "R:Build A", "whatsapp", None)]


def test_progress_without_event_sends_nothing():
    send, calls = _load_send()
    fn = _fake_send_fn(calls)
    _run(send("progress", tenant_id="t", spec_ref="S", phone="p", channel="c",
              chat_id=None, send_fn=fn, event=None))
    assert calls["sent"] == [] and calls["persist"] == []


def test_prompt_error_result_send_text_as_is():
    for kind in ("prompt", "error", "result"):
        send, calls = _load_send()
        fn = _fake_send_fn(calls)
        _run(send(kind, tenant_id="t", spec_ref="S", phone="p", channel="c",
                  chat_id="x", send_fn=fn, text="hello"))
        assert calls["sent"] == [("p", "hello", "c", "x")]
        assert calls["persist"] == []   # non-progress never persists


def test_unknown_kind_does_nothing():
    send, calls = _load_send()
    fn = _fake_send_fn(calls)
    _run(send("nope", tenant_id="t", spec_ref="S", phone="p", channel="c",
              chat_id=None, send_fn=fn, text="x"))
    assert calls["sent"] == []


def test_door_source_pins_the_guarantee():
    """progress path must require a CustomerEvent + persist + render."""
    src = _CUSTOMER_OUT_SRC
    assert "isinstance(event, CustomerEvent)" in src
    assert "store.persist_event" in src and "render.render_chat" in src
