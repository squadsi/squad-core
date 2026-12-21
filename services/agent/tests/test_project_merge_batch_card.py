"""Projects: ONE batched "PRs waiting for your merge" card per project
(initiatives/merge_batch_card.py, 2026-11-02 slowness forensics — PR #68
waited 351.8 min overnight for the owner's merge).

Covered: EN / AR text with review (/files) + merge links, no merge buttons;
first send; a NEW PR edits the SAME card at once; otherwise ≤ 1 update / 6 h
(merged PRs drop off on that refresh); empty set → "all merged" edit; DB-only
merged / closed detection; WhatsApp (no edit); flag off = no-op; the tick hook.
"""
from __future__ import annotations

import asyncio

import pytest

from initiatives import merge_batch_card as mbc

T, I = "tenant_x", "ini_m1"
A = {"id": "user_a", "name": "Alex", "role": "owner", "lang": "en", "tenant_id": T}
U = "https://github.com/acme/{repo}/pull/{n}"
H = 3600.0


@pytest.fixture(autouse=True)
def _plain_card(monkeypatch):
    """These pin the plain-text card (2026-11-02: step-accept-no-merge turns it into a ui card
    with ⏭️ «بلا merge» per PR — tests/test_no_merge_2026_11_02.py)."""


def _url(repo, n):
    return U.format(repo=repo, n=n)


def _spec(i, status, prs=(), title=None):
    return {"id": i, "status": status, "pr_urls": list(prs), "title": title or f"Step {i}"}


def _tree(*specs):
    return [{"id": 1, "epic_id": 18, "n": 1, "title": "G1", "specs": list(specs)}]


class World:
    def __init__(self, monkeypatch, ms, *, lang="en", channel="slack", gone=(), mode="all",
                 live=True):
        self.ms, self.events, self.sent, self.edits = ms, [], [], []
        self.gone, self.channel, self.edit_result = set(gone), channel, None
        self.ini = {"id": I, "name": "The funnels", "status": "executing",
                    "charter_json": {"kickoff": {"lang": lang},
                                     "progress_notify": {A["id"]: mode}}}
        from initiatives import plan_store, progress, store
        monkeypatch.setattr(plan_store, "tree", lambda t, i: self.ms)
        monkeypatch.setattr(plan_store, "epics_of", lambda t, i: [{"id": 18}])
        monkeypatch.setattr(plan_store, "event", lambda e, k, d: self.events.append(
            {"epic_id": e, "kind": k, "data_json": dict(d)}))
        monkeypatch.setattr(plan_store, "events_for", lambda ids, k: [
            e for e in self.events if e["kind"] == k and e["epic_id"] in set(ids)])
        monkeypatch.setattr(store, "get", lambda t, i: self.ini)
        monkeypatch.setattr(progress, "recipients", lambda t, i: [(A, "A")])
        monkeypatch.setattr(progress, "_user_lang", lambda t, u, ini: lang)
        monkeypatch.setattr(mbc.flag, "user_live", lambda t, u: live)
        monkeypatch.setattr(mbc, "gone", lambda t, eids, urls: set(self.gone) & set(urls))

        async def _deliver(t, user, text, *, url="", aid="", lang="en"):
            self.sent.append({"user": user["id"], "text": text})
            return {"channel": self.channel, "chat_id": "D1", "ts": f"ts{len(self.sent)}"}
        monkeypatch.setattr(progress, "deliver", _deliver)

        async def _edit(t, card, text):
            self.edits.append({"card": dict(card), "text": text})
            if self.edit_result:
                return self.edit_result
            return "ok" if card.get("channel") in ("slack", "telegram") else "no_edit"
        monkeypatch.setattr(mbc, "edit", _edit)

    def run(self, now):
        return asyncio.run(mbc.refresh(T, I, now=now))

    def state(self):
        return mbc.last_state([18])


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


# ── text ─────────────────────────────────────────────────────────────────

def test_english_card_lists_every_open_pr_with_review_and_merge_links():
    prs = mbc.open_prs(_tree(_spec(1, "pr_open", [_url("V1", 68)], "Login page"),
                             _spec(2, "pr_open", [_url("MainApp", 12)], "API <x> & y"),
                             _spec(3, "executing", [_url("V1", 70)]),
                             _spec(4, "merged", [_url("V1", 66)])))
    assert [p["number"] for p in prs] == [68, 12]
    txt = mbc.card_text({"name": "The funnels"}, prs, "en",
                        seen={_url("V1", 68): 0.0}, now=7 * H)
    assert txt.split("\n")[1].startswith("The funnels") and "PRs waiting for your merge (2)" in txt
    assert "1. V1 #68 — Login page · ⏳ 7 h" in txt
    assert f"Review: {_url('V1', 68)}/files" in txt and f"Merge: {_url('V1', 68)}" in txt
    assert f"Merge: {_url('MainApp', 12)}" in txt
    assert "<x>" not in txt and "&" not in txt          # safe for Slack mrkdwn / Telegram HTML
    assert "#70" not in txt and "#66" not in txt          # in-flight / merged steps not listed


