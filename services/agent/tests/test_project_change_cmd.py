"""test_project_change_cmd — the owner's typed decision change (2026-10-27).

Replayed with SYNTHETIC fixtures (no customer data): the owner typed
"/project change Acme Funnels قرار قاعدة البيانات" on Slack. Two ended
projects "The funnels in acme" scored 1.0 against "Acme Funnels"
(bag-of-words: all of the name's words present = "exact"), so the command
answered with an ENGLISH "Which project do you mean?" picker that listed the
ended projects, the picked project lost the rest of the command («قرار قاعدة
البيانات» was eaten as part of the "name"), and the reply was the generic
"Tell me what to change: /project change <id> <change>".

Pinned here:
  * an exact (normalized) name wins; a reordered / longer text is CLOSE, never
    exact; the longest project-name prefix is split off, Arabic args kept;
  * mutating verbs: a live project beats ended ones of the same name, and
    ended projects are never offered in a picker while a live one matches;
  * the exact text (Slack + Telegram) goes straight to the decision reopen
    (🔁 «قاعدة البيانات») in Arabic;
  * a genuine picker is Arabic, has no ids / typed commands, keeps the args,
    and the pick continues the SAME decision change;
  * "/project change <project>" alone never shows a command template.
"""
from __future__ import annotations

import asyncio

import pytest

from chat import cards, repo, resolver, ui
from commands.context import CommandContext
from commands.handlers import project as P
from initiatives import control, gates, store
from initiatives import decision_change as dc

T = "t_syn_chg"
ALEX = {"id": "u_alex", "tenant_id": T, "role": "owner", "name": "Alex", "lang": ""}
LIVE = "ini_syn_live"
TEXT = "change Acme Funnels قرار قاعدة البيانات"
ITEMS = [{"id": 159, "kind": "arch", "cat": "language_framework", "text": "C# ASP.NET Core"},
         {"id": 160, "kind": "arch", "cat": "database",
          "text": "SQL Server with EF Core and migrations, own database"},
         {"id": 162, "kind": "arch", "cat": "data_access", "text": "No direct access to V1"}]


def _projects():
    return [
        {"id": LIVE, "name": "Acme Funnels", "status": "executing", "created_by": "u_alex",
         "created_at": "2026-10-26T23:12:30+00:00", "charter_json": {}},
        {"id": "ini_syn_arabic", "name": "في اكاديميات Acme Funnels يقدر",
         "status": "cancelled", "created_by": "u_alex", "created_at": "2026-10-26T21:42:48+00:00"},
        {"id": "ini_syn_old1", "name": "The funnels in acme", "status": "cancelled",
         "created_by": "u_alex", "created_at": "2026-10-26T17:04:48+00:00"},
        {"id": "ini_syn_old2", "name": "The funnels in acme", "status": "cancelled",
         "created_by": "u_alex", "created_at": "2026-10-26T12:45:55+00:00"},
        {"id": "ini_syn_pay", "name": "Payments (inventory eval)", "status": "inventory_review",
         "created_by": "u_alex", "created_at": "2026-10-25T04:52:01+00:00"},
    ]


@pytest.fixture
def w(monkeypatch):
    class W:
        projects = _projects()
        reopened: list = []
        cards_made: list = []

    def _get(t, iid):
        return next((dict(p) for p in W.projects if p["id"] == iid), None)

    monkeypatch.setattr(P, "_visible", lambda ctx: True)
    monkeypatch.setattr(store, "get_user", lambda u, t: dict(ALEX))
    monkeypatch.setattr(store, "list_for_tenant", lambda t, limit=50: [dict(p) for p in W.projects])
    monkeypatch.setattr(store, "get", _get)
    monkeypatch.setattr(store, "pending_charter", lambda *a: None)
    monkeypatch.setattr(gates, "pending_gate", lambda *a: None)
    monkeypatch.setattr(cards, "cards_enabled", lambda t: True)
    monkeypatch.setattr(resolver, "remember", lambda *a: None)
    monkeypatch.setattr(control, "may_control", lambda *a: True)
    monkeypatch.setattr(dc, "changeable", lambda t, i: [dict(x) for x in ITEMS])
    monkeypatch.setattr(P, "_sweep_cards", lambda *a: None)

    def _create_action(**k):
        W.cards_made.append(k)
        return f"act_{len(W.cards_made)}"
    monkeypatch.setattr(repo, "create_action", _create_action)

    async def _reopen(t, ini, did, user, **k):
        W.reopened.append((ini["id"], did, k.get("lang")))
        return {"question_id": 951, "paused": True,
                "label": dc.label_of(next(i for i in ITEMS if i["id"] == did), "ar")}
    monkeypatch.setattr(dc, "reopen", _reopen)
    return W


