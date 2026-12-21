"""2026-11-03 06:55 — project updates ALL in the project thread.

Owner order (Alex): no top-level message for a project at all — no pointer, no
digest line, no re-root «fresh root» post; in channels AND 1:1 DMs. The project's
first root stays. Flag off → the live-pointer behavior (e5361e80).
Synthetic fixtures only (internal test tenant).
"""
from __future__ import annotations

import pytest

from addons.slack import approver as slack_api
from initiatives import threads
from tests.test_project_ping_live_2026_11_03 import (
    IID,
    Store,
    T,
)


@pytest.fixture
def S(monkeypatch):
    monkeypatch.delenv("SQ_PROJECT_THREADS_PING", raising=False)
    s = Store()
    threads._pointers.clear()
    threads._live.clear()
    threads._cleaned.clear()
    for name in ("get_row", "find_by_root", "insert_row", "update_row", "forget",
                 "mark_owner_replied", "claim_ping", "reroot_row"):
        monkeypatch.setattr(threads, name, getattr(s, name))
    monkeypatch.setattr(threads, "open_count", lambda t, i: s.open)
    monkeypatch.setattr(threads, "root_text", lambda t, ini, lang: "📁 root Funnels")
    monkeypatch.setattr(threads, "enabled", lambda t: True)
    monkeypatch.setattr(threads, "_lang", lambda sc, ini: "ar")
    monkeypatch.setattr(threads, "ready_prs_still_open", lambda t, i, urls: list(urls))
    from initiatives import store
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "name": "Funnels",
                                                    "status": "executing"})
    monkeypatch.setattr(slack_api, "_slack_raw", s.slack_raw)
    return s


def _top_level(s, channel):
    return [b for m, b in s.slack if m == "chat.postMessage" and "thread_ts" not in b
            and b.get("channel") == channel]


def _in_thread(s, channel):
    root = s.rows[(T, IID, "slack", channel)]["root_ts"]
    return [b for m, b in s.slack if m == "chat.postMessage" and b.get("thread_ts") == root
            and b.get("channel") == channel]


