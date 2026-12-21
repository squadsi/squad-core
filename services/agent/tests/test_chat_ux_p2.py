"""test_chat_ux_p2 — CHAT-UX Phase P2 (CHAT-UX-PLAN.md §2.4/§2.5, §5 P2).

WhatsApp renderer for the same decision card + cross-channel decisions:

  * numbered text ("Reply *1* ✅ Approve · *2* ✏️ Change") per kind, English
    labels, localized lead-in; interactive spec for the official providers
  * numbered map lifecycle: newest card wins, cleared on use, 24h TTL, same
    channel only, stale card → the digit continues as before
  * typed words (approve / change / skip …) against the user's open cards on
    any channel; several → "Which one?" with numbers; spec waiting → left alone
  * WhatsApp button (action 'sqa:…') → the same ActionRouter click; never
    falls through to the spec flow
  * cross-channel: Slack card approved on WhatsApp (Slack copy closed); WA
    card approved on Slack (short WA follow-up); decided in the WA chat → the
    reply carries the line, no duplicate follow-up
  * default off → customers byte-for-byte unchanged
  * P1 follow-ups: typed /project role check = click check; no 📥 ack for
    captured text; hourly cleanup of expired ui_actions
"""
from __future__ import annotations

import pathlib
from datetime import datetime, timedelta, timezone

import pytest

from addons.slack import approver as slack_api
from addons.whatsapp import render as render_short
from chat import actions, cards, pending, repo, typed
from tests.test_chat_ux_p1 import FakeRepo, T, World, _card, _click, _fake_db, _run

_AGENT = pathlib.Path(__file__).resolve().parents[1]
PHONE = "+15550001"


class FakeRepo2(FakeRepo):
    def __init__(self):
        super().__init__()
        self.spec_waiting = False

    def open_for_user(self, tenant_id, user_id, limit=20):
        out = [dict(a) for a in self.actions.values() if a["tenant_id"] == tenant_id
               and a["actor_user_id"] == user_id and a["state"] == "open"
               and not a["is_expired"]]
        return list(reversed(out))[:limit]

    def ctx_set_numbered(self, tenant_id, user_id, m):
        self.ctx.setdefault((tenant_id, user_id), {})["numbered_map"] = m

    def ctx_clear_numbered(self, tenant_id, user_id, token=""):
        c = self.ctx.get((tenant_id, user_id)) or {}
        m = c.get("numbered_map")
        if m and (not token or m.get("token") == token):
            c["numbered_map"] = None

    def spec_waiting_for(self, tenant_id, phone):
        return self.spec_waiting


@pytest.fixture
def env2(monkeypatch):
    import shared
    from initiatives import flag, gates
    from initiatives import store as istore
    fr, w = FakeRepo2(), World()
    for name in ("create_action", "add_delivery", "get_action", "claim", "release",
                 "open_for_decision", "open_for_initiative", "supersede", "ctx_get",
                 "ctx_set_pending", "ctx_clear_pending", "ctx_touch", "user_in_tenant", "open_for_user", "ctx_set_numbered", "ctx_clear_numbered",
                 "spec_waiting_for"):
        monkeypatch.setattr(repo, name, getattr(fr, name))
    monkeypatch.setattr(istore, "get_user",
                        lambda uid, t: dict(w.users[uid]) if t == T and uid in w.users else None)
    monkeypatch.setattr(istore, "get_decision",
                        lambda t, did: w.decisions.get(int(did)) if t == T else None)
    monkeypatch.setattr(istore, "get", lambda t, iid: {"id": iid, "name": f"Proj {iid}"},
                        raising=False)
    monkeypatch.setattr(istore, "pending_charter", w.pending_charter)
    monkeypatch.setattr(gates, "pending_gate", w.pending_gate)
    monkeypatch.setattr(flag, "user_live", lambda t, u: t == T and u in w.live)
    monkeypatch.setattr(actions, "_run_handler", w.handler)
    monkeypatch.setattr(cards, "cards_enabled", lambda t: t == T)
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: t == T)

    async def _tok(tid):
        return "xoxb-test"

    async def _slack(token, method, *, params=None, body=None):
        w.slack_calls.append((method, body))
        return {"ok": True, "ts": "1.1", "channel": {"id": "D1"}}

    async def _wa(phone, message, channel="whatsapp", chat_id=None):
        w.sent.append((phone, message))
        return "wamid.x"
    monkeypatch.setattr(slack_api, "tenant_slack_token", _tok)
    monkeypatch.setattr(slack_api, "_slack", _slack)
    monkeypatch.setattr(shared, "wa_send", _wa)
    fr.users[(T, PHONE)] = {"id": "alex", "role": "owner", "name": "Alex"}
    fr.users[(T, "alex")] = {"id": "alex", "role": "owner", "name": "Alex"}
    pending._touch_cache.clear()
    pending._user_cache.clear()
    return fr, w