def _ctx(channel):
    chat = "D0SYN" if channel == "slack" else "100200"
    return CommandContext(tenant_id=T, user_id="u_alex", channel=channel,
                          channel_user_id="U0SYN" if channel == "slack" else chat,
                          channel_chat_id=chat, message_id="m1", meta={})


# ── name scoring / splitting ─────────────────────────────────────────────

def test_reordered_or_longer_text_is_close_never_exact():
    assert resolver.name_score("Acme Funnels", "Acme Funnels") == 1.0
    assert resolver.name_score("acme  FUNNELS", "Acme Funnels") == 1.0
    assert resolver.name_score("Acme Funnels", "The funnels in acme") < 0.98
    assert resolver.name_score("Acme Funnels قرار قاعدة البيانات",
                               "Acme Funnels") < 0.98
    assert resolver.name_score("Funnels in acme", "The funnels in acme") >= 0.98


def test_longest_name_prefix_with_arabic_args():
    ps = _projects()
    ini, tail = resolver.split_leading_name("Acme Funnels قرار قاعدة البيانات", ps,
                                            prefer_live=True)
    assert ini["id"] == LIVE and tail == "قرار قاعدة البيانات"
    assert resolver.leading_name_ties("Acme Funnels قرار قاعدة البيانات", ps,
                                      prefer_live=True) == []
    ini, tail = resolver.split_leading_name("acme funnels: قاعدة البيانات", ps)
    assert ini["id"] == LIVE and tail == "قاعدة البيانات"


def test_live_project_beats_ended_ones_with_the_same_name():
    ps = _projects() + [{"id": "ini_syn_old3", "name": "Acme Funnels",
                         "status": "cancelled", "created_at": "2026-10-20T10:00:00+00:00"}]
    ini, tail = resolver.split_leading_name("Acme Funnels قرار قاعدة البيانات", ps,
                                            prefer_live=True)
    assert ini["id"] == LIVE and tail == "قرار قاعدة البيانات"
    # read-only verbs (no prefer_live) still ask between the two
    assert {p["id"] for p in resolver.leading_name_ties("Acme Funnels x", ps)} == {
        LIVE, "ini_syn_old3"}


def test_an_ended_project_named_explicitly_still_resolves():
    ps = [p for p in _projects() if p["id"] != "ini_syn_old2"]
    ini, tail = resolver.split_leading_name("The funnels in acme قرار قاعدة البيانات", ps,
                                            prefer_live=True)
    assert ini["id"] == "ini_syn_old1" and tail == "قرار قاعدة البيانات"


# ── the owner's exact text: straight to the reopen ───────────────────────

@pytest.mark.parametrize("channel", ["slack", "telegram"])
def test_owner_exact_text_opens_the_database_decision(w, channel):
    res = asyncio.run(P.cmd_project(_ctx(channel), TEXT))
    assert w.reopened == [(LIVE, 160, "ar")]
    assert "🔁 فتحت «قاعدة البيانات»" in res.text
    assert not w.cards_made or all(c["kind"] != "disambig" for c in w.cards_made)
    for bad in ("Which project", "Tell me what to change", "/project", "ini_", "<id>"):
        assert bad not in res.text


