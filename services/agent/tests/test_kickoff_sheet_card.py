"""test_kickoff_sheet_card — 2026-10-26: the project sheet shown INSIDE the
kickoff chat (the A is the requester) is a decision card — ✅ Approve ·
✏️ Change · 🔁/🧱 kind · 🔄 Redraft — on Slack (DM) / Telegram, numbered
options on WhatsApp; same ui_actions model, click re-authorization,
idempotency and typed handler as every other gate; superseded versions'
buttons close; typed 'approve' keeps working; cards off → today's text."""
from __future__ import annotations

import pytest

from addons.slack import approver as slack_api
from chat import actions, cards, repo
from initiatives import kickoff
from tests.test_chat_ux_p1 import T, _run, _updates, cards_on, env  # noqa: F401
from tests.test_projects_kickoff_flow import _run_to_charter, _say
from tests.test_projects_kickoff_flow import env as kenv  # noqa: F401

SHEET = "📄 Project sheet — version 3\nScope: Tamara checkout"


@pytest.fixture
def here(env, cards_on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(actions, "_project_kind", lambda t, k, i: "continuation")
    return env


def _present(did, *, channel="slack", chat_id="D1", body=SHEET, phone="alex"):
    return _run(actions.present_here(
        tenant_id=T, user={"id": "alex", "name": "Alex"}, kind="charter", body=body,
        initiative_id="ini_x", decision_id=did, lang="en", technical=True, channel=channel,
        chat_id=chat_id, phone=phone))


def _posts(w):
    return [b for m, b in w.slack_calls if m == "chat.postMessage"]


def _buttons(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def _aid(fr, did):
    return [a for a in fr.actions.values() if a["decision_id"] == did][-1]["id"]


def test_slack_dm_sheet_is_a_decision_card(here):
    fr, w = here
    w.dec(5, dtype="charter_approval")
    assert _present(5) is True
    p = _posts(w)[-1]
    assert p["channel"] == "D1" and "Project sheet" in p["text"]
    assert _buttons(p["blocks"]) == ["sqa_approve", "sqa_change", "sqa_kind", "sqa_redraft"]
    a = fr.actions[_aid(fr, 5)]
    assert a["kind"] == "charter" and a["state"] == "open" and a["initiative_id"] == "ini_x"
    assert a["deliveries_json"][0]["channel"] == "slack" and a["deliveries_json"][0]["ts"]
    assert a["subject_json"]["footer"] == ""     # 2026-10-27: no typed command / id


def test_approve_button_runs_the_typed_approve_and_is_idempotent(here):
    fr, w = here
    w.dec(5, dtype="charter_approval")
    _present(5)
    aid = _aid(fr, 5)
    res = _run(actions.click(tenant_id=T, user_id="alex", action_id=aid, key="approve",
                             channel="slack", chat_id="D1"))
    assert res.ok and res.state == "done"
    assert w.calls == [("approve", "ini_x", "slack", "alex")]        # = /project approve
    assert w.decisions[5]["status"] == "active"
    assert not any(b["type"] == "actions" for b in _updates(w)[-1]["blocks"])   # closed
    again = _run(actions.click(tenant_id=T, user_id="alex", action_id=aid, key="approve",
                               channel="slack", chat_id="D1"))
    assert again.state == "already" and len(w.calls) == 1


def test_non_a_click_is_refused(here):
    fr, w = here
    w.dec(5, dtype="charter_approval", A="alex")
    _present(5)
    res = _run(actions.click(tenant_id=T, user_id="view", action_id=_aid(fr, 5), key="approve",
                             channel="slack", chat_id="D1"))
    assert not res.ok and w.calls == [] and w.decisions[5]["status"] == "proposed"


def test_change_button_waits_for_the_next_message(here):
    fr, w = here
    w.dec(5, dtype="charter_approval")
    _present(5)
    res = _run(actions.click(tenant_id=T, user_id="alex", action_id=_aid(fr, 5), key="change",
                             channel="slack", chat_id="D1"))
    assert res.state == "pending_text"
    assert fr.ctx[(T, "alex")]["pending_input"]["key"] == "change"


def test_new_version_closes_the_superseded_card(here):
    fr, w = here
    w.dec(5, dtype="charter_approval")
    _present(5)
    old = _aid(fr, 5)
    w.dec(6, dtype="charter_approval")          # v4 proposed (v3 no longer the pending one)
    _present(6)
    assert fr.actions[old]["state"] != "open"
    assert any("out of date" in str(u["blocks"]) for u in _updates(w))
    res = _run(actions.click(tenant_id=T, user_id="alex", action_id=old, key="approve",
                             channel="slack", chat_id="D1"))
    assert not res.ok and w.calls == []
    assert fr.actions[_aid(fr, 6)]["state"] == "open"


def test_shared_slack_channel_and_cards_off_fall_back_to_text(env, monkeypatch):  # noqa: F811
    fr, w = env
    w.dec(5, dtype="charter_approval")
    monkeypatch.setattr(actions, "_project_kind", lambda t, k, i: "")
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    assert _present(5) is False
    monkeypatch.setattr(cards, "cards_enabled", lambda t: True)
    assert _present(5, chat_id="C123") is False                    # never in a shared channel
    assert not fr.actions and not _posts(w)


def test_slack_post_failure_expires_the_row(here, monkeypatch):
    fr, w = here
    from v2 import approver_delivery as ad

    async def _bad(token, method, *, params=None, body=None):
        return {"ok": False, "error": "channel_not_found"}
    monkeypatch.setattr(slack_api, "_slack", _bad)
    w.dec(5, dtype="charter_approval")
    assert _present(5) is False
    assert fr.actions[_aid(fr, 5)]["state"] == "expired"




def test_whatsapp_without_numbered_flag_keeps_text(here, monkeypatch):
    fr, w = here
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: False)
    w.dec(5, dtype="charter_approval")
    assert _present(5, channel="whatsapp", chat_id="+1555", phone="+1555") is False
    assert not fr.actions




# ── the kickoff chat ────────────────────────────────────────────────────

def _spy(monkeypatch, ok=True):
    calls, offers = [], []

    async def fake_present(**kw):
        calls.append(kw)
        return ok

    async def fake_offer(*a, **k):
        offers.append(a)
    monkeypatch.setattr(actions, "present_here", fake_present)
    monkeypatch.setattr(kickoff, "_offer_kind_switch", fake_offer)
    return calls, offers


def test_kickoff_sheet_goes_out_as_the_card(kenv, monkeypatch):  # noqa: F811
    calls, offers = _spy(monkeypatch)
    _run_to_charter(kenv)
    fs = kenv["fs"]
    pend = fs.pending_charter(T, "ini_1")
    assert calls and calls[-1]["kind"] == "charter"
    assert calls[-1]["decision_id"] == pend["id"] and calls[-1]["channel"] == "whatsapp"
    assert "Project sheet — version 1" in calls[-1]["body"] and "approve" in calls[-1]["body"]
    assert not any("Project sheet — version 1" in m for m in kenv["out"])   # not sent twice
    assert not offers                                                     # card has 🔁/🔄
    hist = fs.ini["charter_json"]["kickoff"]["turns"]
    assert any("Project sheet — version 1" in (h.get("text") or "") for h in hist)
    assert "Approved" in _say(kenv, "approve")                    # typed approve still works
    assert fs.decisions[pend["id"]]["status"] == "active"


def test_kickoff_falls_back_to_text_when_no_card(kenv, monkeypatch):  # noqa: F811
    calls, offers = _spy(monkeypatch, ok=False)
    _run_to_charter(kenv)
    assert calls and "Project sheet — version 1" in kenv["out"][-1]
    assert "Reply 'approve'" in kenv["out"][-1] and offers


def test_other_a_gets_the_dm_card_not_the_chat_card(kenv, monkeypatch):  # noqa: F811
    calls, offers = _spy(monkeypatch)
    kenv["fs"].a_user = "u2"
    _run_to_charter(kenv)
    assert not calls and not offers
    assert "sent it to Sara" in kenv["out"][-1]