def _wa_card(fr, w, did, kind="plan", body="Plan for Billing v2\nGoal 1 …", lang="en"):
    aid = _card(fr, w, did, kind, body=body, lang=lang,
                deliveries=[{"channel": "whatsapp", "target": PHONE.lstrip("+"),
                             "numbered": True, "with_buttons": True}])
    c = cards.build(kind, body, iid="ini_x", did=did, lang=lang)
    fr.ctx_set_numbered(T, "alex", typed.card_map(aid, c, "whatsapp"))
    return aid


def _say(text, channel="whatsapp", action="", phone=PHONE, tenant=T):
    return _run(pending.maybe_consume(phone=phone, text=text, channel=channel, chat_id="c",
                                      tenant_id=tenant, action=action))


# ── renderer ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind,hint", [
    ("charter", "Reply *1* ✅ Approve · *2* ✏️ Change · *3* 🔄 Redraft sheet"),
    ("plan", "Reply *1* ✅ Approve · *2* ✏️ Edit · *3* ❓ Question"),
    ("checkin", "Reply *1* ✅ Go · *2* ✏️ Change"),
    ("milestone_done", "Reply *1* ✅ Done · *2* ✏️ Something missing"),
    ("spec_no_pr", "Reply *1* ⏭️ Skip · *2* ✏️ Change"),
    ("stale_decision", "Reply *1* ✅ Keep · *2* 🗑️ Retire · *3* ✏️ Change"),
    ("question", "Reply *1* ✏️ Answer"),
    ("consult", "Reply *1* 📝 Add a note"),
])
def test_numbered_text_per_kind(kind, hint):
    c = cards.build(kind, "Body", iid="ini_x", did=5, technical=False)
    out = render_short.text(c)
    labels = [x.strip() for x in hint[len("Reply "):].split(" · ")]
    for i, lab in enumerate(labels, start=1):      # 2026-11-02: one numbered line per option
        assert f"{i}. {lab.split(' ', 1)[1]} — " in out
    assert "Body" in out and out.endswith("Reply with the option's number.")


def test_numbered_text_arabic_lead_in_english_labels_and_footer():
    c = cards.build("plan", "الخطة جاهزة", iid="ini_x", did=5, lang="ar", technical=True)
    out = render_short.text(c)
    from chat import card_layout as cl
    p = cl.strip_bidi(out)
    assert "1. ✅ اعتمد — " in p and "2. ✏️ عدّل — " in p and "3. ❓ سؤال — " in p  # Arabic labels
    assert p.endswith("ردّ بـرقم الخيار.")
    # 2026-10-27 owner: no ids / typed commands in user-facing copy (was: footer)
    assert "decision #" not in out and "/project" not in out and "ini_x" not in out
    assert render_short.numbered_items(c) == {"1": "approve", "2": "change", "3": "ask"}


def test_interactive_spec_buttons_and_list():
    c = cards.build("stale_decision", "Old call", iid="ini_x", did=7, technical=False)
    spec = render_short.interactive(c, "AbCdEfGh1234")
    assert spec["type"] == "button"
    assert [b["id"] for b in spec["buttons"]] == ["sqa:AbCdEfGh1234:keep",
                                                  "sqa:AbCdEfGh1234:retire",
                                                  "sqa:AbCdEfGh1234:change"]
    assert all(len(b["title"]) <= 20 for b in spec["buttons"])
    c.actions = c.actions * 2
    assert render_short.interactive(c, "AbCdEfGh1234")["type"] == "list"


def test_pick_text():
    out = render_short.pick_text("en", [(1, "Plan: A"), (2, "Plan: B")])
    assert out.splitlines() == ["Which one do you mean?", "*1* Plan: A", "*2* Plan: B",
                                "Reply with the number."]


# ── outbound ────────────────────────────────────────────────────────────