def test_ended_projects_never_offered_in_a_mutating_picker(w):
    w.projects = _projects() + [{"id": "ini_syn_live2", "name": "Acme Funnels",
                                 "status": "paused", "created_by": "u_alex",
                                 "created_at": "2026-10-27T09:00:00+00:00"}]
    res = asyncio.run(P.cmd_project(_ctx("slack"), TEXT))
    card = res.payload["ui"]
    assert card["kind"] == "disambig" and card["lang"] == "ar"
    data = w.cards_made[-1]["subject"]["ui"]
    assert set(data["ids"]) == {LIVE, "ini_syn_live2"}          # no cancelled ones
    assert data["rest"] == "قرار قاعدة البيانات" and data["verb"] == "change"
    assert "أيّا مشروع بتقصد؟" in card["text"]
    for bad in ("Which project", "/project", "ini_", "Other…"):
        assert bad not in card["text"] and all(bad not in o["label"] for o in card["options"])
    assert "📂 غيره…" in [o["label"] for o in card["options"]]


@pytest.mark.parametrize("channel", ["slack", "telegram"])
def test_picker_keeps_the_args_and_continues_the_same_change(w, channel):
    w.projects = _projects() + [{"id": "ini_syn_live2", "name": "Acme Funnels",
                                 "status": "paused", "created_by": "u_alex",
                                 "created_at": "2026-10-27T09:00:00+00:00"}]
    asyncio.run(P.cmd_project(_ctx(channel), TEXT))
    sub = w.cards_made[-1]["subject"]
    data = sub["ui"]
    here = ui.Origin(**{k: v for k, v in sub["origin"].items()
                        if k in ("tenant_id", "user_id", "channel", "phone", "chat_id", "lang")})
    key = f"p{data['ids'].index(LIVE) + 1}"
    out = asyncio.run(ui._do(here, here, dict(ALEX), {"kind": "disambig"}, key, data))
    assert w.reopened == [(LIVE, 160, "ar")]
    assert "🔁 فتحت «قاعدة البيانات»" in out
    assert "Tell me what to change" not in out and "/project" not in out


def test_three_cancelled_with_one_name_and_nothing_live_still_ask_in_arabic(w):
    w.projects = [p for p in _projects() if p["id"] not in (LIVE,)]
    res = asyncio.run(P.cmd_project(_ctx("telegram"),
                                    "change The funnels in acme قرار قاعدة البيانات"))
    card = res.payload["ui"]
    assert card["kind"] == "disambig" and card["lang"] == "ar"
    assert w.cards_made[-1]["subject"]["ui"]["rest"] == "قرار قاعدة البيانات"


# ── never a typed command template ───────────────────────────────────────

@pytest.mark.parametrize("channel", ["slack", "telegram"])
def test_change_without_text_offers_the_decisions_not_a_template(w, channel):
    res = asyncio.run(P.cmd_project(_ctx(channel), "change Acme Funnels قرار"))
    assert "/project" not in (res.text or "") and "<id>" not in (res.text or "")
    res = asyncio.run(P.cmd_project(_ctx(channel), f"تعديل {LIVE}"))
    card = (res.payload or {}).get("ui") or {}
    assert card.get("kind") == "decision_change" or "قاعدة البيانات" in res.text
    assert "/project" not in res.text and "<id>" not in res.text and "ini_" not in res.text


def test_change_without_text_while_a_gate_waits_asks_in_words(w, monkeypatch):
    monkeypatch.setattr(gates, "pending_gate", lambda *a: {"id": 5})
    res = asyncio.run(P.cmd_project(_ctx("telegram"), f"تعديل {LIVE}"))
    assert "شو بدك تغيّر بـ«Acme Funnels»" in res.text
    assert "/project" not in res.text and "<" not in res.text
    res = asyncio.run(P.cmd_project(_ctx("telegram"), f"change {LIVE}"))
    assert "What would you like to change" in res.text and "/project" not in res.text