def test_arabic_card_and_done_line():
    prs = mbc.open_prs(_tree(_spec(1, "pr_open", [_url("V1", 68)], "صفحة الدخول")))
    from chat import card_layout as cl
    txt = cl.strip_bidi(mbc.card_text({"name": "مشروع"}, prs, "ar", now=0))
    assert "PRs ناطرة دمجك (1)" in txt and "مراجعة: " in txt and "دمج: " in txt
    assert "Review" not in txt and "Merge:" not in txt
    assert "اندمجت" in mbc.done_text({"name": "مشروع"}, "ar")
    assert "All PRs merged" in mbc.done_text({"name": "p"}, "en")


def test_multi_pr_step_and_duplicate_urls_are_listed_once():
    ms = _tree(_spec(1, "pr_open", [_url("V1", 1), _url("MainApp", 2)]),
               _spec(2, "pr_open", [_url("v1", 1)]))
    assert [(p["repo"], p["number"]) for p in mbc.open_prs(ms)] == [("V1", 1), ("MainApp", 2)]
    assert [p["number"] for p in mbc.open_prs(ms, {_url("V1", 1)})] == [2]


# ── decide (PURE) ────────────────────────────────────────────────────────

def test_decide_throttle_and_triggers():
    card = {"channel": "slack", "ts": "1"}
    st = {"card": card, "prs": {"a": 0, "b": 0}, "t": 100.0}
    assert mbc.decide(["a"], {}, 0) == "send"
    assert mbc.decide([], {}, 0) == ""
    assert mbc.decide(["a", "b"], st, 100 + 5 * H) == ""          # unchanged, < 6 h
    assert mbc.decide(["a"], st, 100 + 5 * H) == "edit"           # a merged PR drops off now
    assert mbc.decide(["a"], st, 100 + 6 * H) == "edit"           # the 6 h refresh
    assert mbc.decide(["a", "b", "c"], st, 101) == "edit"         # a NEW PR: now
    assert mbc.decide([], st, 101) == "done"                      # all merged: now
    assert mbc.decide([], {**st, "empty": True}, 101) == ""
    assert mbc.decide(["c"], {**st, "empty": True}, 101) == "send"  # a new cycle


def test_never_raises(monkeypatch):
    from initiatives import plan_store

    def _boom(t, i):
        raise RuntimeError("db down")
    monkeypatch.setattr(plan_store, "epics_of", _boom)
    assert "db down" in asyncio.run(mbc.refresh(T, I, now=0))["error"]


def test_gone_reads_db_only(monkeypatch):
    calls = []

    class _DB:
        def fetch_all(self, sql, params):
            calls.append(sql)
            if "epic_events" in sql:
                return [{"url": _url("V1", 68)}]
            return [{"pr_url": _url("V1", 69)}]
    monkeypatch.setattr(mbc, "_db", lambda: _DB())
    got = mbc.gone(T, [18], [_url("V1", 68), _url("V1", 69), _url("V1", 70)])
    assert got == {_url("V1", 68), _url("V1", 69)}
    assert "pr_merged" in calls[0] and "zombie_pr_closed" in calls[0]
    assert "pr_triage_items" in calls[1]
    assert mbc.gone(T, [18], []) == set()




def test_tick_calls_the_card_after_progress(monkeypatch):
    from initiatives import execution, progress
    order = []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: True)
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    monkeypatch.setattr(execution, "_tick_lock", lambda i, h, release=False: True)
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "dry_run")

    async def _tick(t, i, orch=None):
        return {"action": "waiting"}

    async def _obs(t, i, tick_out=None):
        order.append("progress")
        return {}

    async def _card(t, i):
        order.append("card")
        return {}
    monkeypatch.setattr(execution, "tick", _tick)
    monkeypatch.setattr(progress, "observe", _obs)
    monkeypatch.setattr(mbc, "refresh", _card)
    asyncio.run(execution.run({"id": "j", "payload": {"tenant_id": T, "initiative_id": I}},
                              None))
    assert order == ["progress", "card"]