def _deliver(monkeypatch, w, channel):
    from v2 import approver_delivery as ad
    seen = {}

    async def deliver(approver, **kw):
        seen.update(kw)
        return ad.Delivery(user_id="alex", name="Alex", channel=channel,
                           target="15550001" if channel == "whatsapp" else "U1",
                           dm_channel="D1" if channel == "slack" else "", ts="")
    monkeypatch.setattr(ad, "deliver", deliver)
    _run(actions.deliver_card(tenant_id=T, user=w.users["alex"], approver=object(), kind="plan",
                              body="Plan body", fallback="Reply /project…",
                              initiative_id="ini_x", decision_id=5, lang="en", technical=True))
    return seen




def test_deliver_card_flag_off_is_p1_behaviour(env2, monkeypatch):
    fr, w = env2
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: False)
    w.dec(5)
    seen = _deliver(monkeypatch, w, "whatsapp")
    assert "numbered_text" not in seen and "whatsapp_card" not in seen
    (a,) = fr.actions.values()
    assert a["deliveries_json"][0]["numbered"] is False
    assert not (fr.ctx.get((T, "alex")) or {}).get("numbered_map")


def test_deliver_slack_card_sets_no_map(env2, monkeypatch):
    fr, w = env2
    w.dec(5)
    _deliver(monkeypatch, w, "slack")
    assert not (fr.ctx.get((T, "alex")) or {}).get("numbered_map")






# ── numbered replies ────────────────────────────────────────────────────

def test_reply_1_approves_and_clears_the_map(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    reply = _say("1")
    assert reply.startswith("OK approve") and "Approved by Alex · WhatsApp" in reply
    assert w.decisions[5]["status"] == "active" and fr.actions[aid]["used_channel"] == "whatsapp"
    assert fr.ctx[(T, "alex")]["numbered_map"] is None
    assert w.sent == []                     # decided in this chat: no duplicate follow-up
    assert _say("1") is None                # map used → the digit is not ours any more


def test_reply_2_change_then_text(env2):
    fr, w = env2
    w.dec(5)
    _wa_card(fr, w, 5)
    assert "What should change" in _say("2")
    assert _say("split goal 2").startswith("OK change")
    assert w.decisions[5]["status"] == "rejected"


def test_newest_card_wins(env2):
    fr, w = env2
    w.dec(5, iid="ini_a")
    w.dec(6, iid="ini_b")
    _wa_card(fr, w, 5)
    second = _wa_card(fr, w, 6)
    _say("1")
    assert fr.actions[second]["state"] == "used" and w.decisions[5]["status"] == "proposed"


def test_digit_for_a_closed_card_falls_through(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    fr.actions[aid]["state"] = "superseded"
    assert _say("1") is None and fr.ctx[(T, "alex")]["numbered_map"] is None


def test_expired_map_and_other_channel_fall_through(env2):
    fr, w = env2
    w.dec(5)
    _wa_card(fr, w, 5)
    assert _say("1", channel="slack") is None           # map belongs to WhatsApp
    fr.ctx[(T, "alex")]["numbered_map"]["expires_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert _say("1") is None and fr.ctx[(T, "alex")]["numbered_map"] is None
    assert w.calls == []


def test_out_of_range_digit_gets_a_hint(env2):
    fr, w = env2
    w.dec(5)
    _wa_card(fr, w, 5)
    assert _say("7") == "Reply with a number from 1 to 3."
    assert w.calls == []


def test_pending_change_text_wins_over_digits(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    _click(aid, "change", channel="whatsapp")
    assert _say("3").startswith("OK change")              # "3" is the change text
    assert w.calls[-1][1] == "ini_x 3"


def test_flag_off_digits_and_words_untouched(env2, monkeypatch):
    fr, w = env2
    w.dec(5)
    _wa_card(fr, w, 5)
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: False)
    assert _say("1") is None and _say("approve") is None and w.calls == []


def test_customer_tenant_untouched(env2):
    fr, w = env2
    assert _say("1", tenant="tenant_customer") is None
    assert _say("approve", tenant="tenant_customer") is None
    assert fr.reads == 0 and not fr.ctx


# ── typed words, any channel ───────────────────────────────────────────





def test_slack_button_on_a_wa_card_sends_wa_followup(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    assert _click(aid, "approve").state == "done"
    assert [m for _, m in w.sent][0].startswith("✅ Approved by Alex · Slack")


def test_several_open_cards_ask_which_then_number_picks(env2):
    fr, w = env2
    w.dec(5, iid="ini_a")
    w.dec(6, iid="ini_b")
    a1 = _card(fr, w, 5, "plan", body="Plan A")
    a2 = _card(fr, w, 6, "plan", body="Plan B")
    out = _say("approve")
    assert out.startswith("Which one do you mean?") and "*1* Plan: Proj ini_b — Plan B" in out
    assert w.calls == []
    assert _say("2").startswith("OK approve")
    assert fr.actions[a1]["state"] == "used" and fr.actions[a2]["state"] == "open"


def test_word_without_matching_card_falls_through(env2):
    fr, w = env2
    w.dec(5, dtype="milestone_checkin")
    _card(fr, w, 5, "checkin")
    assert _say("skip") is None                          # no Skip on a check-in card
    assert _say("hello") is None
    assert _say("go").startswith("OK approve")          # ✅ Go = approve


def test_words_stay_with_a_waiting_spec(env2):
    fr, w = env2
    fr.spec_waiting = True
    w.dec(5)
    _card(fr, w, 5, "plan")
    assert _say("approve") is None and _say("موافق") is None and w.calls == []


def test_checkmark_alone_is_never_taken(env2):
    fr, w = env2
    w.dec(5)
    _card(fr, w, 5, "plan")
    assert _say("✅") is None


def test_arabic_words(env2):
    fr, w = env2
    w.dec(5)
    _card(fr, w, 5, "plan", lang="ar")
    assert "شو بدك تغيّر" in _say("تعديل")


def test_word_does_not_list_superseded_cards(env2):
    fr, w = env2
    w.dec(5)
    w.dec(4)                                             # the older gate is the waiting one
    _card(fr, w, 5, "plan")
    a4 = _card(fr, w, 4, "plan")
    assert _say("approve").startswith("OK approve") and fr.actions[a4]["state"] == "used"


def test_non_a_typing_approve_is_refused(env2):
    fr, w = env2
    w.dec(5, A="lead")
    fr.n += 0
    aid = fr.create_action(tenant_id=T, actor_user_id="alex", kind="plan", initiative_id="ini_x",
                           decision_id=5, subject={"body": "b", "lang": "en"},
                           options=cards.build("plan", "b").options())
    out = _say("approve")
    assert "can't be the decision-maker" in out and fr.actions[aid]["state"] == "open"


# ── WhatsApp interactive button ────────────────────────────────────────

def test_wa_button_reply_decides(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    out = _say("✅ Approve", action=f"sqa:{aid}:approve")
    assert out.startswith("OK approve") and w.decisions[5]["status"] == "active"
    assert fr.ctx[(T, "alex")]["numbered_map"] is None


@pytest.mark.parametrize("action", ["sqa:bad", "sqa:short:approve", "sqa:act000000099:approve"])
def test_wa_button_invalid_is_consumed_never_falls_through(env2, action):
    fr, w = env2
    out = _say("✅ Approve", action=action)
    assert out and w.calls == []


def test_wa_button_consumed_even_when_flags_off(env2, monkeypatch):
    fr, w = env2
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    assert "isn't valid" in _say("✅ Approve", action="sqa:act000000001:approve")


def test_wa_button_wrong_tenant(env2):
    fr, w = env2
    w.dec(5)
    aid = _wa_card(fr, w, 5)
    out = _say("✅ Approve", action=f"sqa:{aid}:approve", tenant="tenant_customer")
    assert out and w.calls == []


def test_parse_action():
    assert typed.parse_action("sqa:AbCdEfGh1234:approve") == ("AbCdEfGh1234", "approve")
    for bad in ("", "sqa:AbCd:approve", "x:AbCdEfGh1234:approve", "sqa:AbCdEfGh12-4:a",
                "sqa:AbCdEfGh1234:"):
        assert typed.parse_action(bad) == ("", "")


# ── closing / follow-ups ───────────────────────────────────────────────

def test_typed_sweep_sends_wa_followup_only_for_real_decisions(env2):
    fr, w = env2
    w.dec(5)
    _wa_card(fr, w, 5)
    w.decisions[5].update(status="active", decided_by="alex")
    _run(actions.sweep_initiative(T, "ini_x"))
    assert len(w.sent) == 1 and "Approved by Alex" in w.sent[0][1]


def test_superseded_card_sends_no_wa_followup(env2):
    fr, w = env2
    w.dec(5)
    w.dec(4)
    _wa_card(fr, w, 5)
    _run(actions.sweep_initiative(T, "ini_x"))
    assert w.sent == []


# ── ack / dedup / precedence (main.py) ─────────────────────────────────

def test_will_capture(env2):
    fr, w = env2
    assert pending.will_capture(phone=PHONE, text="approve", channel="whatsapp", tenant_id=T)
    assert pending.will_capture(phone=PHONE, text="x", channel="whatsapp", tenant_id="t2",
                                action="sqa:abc:approve")
    assert not pending.will_capture(phone=PHONE, text="build me a page", channel="whatsapp",
                                    tenant_id=T)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change", channel="whatsapp")
    assert pending.will_capture(phone=PHONE, text="build me a page", channel="whatsapp",
                                tenant_id=T)
    assert not pending.will_capture(phone=PHONE, text="/help", channel="whatsapp", tenant_id=T)
    assert not pending.will_capture(phone=PHONE, text="approve", channel="whatsapp",
                                    tenant_id="tenant_customer")


def test_main_wiring_source():
    src = (_AGENT / "main.py").read_text()
    h = src[src.index("async def handle_message("):]
    assert h.index("_bind_inbound_message(msg") < h.index("_is_dup(phone, text, msg.tenant_id, ")
    # 2026-10-29: a message with files gets the attachments receipt instead of the ack
    assert ("if not (_att_batch is not None or _should_skip_ack(text) or "
            "_chat_pending.captures(phone, text, channel, msg.tenant_id)):") in h
    d = src[src.index("def _is_dup("):]
    assert "_chat_pending.dedup_hint(phone, text, tenant_id, channel)" in d[:1500]
    co = (_AGENT / "v2" / "customer_outbound.py").read_text()
    b = co[co.index("def bind_inbound_message("):]
    assert "bind_action(getattr(msg, \"action\", None)" in b[:1200]
    v2 = src[src.index("async def _handle_v2_message("):]
    hook = v2.index("chat.pending import maybe_consume")
    assert hook < v2.index("maybe_handle_command")
    # numbered replies run before every legacy digit picker (e.g. /lang)
    if "pending_lang_choice" in v2:
        assert hook < v2.index("pending_lang_choice")


def test_is_dup_uses_the_card_hint_source():
    src = (_AGENT / "main.py").read_text()
    d = src[src.index("def _is_dup("):]
    assert d.startswith("def _is_dup(phone: str, text: str, tenant_id: str | None = None")
    assert "_is_approval = _card_short or _stripped in" in d[:1500]
    assert "(text + _card_sfx + extra).encode" in d[:2000]


def test_dedup_hint_and_bind(monkeypatch):
    import contextvars
    monkeypatch.setattr(pending, "short_dedup", lambda p, t, a, e: bool(a) or t == "1")

    def run():
        assert pending.dedup_hint("p", "hi") == (False, "")
        assert typed.bind_action("approve_plan") == ""
        assert typed.bind_action("sqa:AbCdEfGh1234:approve") == "sqa:AbCdEfGh1234:approve"
        return pending.dedup_hint("p", "✅ Approve")
    assert run.__name__ and contextvars.copy_context().run(run) == (
        True, "|sqa:AbCdEfGh1234:approve")
    assert typed.inbound_action.get() == ""                    # no leak out of the request


def test_short_dedup_only_for_flagged_tenants_and_tokens(monkeypatch):
    from security import v2_tenant_scope as vts
    looked = []

    def resolve(p, e=None, where=""):
        looked.append(p)
        return e or "tC"
    monkeypatch.setattr(vts, "resolve_inbound_tenant", resolve)
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: t == T)
    assert pending.short_dedup("p", "1", "", T)
    assert pending.short_dedup("p", "✅ Approve", "sqa:a:b", T)
    assert not pending.short_dedup("p", "1", "", "tC")
    looked.clear()
    assert not pending.short_dedup("p", "build me x", "", T)
    assert looked == []                                          # plain text: no lookup
    assert pending.captures("p", "x", "whatsapp", None, "sqa:a:b")
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    assert not pending.captures("p", "approve", "whatsapp", "tC", "")


# ── P1 follow-up: typed /project role check ────────────────────────────

def _cmd(monkeypatch, role, enabled):
    from commands.context import CommandContext
    from commands.handlers import project as P
    from initiatives import gates, store
    called = []
    monkeypatch.setattr(P, "_visible", lambda ctx: True)
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "role": role})
    monkeypatch.setattr(store, "pending_charter", lambda t, i: None)
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: {"id": 5,
                                                             "decision_type": "plan_approval"})
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d,
                                                             "decision_type": "open_question"})
    monkeypatch.setattr(cards, "cards_enabled", lambda t: enabled)
    monkeypatch.setattr(actions, "schedule_sweep", lambda t, i: None)

    async def fake(ctx, user, rest, lang):
        from commands.result import CommandResult
        called.append(rest)
        return CommandResult.ok("ok")
    for sub in ("approve", "answer"):
        monkeypatch.setitem(P._HANDLERS, sub, fake)
    outs = [_run(P.cmd_project(CommandContext(tenant_id=T, user_id="u"), t)).text
            for t in ("approve ini_x", "answer ini_x 5 yes")]
    return outs, called


def test_typed_approve_runs_the_click_role_check(monkeypatch):
    outs, called = _cmd(monkeypatch, "tech_support", True)
    assert all("can't be the decision-maker" in o for o in outs) and called == []


def test_typed_approve_allowed_role_and_tenants_without_cards(monkeypatch):
    outs, called = _cmd(monkeypatch, "owner", True)
    assert outs == ["ok", "ok"]
    outs, called = _cmd(monkeypatch, "tech_support", False)    # customers: unchanged
    assert outs == ["ok", "ok"]


# ── P1 follow-up: cleanup ──────────────────────────────────────────────

def test_repo_cleanup_sql(monkeypatch):
    cur = _fake_db(monkeypatch, [])
    out = repo.cleanup()
    sqls = [s for s, _ in cur.sql if not s.startswith("SET LOCAL")]
    assert "SET state = 'expired'" in sqls[0] and "expires_at < now()" in sqls[0]
    assert sqls[1].startswith("DELETE FROM ui_actions") and "state <> 'open'" in sqls[1]
    assert "LIMIT" in sqls[0] and "LIMIT" in sqls[1]
    assert "numbered_map" in sqls[2] and "pending_input" in sqls[2]
    assert set(out) == {"expired", "deleted", "ctx_cleared"}
    assert sum(1 for s, _ in cur.sql if "statement_timeout" in s) == 3


def test_repo_open_for_user_and_spec_waiting_sql(monkeypatch):
    cur = _fake_db(monkeypatch, [[{"id": "a", "options_json": "[]"}], {"x": 1}])
    assert repo.open_for_user(T, "alex")[0]["options_json"] == []
    sql, params = cur.sql[-1]
    assert "actor_user_id = %s" in sql and "state = 'open'" in sql and params[:2] == (T, "alex")
    assert repo.spec_waiting_for(T, PHONE) is True
    sql, params = cur.sql[-1]
    assert "v2_sessions" in sql and "tenant_id = %s" in sql and params == (T, PHONE)


def test_cleanup_cron_registered():
    src = (_AGENT / "job_queue" / "worker.py").read_text()
    ws = src[src.index("class WorkerSettings"):]
    assert "write_guard_invariant_monitor, cleanup_ui_actions]" in ws
    assert "_arq_cron(cleanup_ui_actions, minute={23}, run_at_startup=False, unique=True)" in ws
    assert "from chat.maintenance import cleanup_ui_actions" in src


def test_cleanup_cron_runs_repo_cleanup(monkeypatch):
    from chat import maintenance
    from job_queue import cron_lock
    monkeypatch.setattr(cron_lock, "try_acquire_cron_lock", lambda n, ttl_seconds=0: True)
    monkeypatch.setattr(repo, "cleanup", lambda: {"expired": 2, "deleted": 0, "ctx_cleared": 1})
    assert _run(maintenance.cleanup_ui_actions({})) == {"expired": 2, "deleted": 0, "ctx_cleared": 1}
    monkeypatch.setattr(cron_lock, "try_acquire_cron_lock", lambda n, ttl_seconds=0: False)
    assert _run(maintenance.cleanup_ui_actions({})) == {"skipped": "leader_lock"}
