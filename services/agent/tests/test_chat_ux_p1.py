"""test_chat_ux_p1 — CHAT-UX Phase P1 (CHAT-UX-PLAN.md §2.4/§2.5, §5 P1).

One decision-card model (ui_actions) + Slack renderer on every Projects gate:
charter, plan, milestone check-in, milestone done, spec without a PR, stale
decision, escalated / open question, consult (C note).

  * Block Kit snapshot per kind (English labels for English users — Arabic
    users get Arabic ones, tests/test_ar_button_labels.py; unique action_id per row,
    value '<id>:<key>', escaped body, typed footer for technical roles only)
  * every button runs the SAME handler as the typed command
  * ✏️ Change → the next plain message (any channel) is the change;
    cancel / a /command / expiry clear it
  * re-authorization at click time: non-A, escalated A, role cap (R8.9),
    wrong tenant, Projects not live, unknown Slack user
  * idempotency: double click, concurrent clicks, decided elsewhere, expired,
    superseded gate, domain refusal releases the claim
  * cross-channel closure: every copy closed once decided (incl. typed path)
  * the Slack HTTP and Socket Mode paths route the same payload to the one
    shared handler
  * delivery: last-used channel first, Slack gets blocks, others text;
    cards only where enabled (customers in Projects shadow: unchanged)
"""
from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

from addons.slack import render as render_slack
from chat import actions, cards, pending, repo

_AGENT = pathlib.Path(__file__).resolve().parents[1]
T, T2 = "tenant_int", "tenant_other"


def _run(coro):
    return asyncio.run(coro)


# ── fakes ────────────────────────────────────────────────────────────────

class FakeRepo:
    def __init__(self):
        self.actions: dict = {}
        self.ctx: dict = {}
        self.users: dict = {}        # (tenant, ref) -> user row
        self.slack: dict = {}        # (team, slack uid, tenant) -> user id
        self.n = 0
        self.reads = 0

    def create_action(self, *, tenant_id, actor_user_id, kind, initiative_id, decision_id,
                      subject, options):
        self.n += 1
        aid = f"act{self.n:09d}"
        self.actions[aid] = {"id": aid, "tenant_id": tenant_id, "actor_user_id": actor_user_id,
                             "kind": kind, "initiative_id": initiative_id,
                             "decision_id": decision_id, "subject_json": subject,
                             "options_json": options, "state": "open", "used_by": None,
                             "used_option": None, "used_channel": None, "deliveries_json": [],
                             "is_expired": False}
        return aid

    def add_delivery(self, aid, d):
        self.actions[aid]["deliveries_json"].append(d)

    def get_action(self, aid):
        self.reads += 1
        a = self.actions.get(aid)
        return json.loads(json.dumps(a)) if a else None

    def claim(self, aid, *, user_id, option, channel):
        a = self.actions.get(aid)
        if not a or a["state"] != "open" or a["is_expired"]:
            return None
        if a["kind"] != "consult" and any(
                x["state"] == "used" for x in self.actions.values()
                if x["decision_id"] == a["decision_id"] and x["kind"] != "consult"):
            return None                       # decision-level exclusivity (FOR UPDATE)
        a.update(state="used", used_by=user_id, used_option=option, used_channel=channel)
        return json.loads(json.dumps(a))

    def release(self, aid, *, user_id):
        a = self.actions.get(aid)
        if a and a["state"] == "used" and a["used_by"] == user_id:
            a.update(state="open", used_by=None, used_option=None, used_channel=None)

    def open_for_decision(self, tenant_id, did):
        return [json.loads(json.dumps(a)) for a in self.actions.values()
                if a["tenant_id"] == tenant_id and a["decision_id"] == did
                and a["state"] == "open"]

    def open_for_initiative(self, tenant_id, iid):
        return [json.loads(json.dumps(a)) for a in self.actions.values()
                if a["tenant_id"] == tenant_id and a["initiative_id"] == iid
                and a["state"] == "open"]

    def supersede(self, aid, state="superseded"):
        a = self.actions.get(aid)
        if a and a["state"] == "open":
            a["state"] = state
            return True
        return False

    def ctx_get(self, tenant_id, user_id):
        return self.ctx.get((tenant_id, user_id))

    def ctx_set_pending(self, tenant_id, user_id, p):
        self.ctx.setdefault((tenant_id, user_id), {})["pending_input"] = p

    def ctx_clear_pending(self, tenant_id, user_id, action_id=""):
        c = self.ctx.get((tenant_id, user_id)) or {}
        p = c.get("pending_input")
        if p and (not action_id or p.get("action_id") == action_id):
            c["pending_input"] = None

    def ctx_touch(self, tenant_id, user_id, *, channel="", chat="", project_id="", lang=""):
        c = self.ctx.setdefault((tenant_id, user_id), {})
        if channel:
            c["last_channel"] = channel
        if project_id:
            c["current_project_id"] = project_id

    def user_in_tenant(self, tenant_id, ref, *, phones=()):
        for r in (ref, *phones):
            if (tenant_id, r) in self.users:
                return self.users[(tenant_id, r)]
        return None

    def slack_user(self, team, slack_uid, tenant_id):
        return self.slack.get((team, slack_uid, tenant_id), "")


class World:
    """Decisions + users + the 'typed handler' the buttons must call."""

    def __init__(self):
        self.users = {"alex": {"id": "alex", "name": "Alex", "role": "owner"},
                      "lead": {"id": "lead", "name": "Lina", "role": "super_admin"},
                      "c1": {"id": "c1", "name": "Carl", "role": "feature_enabler"},
                      "view": {"id": "view", "name": "Vic", "role": "tech_support"}}
        self.decisions: dict = {}
        self.calls: list = []
        self.live = {"alex", "lead", "c1", "view"}
        self.slack_calls: list = []
        self.sent: list = []
        self.refuse_next = ""

    def dec(self, did, *, dtype="plan_approval", A="alex", C=(), source="", subject_kind="",
            iid="ini_x", status="proposed", escalations=()):
        self.decisions[did] = {"id": did, "decision_type": dtype, "status": status,
                               "initiative_id": iid, "source": source,
                               "subject_kind": subject_kind, "decided_by": None,
                               "title": f"t{did}",
                               "raci_snapshot": {"A": A, "C": list(C),
                                                 "escalations": [{"to": e} for e in escalations]}}
        return self.decisions[did]

    def pending_gate(self, tenant_id, iid):
        ds = [d for d in self.decisions.values() if d["initiative_id"] == iid
              and d["status"] == "proposed"
              and d["decision_type"] in ("plan_approval", "milestone_checkin", "milestone_done")]
        return min(ds, key=lambda d: d["id"]) if ds else None

    def pending_charter(self, tenant_id, iid):
        ds = [d for d in self.decisions.values() if d["initiative_id"] == iid
              and d["status"] == "proposed" and d["decision_type"] == "charter_approval"]
        return max(ds, key=lambda d: d["id"]) if ds else None

    async def handler(self, ctx, user, verb, rest, lang):
        from commands.result import CommandResult
        from initiatives import store
        await asyncio.sleep(0)
        self.calls.append((verb, rest, ctx.channel, user["id"]))
        if self.refuse_next:
            e, self.refuse_next = self.refuse_next, ""
            raise store.StoreError(e)
        parts = rest.split(" ", 2)
        if verb == "comment":
            return CommandResult.ok("📝 noted")
        if verb == "answer":
            d = self.decisions[int(parts[1])]
        elif verb == "approve":
            d = self.pending_charter("", parts[0]) or self.pending_gate("", parts[0])
        else:
            d = self.pending_charter("", parts[0]) or self.pending_gate("", parts[0])
        if d is None:
            return CommandResult.ok("Nothing is waiting for approval on this project.")
        if d["status"] != "proposed":
            raise store.StoreError(f"already {d['status']}")
        if not store.may_decide(d, user["id"]):
            raise store.StoreError("not_accountable")
        if verb == "change" and d["decision_type"] == "charter_approval":
            return CommandResult.ok("✏️ Noted — preparing the next version…")
        d["status"] = "rejected" if verb == "change" else "active"
        d["decided_by"] = user["id"]
        return CommandResult.ok(f"OK {verb}")


@pytest.fixture
def env(monkeypatch):
    from initiatives import flag, gates
    from initiatives import store as istore
    fr, w = FakeRepo(), World()
    for name in ("create_action", "add_delivery", "get_action", "claim", "release",
                 "open_for_decision", "open_for_initiative", "supersede", "ctx_get",
                 "ctx_set_pending", "ctx_clear_pending", "ctx_touch", "user_in_tenant"):
        monkeypatch.setattr(repo, name, getattr(fr, name))
    monkeypatch.setattr(istore, "get_user",
                        lambda uid, t: dict(w.users[uid]) if t == T and uid in w.users else None)
    monkeypatch.setattr(istore, "get_decision",
                        lambda t, did: w.decisions.get(int(did)) if t == T else None)
    monkeypatch.setattr(istore, "pending_charter", w.pending_charter)
    monkeypatch.setattr(gates, "pending_gate", w.pending_gate)
    monkeypatch.setattr(flag, "user_live", lambda t, u: t == T and u in w.live)
    monkeypatch.setattr(actions, "_run_handler", w.handler)

    async def _tok(tid):
        return "xoxb-test"

    async def _slack(token, method, *, params=None, body=None):
        w.slack_calls.append((method, body))
        return {"ok": True, "ts": "1.1", "channel": {"id": "D1"}}
    # the Slack copy is rendered by the Slack add-on adapter (addons/slack)
    import channels.registry as _creg
    from addons.slack import approver as slack_api
    from addons.slack.adapter import SlackAdapter
    monkeypatch.setattr(slack_api, "tenant_slack_token", _tok)
    monkeypatch.setattr(slack_api, "_slack", _slack)
    monkeypatch.setattr(slack_api, "tenant_has_slack", lambda tid: True)
    monkeypatch.setattr(_creg, "_ADAPTERS", {})
    monkeypatch.setattr(_creg, "_LOADED", False)
    monkeypatch.setenv("SQ_CHANNELS", "web,slack")
    _creg.register(SlackAdapter())
    from addons.telegram.adapter import TelegramAdapter  # capability profiles (labels, digits)
    from addons.whatsapp.adapter import WhatsAppAdapter
    _creg.register(WhatsAppAdapter())
    _creg.register(TelegramAdapter())
    return fr, w


def _card(fr, w, did, kind, *, user="alex", body="Body text", lang="en", deliveries=None):
    d = w.decisions[did]
    c = cards.build(kind, body, iid=d["initiative_id"], did=did, lang=lang)
    aid = fr.create_action(tenant_id=T, actor_user_id=user, kind=kind,
                           initiative_id=d["initiative_id"], decision_id=did,
                           subject={"body": body, "lang": lang, "footer": c.footer},
                           options=c.options())
    for dl in deliveries if deliveries is not None else [{"channel": "slack", "chat_id": "D1",
                                                           "ts": f"{did}.0"}]:
        fr.add_delivery(aid, dl)
    return aid


def _click(aid, key, user="alex", tenant=T, channel="slack"):
    return _run(actions.click(tenant_id=tenant, user_id=user, action_id=aid, key=key,
                              channel=channel, chat_id="D1"))


def _updates(w):
    return [b for m, b in w.slack_calls if m == "chat.update"]


# ── model / renderer ────────────────────────────────────────────────────

@pytest.mark.parametrize("kind,labels", [
    ("charter", ["✅ Approve", "✏️ Change", "🔄 Redraft sheet"]),
    ("plan", ["✅ Approve", "✏️ Edit", "❓ Question"]),   # 2026-10-27 owner: ✅ اعتمد / ✏️ عدّل / ❓ سؤال
    ("checkin", ["✅ Go", "✏️ Change"]),
    ("milestone_done", ["✅ Done", "✏️ Something missing"]),
    ("spec_no_pr", ["⏭️ Skip", "✏️ Change"]),
    ("stale_decision", ["✅ Keep", "🗑️ Retire", "✏️ Change"]),
    ("question", ["✏️ Answer"]),
    ("consult", ["📝 Add a note"]),
])
def test_block_kit_snapshot_per_kind(kind, labels):
    c = cards.build(kind, "Project 'X' <b> & co", iid="ini_x", did=7, lang="ar")
    bl = render_slack.blocks(c, "AbCdEf123456")
    # 2026-11-02: the shared card layout (chat/card_layout.py) — escaped, never raw HTML
    assert bl[0]["type"] == "section" and bl[0]["text"]["type"] == "mrkdwn"
    assert "Project 'X' &lt;b&gt; &amp; co" in bl[0]["text"]["text"]
    assert "<b>" not in bl[0]["text"]["text"] and "اختياراتك:" in bl[0]["text"]["text"]
    act = bl[1]
    assert act["type"] == "actions" and act["block_id"] == "sqa:AbCdEf123456"
    ids = [e["action_id"] for e in act["elements"]]
    assert len(ids) == len(set(ids))                       # Slack rejects duplicates
    # 2026-10-26 (owner): labels follow the user's language (was: English even for ar)
    assert [e["text"]["text"] for e in act["elements"]] == [cards.localize_label(x, "ar")
                                                            for x in labels]
    assert all(x != cards.localize_label(x, "ar") for x in labels)
    for e in act["elements"]:
        key = e["action_id"][len("sqa_"):]
        assert e["value"] == f"AbCdEf123456:{key}"
        assert render_slack.parse_value(e["value"]) == ("AbCdEf123456", key)
        assert len(f"sqa:AbCdEf123456:{key}".encode()) <= 64       # Telegram callback_data
        assert len(e["text"]["text"]) <= 20 + 2                    # WA title budget (P2)
    # 2026-10-27 owner: no ids / typed commands in user-facing copy — no footer
    assert bl[-1]["type"] == "actions"
    assert "decision #" not in json.dumps(bl) and "/project" not in json.dumps(bl)


def test_plain_audience_gets_no_typed_footer():
    c = cards.build("plan", "b", iid="ini_x", did=7, technical=False)
    assert c.footer == ""
    assert [b["type"] for b in render_slack.blocks(c, "AbCdEf123456")] == ["section", "actions"]


def test_long_body_is_split_into_sections():
    body = ("line " * 50 + "\n") * 40
    bl = render_slack.body_blocks(body)
    assert len(bl) > 1 and all(len(b["text"]["text"]) <= 2900 for b in bl)


@pytest.mark.parametrize("value", ["", "x", "short:approve", "AbCdEf123456:", "Ab$dEf123456:go",
                                   "AbCdEf123456:ap prove"])
def test_parse_value_rejects_malformed(value):
    assert render_slack.parse_value(value) == ("", "")


@pytest.mark.parametrize("dec,role,kind", [
    ({"decision_type": "charter_approval"}, "A", "charter"),
    ({"decision_type": "plan_approval"}, "A", "plan"),
    ({"decision_type": "milestone_checkin"}, "A", "checkin"),
    ({"decision_type": "milestone_done"}, "A", "milestone_done"),
    ({"decision_type": "open_question", "source": "question:squad",
      "subject_kind": "epic_spec"}, "A", "spec_no_pr"),
    ({"decision_type": "open_question", "source": "question:squad",
      "subject_kind": "decision_stale"}, "A", "stale_decision"),
    ({"decision_type": "open_question", "source": "question:u1"}, "A", "question"),
    ({"decision_type": "plan_approval"}, "C", "consult"),
    ({"decision_type": "charter_item"}, "A", ""),
])
def test_decision_kind(dec, role, kind):
    assert cards.decision_kind(dec, role) == kind


@pytest.mark.parametrize("kind,key,text,cmd", [
    ("charter", "approve", "", ("approve", "ini_x")),
    ("charter", "change", "shorter", ("change", "ini_x shorter")),
    ("plan", "approve", "", ("approve", "ini_x")),
    ("plan", "change", "split it", ("change", "ini_x split it")),
    ("checkin", "approve", "", ("approve", "ini_x")),
    ("milestone_done", "change", "login broken", ("change", "ini_x login broken")),
    ("spec_no_pr", "skip", "", ("answer", "ini_x 9 skip")),
    ("spec_no_pr", "change", "use v2 API", ("answer", "ini_x 9 use v2 API")),
    ("stale_decision", "keep", "", ("answer", "ini_x 9 keep")),
    ("stale_decision", "retire", "", ("answer", "ini_x 9 retire")),
    ("question", "answer", "yes, EU only", ("answer", "ini_x 9 yes, EU only")),
    ("consult", "note", "mind GDPR", ("comment", "ini_x mind GDPR")),
])
def test_buttons_map_to_the_typed_commands(kind, key, text, cmd):
    assert actions.command_for(kind, key, "ini_x", 9, text) == cmd
    from commands.handlers import project as P
    assert cmd[0] in P._HANDLERS                      # same handler as the typed command


def test_skip_and_retire_answers_are_understood_by_the_domain():
    from initiatives import execution, memory
    assert execution.skip_answer("skip")
    assert memory.answer_retires("retire") and not memory.answer_retires("keep")


# ── click → each gate advances ──────────────────────────────────────────

@pytest.mark.parametrize("dtype,kind,status", [
    ("charter_approval", "charter", "active"), ("plan_approval", "plan", "active"),
    ("milestone_checkin", "checkin", "active"), ("milestone_done", "milestone_done", "active"),
])
def test_approve_each_gate(env, dtype, kind, status):
    fr, w = env
    w.dec(5, dtype=dtype)
    aid = _card(fr, w, 5, kind)
    res = _click(aid, "approve")
    assert res.ok and res.state == "done" and res.reply == "OK approve"
    assert w.calls == [("approve", "ini_x", "slack", "alex")]
    assert w.decisions[5]["status"] == status
    a = fr.actions[aid]
    assert (a["state"], a["used_by"], a["used_option"], a["used_channel"]) == \
        ("used", "alex", "approve", "slack")
    up = _updates(w)
    # 2026-10-26: first the in-place "⏳ Alex pressed … — working on it…" (buttons
    # gone at once), then the outcome line
    assert len(up) == 2 and {u["ts"] for u in up} == {"5.0"}
    assert any("⏳ Alex pressed" in b["elements"][0]["text"] for b in up[0]["blocks"]
               if b["type"] == "context")
    assert not any(b["type"] == "actions" for b in up[0]["blocks"])
    assert up[1]["blocks"][-1]["type"] == "context"
    assert "by Alex" in up[1]["blocks"][-1]["elements"][0]["text"]
    assert not any(b["type"] == "actions" for b in up[1]["blocks"])     # buttons gone


def test_spec_without_pr_skip(env):
    fr, w = env
    w.dec(9, dtype="open_question", source="question:squad", subject_kind="epic_spec")
    aid = _card(fr, w, 9, "spec_no_pr")
    res = _click(aid, "skip")
    assert res.state == "done" and w.calls == [("answer", "ini_x 9 skip", "slack", "alex")]


@pytest.mark.parametrize("key", ["keep", "retire"])
def test_stale_decision_keep_retire(env, key):
    fr, w = env
    w.dec(9, dtype="open_question", source="question:squad", subject_kind="decision_stale")
    aid = _card(fr, w, 9, "stale_decision")
    assert _click(aid, key).state == "done"
    assert w.calls == [("answer", f"ini_x 9 {key}", "slack", "alex")]


# ── Change → next message (any channel) ─────────────────────────────────

def _wa_user(fr, uid="alex", phone="+15550001"):
    fr.users[(T, phone)] = {"id": uid, "role": "owner", "name": "Alex"}
    fr.users[(T, uid)] = {"id": uid, "role": "owner", "name": "Alex"}


def _consume(text, phone="+15550001", channel="whatsapp", tenant=T):
    return _run(pending.maybe_consume(phone=phone, text=text, channel=channel, chat_id="c",
                                      tenant_id=tenant))


@pytest.fixture
def cards_on(monkeypatch):
    monkeypatch.setattr(cards, "cards_enabled", lambda t: t == T)
    pending._touch_cache.clear()
    pending._user_cache.clear()


def test_question_answer_via_slack_text(env, cards_on):
    fr, w = env
    fr.users[(T, "alex")] = {"id": "alex", "role": "owner", "name": "Alex"}
    w.dec(9, dtype="open_question", source="question:u1")
    aid = _card(fr, w, 9, "question")
    assert _click(aid, "answer").state == "pending_text"
    assert _consume("EU only", phone="alex", channel="slack") == "OK answer"
    assert w.calls == [("answer", "ini_x 9 EU only", "slack", "alex")]


def test_charter_change_counts_as_done(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(4, dtype="charter_approval")
    aid = _card(fr, w, 4, "charter")
    _click(aid, "change")
    assert _consume("add an admin page").startswith("✏️ Noted")
    assert fr.actions[aid]["state"] == "used"


def test_consult_note_needs_c_and_keeps_the_decision_open(env, cards_on):
    fr, w = env
    fr.users[(T, "c1")] = {"id": "c1", "role": "developer", "name": "Carl"}
    fr.users[(T, "lead")] = {"id": "lead", "role": "admin", "name": "Lina"}
    w.dec(5, dtype="plan_approval", C=("c1",))
    aid = _card(fr, w, 5, "consult", user="c1")
    assert _click(aid, "note", user="lead").state == "refused"     # not C, not A
    assert _click(aid, "note", user="c1").state == "pending_text"
    assert _consume("mind GDPR", phone="c1", channel="slack") == "📝 noted"
    assert w.calls == [("comment", "ini_x mind GDPR", "slack", "c1")]
    assert w.decisions[5]["status"] == "proposed" and fr.actions[aid]["state"] == "used"


def test_cancel_clears_pending(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change")
    r = _consume("cancel")
    assert "cancelled" in r and fr.ctx[(T, "alex")]["pending_input"] is None
    assert w.calls == [] and fr.actions[aid]["state"] == "open"
    assert _click(aid, "approve").state == "done"                # buttons still work


def test_command_clears_pending_and_runs_normally(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change")
    assert _consume("/project list") is None
    assert fr.ctx[(T, "alex")]["pending_input"] is None and w.calls == []


def test_expired_pending_is_dropped(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change")
    old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    fr.ctx[(T, "alex")]["pending_input"]["expires_at"] = old
    assert _consume("make it bigger") is None and w.calls == []


def test_pending_text_after_decided_elsewhere_is_not_applied(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change")
    w.decisions[5].update(status="active", decided_by="alex")     # typed /project approve
    r = _consume("bigger")
    assert "not applied" in r and w.calls == []


def test_pending_hook_is_inert_without_cards(env, monkeypatch):
    fr, w = env
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    calls = []
    monkeypatch.setattr(repo, "user_in_tenant", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(repo, "ctx_get", lambda *a, **k: calls.append(a))
    assert _consume("anything") is None and calls == []


def test_pending_never_crosses_tenants(env, cards_on):
    fr, w = env
    _wa_user(fr)
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    _click(aid, "change")
    assert _consume("bigger", tenant=T2) is None                    # same phone, other tenant
    assert fr.ctx[(T, "alex")]["pending_input"]["action_id"] == aid


# ── authorization at click time ─────────────────────────────────────────

def test_non_a_is_refused_and_nothing_changes(env):
    fr, w = env
    w.dec(5, A="alex")
    aid = _card(fr, w, 5, "plan")
    res = _click(aid, "approve", user="lead")
    assert res.state == "refused" and res.ephemeral
    assert w.calls == [] and fr.actions[aid]["state"] == "open"


def test_escalated_a_may_decide(env):
    fr, w = env
    w.dec(5, A="c1", escalations=("lead",))
    aid = _card(fr, w, 5, "plan", user="lead")
    assert _click(aid, "approve", user="lead").state == "done"


def test_role_cap_never_above_global_role(env):
    fr, w = env
    w.dec(5, A="view")              # snapshot says A, but tech_support may never be A (R8.9)
    aid = _card(fr, w, 5, "plan", user="view")
    assert _click(aid, "approve", user="view").state == "refused" and w.calls == []


def test_projects_not_live_for_clicker(env):
    fr, w = env
    w.live.discard("alex")
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    assert _click(aid, "approve").state == "refused"


def test_wrong_tenant_looks_invalid(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    res = _click(aid, "approve", tenant=T2)
    assert res.state == "invalid" and fr.actions[aid]["state"] == "open"


def test_unknown_option_and_unknown_user(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    assert _click(aid, "retire").state == "invalid"
    assert _click(aid, "approve", user="").state == "refused"
    assert _click("nosuchaction1", "approve").state == "invalid"


# ── idempotency / stale ─────────────────────────────────────────────────

def test_double_click_second_says_already_decided(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    assert _click(aid, "approve").state == "done"
    res = _click(aid, "approve")
    assert res.state == "already" and "Already decided" in res.reply and "Alex" in res.reply
    assert len(w.calls) == 1


def test_concurrent_clicks_decide_once(env):
    fr, w = env
    w.dec(5)
    a1 = _card(fr, w, 5, "plan")
    a2 = _card(fr, w, 5, "plan", deliveries=[{"channel": "slack", "chat_id": "D2", "ts": "9.9"}])

    async def both():
        return await asyncio.gather(
            actions.click(tenant_id=T, user_id="alex", action_id=a1, key="approve",
                          channel="slack"),
            actions.click(tenant_id=T, user_id="alex", action_id=a1, key="approve",
                          channel="slack"),
            actions.click(tenant_id=T, user_id="alex", action_id=a2, key="approve",
                          channel="slack"))
    rs = _run(both())
    assert sorted(r.state for r in rs).count("done") == 1
    assert len([c for c in w.calls if c[0] == "approve"]) == 1
    assert w.decisions[5]["status"] == "active"


def test_every_copy_closed_on_every_channel(env):
    fr, w = env
    w.dec(5, A="c1", escalations=("alex",))
    first = _card(fr, w, 5, "plan", user="c1",
                  deliveries=[{"channel": "slack", "chat_id": "D9", "ts": "1.0"}])
    esc = _card(fr, w, 5, "plan", user="alex",
                deliveries=[{"channel": "slack", "chat_id": "D1", "ts": "2.0"},
                            {"channel": "whatsapp", "target": "155"}])
    assert _click(esc, "approve").state == "done"
    assert fr.actions[first]["state"] == "superseded"
    assert {u["ts"] for u in _updates(w)} == {"1.0", "2.0"}
    assert _click(first, "approve", user="c1").state == "already"


def test_card_decided_by_typed_command_is_stale(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    w.decisions[5].update(status="active", decided_by="alex")
    res = _click(aid, "approve")
    assert res.state == "stale" and "already decided" in res.reply
    assert fr.actions[aid]["state"] == "superseded" and w.calls == []
    assert _updates(w)


def test_card_for_older_gate_is_superseded(env):
    fr, w = env
    w.dec(5)
    w.dec(4)                                   # an older proposed gate is the waiting one
    aid = _card(fr, w, 5, "plan")
    assert _click(aid, "approve").state == "stale" and w.calls == []


def test_expired_action(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    fr.actions[aid]["is_expired"] = True
    assert _click(aid, "approve").state in ("stale", "already") and w.calls == []


def test_decided_concurrently_by_someone_else_is_not_credited(env):
    fr, w = env
    w.dec(5, A="alex", escalations=("lead",))
    aid = _card(fr, w, 5, "plan")
    orig = w.handler

    async def racing(ctx, user, verb, rest, lang):
        w.decisions[5].update(status="active", decided_by="lead")   # typed meanwhile
        return await orig(ctx, user, verb, rest, lang)
    actions._run_handler = racing
    res = _click(aid, "approve")
    assert res.state == "refused" and fr.actions[aid]["state"] == "open"


def test_consult_note_does_not_block_the_decision(env):
    fr, w = env
    w.dec(5, C=("c1",))
    note = _card(fr, w, 5, "consult", user="c1")
    fr.actions[note]["state"] = "used"
    aid = _card(fr, w, 5, "plan")
    assert _click(aid, "approve").state == "done"


def test_domain_refusal_releases_the_claim(env):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    w.refuse_next = "the split has problems"
    res = _click(aid, "approve")
    assert res.state == "refused" and "split has problems" in res.reply
    assert fr.actions[aid]["state"] == "open"
    assert _click(aid, "approve").state == "done"


def test_typed_command_sweeps_cards(env, monkeypatch):
    fr, w = env
    w.dec(5)
    aid = _card(fr, w, 5, "plan")
    w.decisions[5].update(status="active", decided_by="alex")
    assert _run(actions.sweep_initiative(T, "ini_x")) == 1
    assert fr.actions[aid]["state"] == "superseded"
    line = _updates(w)[-1]["blocks"][-1]["elements"][0]["text"]
    assert "Approved by Alex" in line


def test_cmd_project_schedules_sweep_after_deciding_subs(monkeypatch):
    from commands.context import CommandContext
    from commands.handlers import project as P
    from initiatives import store
    swept = []
    monkeypatch.setattr(P, "_visible", lambda ctx: True)
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "role": "owner"})
    monkeypatch.setattr(actions, "schedule_sweep", lambda t, i: swept.append((t, i)))

    async def fake(ctx, user, rest, lang):
        from commands.result import CommandResult
        return CommandResult.ok("ok")
    for sub in ("approve", "change", "answer", "go", "list"):
        monkeypatch.setitem(P._HANDLERS, sub, fake)
        _run(P.cmd_project(CommandContext(tenant_id=T, user_id="alex"), f"{sub} ini_x 1 a"))
    assert swept == [(T, "ini_x")] * 4


# ── outbound ────────────────────────────────────────────────────────────

def test_deliver_card_last_channel_first_and_records_delivery(env, monkeypatch):
    fr, w = env
    from v2 import approver_delivery as ad
    w.dec(5)
    fr.ctx[(T, "alex")] = {"last_channel": "whatsapp"}
    seen = {}

    async def deliver(approver, **kw):
        seen.update(kw)
        return ad.Delivery(user_id="alex", name="Alex", channel="slack", target="U1",
                           dm_channel="D1", ts="7.7")
    monkeypatch.setattr(ad, "deliver", deliver)
    d = _run(actions.deliver_card(tenant_id=T, user=w.users["alex"], approver=object(),
                                  kind="plan", body="Plan body", fallback="Reply /project…",
                                  initiative_id="ini_x", decision_id=5, lang="en",
                                  technical=True))
    assert d.channel == "slack" and seen["prefer"] == "whatsapp"
    assert seen["text"] == "Reply /project…" and "Plan body" in seen["card"].text
    assert [b.key for b in seen["card"].actions] and seen["action_id"]
    (a,) = fr.actions.values()
    assert a["deliveries_json"][0]["ts"] == "7.7" and a["kind"] == "plan"


def test_deliver_card_unreachable_expires_the_action(env, monkeypatch):
    fr, w = env
    from v2 import approver_delivery as ad
    w.dec(5)

    async def deliver(approver, **kw):
        raise ad.ApproverUnreachable(approver, ["slack: x"])
    monkeypatch.setattr(ad, "deliver", deliver)
    monkeypatch.setattr(ad, "hydrate", lambda a: a, raising=False)
    from identity.approvers import Approver
    ap = Approver(user_id="alex", role="owner", email="", name="Alex", phone="",
                  primary_channel="", tenant_id=T)
    with pytest.raises(ad.ApproverUnreachable):
        _run(actions.deliver_card(tenant_id=T, user=w.users["alex"], approver=ap, kind="plan",
                                  body="b", fallback="f", initiative_id="ini_x", decision_id=5,
                                  lang="en", technical=True))
    assert [a["state"] for a in fr.actions.values()] == ["expired"]


def test_channel_plan_prefers_last_used(env):
    """Installed add-ons that can reach a person, the last-used one first."""
    from identity.approvers import Approver
    from v2 import approver_delivery as ad
    ap = Approver(user_id="u", role="owner", email="a@b.c", name="A", phone="15550001",
                  primary_channel="", tenant_id=T)
    assert ad.channel_plan(ap) == ["slack"]
    assert ad.channel_plan(ap, "slack") == ["slack"]
    assert ad.channel_plan(ap, "telegram") == ["slack"]   # not installed: ignored


def test_deliver_tries_the_addon_then_falls_back_to_the_web_outbox(env, monkeypatch):
    from addons.slack import approver as slack_api
    from channels.registry import enabled_adapters
    from chat.cards import Button, Card
    from identity.approvers import Approver
    from v2 import approver_delivery as ad
    sent = []

    async def slack(a, tenant_id, text, blocks):
        sent.append(("slack", text, bool(blocks)))
        raise RuntimeError("down")
    monkeypatch.setattr(slack_api, "_send_slack", slack)
    ap = Approver(user_id="u", role="owner", email="", name="A", phone="web:u",
                  primary_channel="", tenant_id=T)
    card = Card(kind="plan", text="card body", actions=[Button("approve", "✅ Approve")])
    d = _run(ad.deliver(ap, text="typed fallback", card=card, action_id="a1"))
    assert d.channel == "web" and d.attempts == ["slack: down"]
    assert sent == [("slack", "card body", True)]
    web = next(a for a in enabled_adapters() if a.name == "web")
    m = web.list(to="web:u")[-1]
    assert "card body" in m["text"] and m["card"]["options"][0]["key"] == "approve"


def _notify_env(monkeypatch, *, enabled, status="proposed"):
    from initiatives import flag, notify, store
    from v2 import approver_delivery as ad
    monkeypatch.setattr(flag, "user_live", lambda t, u: True)
    monkeypatch.setattr(cards, "cards_enabled", lambda t: enabled)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "id": d, "decision_type": "plan_approval", "status": status})
    got = {}

    async def deliver(approver, **kw):
        got["plain"] = kw
        return ad.Delivery(user_id="u", name="A", channel="whatsapp")

    async def deliver_card(**kw):
        got["card"] = kw
        return ad.Delivery(user_id="u", name="A", channel="slack")
    monkeypatch.setattr(ad, "deliver", deliver)
    monkeypatch.setattr(actions, "deliver_card", deliver_card)
    return notify, got


def test_notify_sends_card_when_enabled(monkeypatch):
    notify, got = _notify_env(monkeypatch, enabled=True)
    out = _run(notify.send(T, {"id": "u", "role": "owner", "lang": "ar"}, "typed en", "typed ar",
                           kind="plan_approval", initiative_id="ini_x",
                           card={"decision_id": 5, "role": "A", "en": "card en",
                                 "ar": "card ar"}))
    assert out["sent"] and out["channel"] == "slack" and "plain" not in got
    c = got["card"]
    assert c["kind"] == "plan" and c["body"] == "card ar" and c["lang"] == "ar"
    assert c["fallback"].startswith("typed ar") and c["decision_id"] == 5


@pytest.mark.parametrize("enabled,status", [(False, "proposed"), (True, "active")])
def test_notify_plain_text_when_disabled_or_decided(monkeypatch, enabled, status):
    notify, got = _notify_env(monkeypatch, enabled=enabled, status=status)
    _run(notify.send(T, {"id": "u", "role": "owner"}, "typed en", "typed ar", kind="k",
                     initiative_id="ini_x", card={"decision_id": 5, "role": "A"}))
    assert "card" not in got and got["plain"]["text"] == "typed en"


def test_notify_card_failure_falls_back_to_text(monkeypatch):
    notify, got = _notify_env(monkeypatch, enabled=True)

    async def boom(**kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(actions, "deliver_card", boom)
    out = _run(notify.send(T, {"id": "u", "role": "owner"}, "typed en", "typed ar", kind="k",
                           initiative_id="ini_x", card={"decision_id": 5}))
    assert out["sent"] and got["plain"]["text"] == "typed en"


@pytest.mark.parametrize("fn,kw", [
    ("request_decision", {}),
])
def test_gate_requests_pass_a_card(monkeypatch, fn, kw):
    from initiatives import approvals, escalation, notify, store
    sends = []

    async def send(tenant_id, user, en, ar, **k):
        sends.append(k)
        return {"sent": True}
    monkeypatch.setattr(notify, "send", send)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "raci_snapshot": {"A": "alex", "C": ["c1"]}})
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u})
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(escalation, "schedule", lambda **k: None)
    from initiatives import question_queue  # 2026-10-27: nothing open → the plan is shown
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    _run(approvals.request_decision(tenant_id=T, initiative={"id": "ini_x"}, decision_id=5,
                                    en="E /project approve", ar="A", kind="plan_approval",
                                    consult_en="C", card_en="E", card_ar="A2"))
    assert sends[0]["card"]["role"] == "C" and sends[1]["card"] == {
        "decision_id": 5, "role": "A", "en": "E", "ar": "A2"}


def test_charter_and_question_requests_pass_cards(monkeypatch):
    from initiatives import (
        approvals,
        escalation,
        notify,
        question_queue,  # 2026-10-27: nothing else open → shown now
        raci,
        store,
    )
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(question_queue, "shown_gates", lambda t, i, exclude=0: [])
    monkeypatch.setattr(question_queue, "position", lambda t, i, row: (1, 1))
    sends = []

    async def send(tenant_id, user, en, ar, **k):
        sends.append((en, k))
        return {"sent": True}
    monkeypatch.setattr(notify, "send", send)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "title": "Project sheet v2", "body": json.dumps({"goal": "g"}),
        "raci_snapshot": {"A": "alex", "C": ["c1"]}})
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "role": "owner"})
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "alex", "C": ["c1"], "I": []})
    monkeypatch.setattr(raci, "snapshot", lambda cell, **k: {"A": "alex", "C": ["c1"]})
    monkeypatch.setattr(store, "open_question", lambda **k: 77)
    monkeypatch.setattr(escalation, "schedule", lambda **k: None)
    _run(approvals.request_charter_approval(tenant_id=T, initiative={"id": "ini_x", "name": "N"},
                                            decision_id=5, requester_id="someone"))
    _run(approvals.ask_open_question(tenant_id=T, initiative={"id": "ini_x", "name": "N"},
                                     question="EU only?"))
    roles = [(k["card"]["decision_id"], k["card"]["role"]) for _e, k in sends]
    assert roles == [(5, "C"), (5, "A"), (77, "C"), (77, "A")]
    assert "/project" not in sends[1][1]["card"]["en"] and "/project approve" in sends[1][0]


def test_escalation_target_gets_a_card(monkeypatch):
    from initiatives import escalation, flag, notify, store
    sends = []

    async def send(tenant_id, user, en, ar, **k):
        sends.append(k)
        return {"sent": True}
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "id": d, "status": "proposed", "decision_type": "plan_approval", "title": "Plan",
        "initiative_id": "ini_x", "raci_snapshot": {}})
    monkeypatch.setattr(store, "escalation_target", lambda *a, **k: ("owner1", "owner"))
    monkeypatch.setattr(store, "get", lambda t, i: {"name": "N"})
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u})
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(escalation, "schedule", lambda **k: None)
    monkeypatch.setattr(notify, "send", send)
    monkeypatch.setattr(notify, "record", lambda r: {})
    _run(escalation.escalate({"tenant_id": T, "decision_id": 5, "asked_user": "alex"}))
    assert sends[0]["card"]["decision_id"] == 5 and sends[0]["card"]["role"] == "A"
    assert "card" not in sends[1]                       # the old A only gets a notice


def test_checkin_card_body_has_no_typed_instruction():
    from initiatives import gates
    m = {"n": 2, "outcome": "Tags filter"}
    detail = {"specs": [{"title": "API"}], "validation": {}, "changes": ""}
    en, _ = gates._checkin_text("N", "ini_x", m, detail, "en", True)
    cen, car = gates._checkin_text("N", "ini_x", m, detail, "en", True, typed=False)
    assert "/project go" in en and "/project" not in cen and "/project" not in car


# ── Slack HTTP + Socket Mode: one handler ───────────────────────────────

def _payload(aid="act000000001", key="approve"):
    return {"type": "block_actions", "team": {"id": "TINT"}, "user": {"id": "USLACK"},
            "channel": {"id": "D1"}, "response_url": "https://hooks.slack.com/actions/x",
            "actions": [{"action_id": f"sqa_{key}", "value": f"{aid}:{key}"}]}










def test_main_pending_hook_runs_before_command_precheck():
    src = (_AGENT / "main.py").read_text()
    i = src.index("async def _handle_v2_message(")
    body = src[i:i + 8000]
    assert body.index("chat.pending import maybe_consume") < body.index("maybe_handle_command")
    assert body.index("resolve_inbound_tenant(") < body.index("chat.pending import")


def test_action_ids_are_unguessable_and_fit_the_table():
    ids = {repo.new_action_id() for _ in range(200)}
    assert len(ids) == 200 and all(len(i) == 12 and i.isalnum() for i in ids)


# ── repo SQL (fake cursor) ──────────────────────────────────────────────

class _Cur:
    def __init__(self, rows):
        self.rows = list(rows)
        self.sql = []
        self.rowcount = 1

    def execute(self, sql, params=()):
        self.sql.append((sql, params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return self.rows.pop(0) if self.rows else []


def _fake_db(monkeypatch, rows):
    import contextlib
    cur = _Cur(rows)

    class DB:
        @contextlib.contextmanager
        def get_cursor(self):
            yield cur
    monkeypatch.setattr(repo, "_db", lambda: DB())
    return cur


def test_repo_claim_locks_sibling_cards_and_refuses_when_one_is_used(monkeypatch):
    cur = _fake_db(monkeypatch, [{"kind": "plan", "tenant_id": T, "decision_id": 5},
                                 [{"id": "a", "state": "open"}, {"id": "b", "state": "used"}]])
    assert repo.claim("a", user_id="u", option="approve", channel="slack") is None
    sqls = [s for s, _ in cur.sql]
    assert sqls[0].startswith("SET LOCAL lock_timeout") and "statement_timeout" in sqls[1]
    assert "FOR UPDATE" in sqls[3] and "kind <> 'consult'" in sqls[3]
    assert not any(s.startswith("UPDATE") for s in sqls)


def test_repo_claim_updates_only_open_unexpired(monkeypatch):
    row = {"id": "a", "state": "used", "subject_json": json.dumps({"lang": "ar"}),
           "options_json": "[]", "deliveries_json": "[]"}
    cur = _fake_db(monkeypatch, [{"kind": "plan", "tenant_id": T, "decision_id": 5},
                                 [{"id": "a", "state": "open"}], row])
    got = repo.claim("a", user_id="u", option="approve", channel="slack")
    assert got["subject_json"] == {"lang": "ar"}
    upd = cur.sql[-1][0]
    assert "state = 'open'" in upd and "expires_at > now()" in upd


def test_repo_consult_claim_skips_decision_lock(monkeypatch):
    cur = _fake_db(monkeypatch, [{"kind": "consult", "tenant_id": T, "decision_id": 5},
                                 {"id": "a"}])
    repo.claim("a", user_id="u", option="note", channel="slack")
    assert not any("FOR UPDATE" in s for s, _ in cur.sql)


def test_repo_user_lookup_is_tenant_scoped(monkeypatch):
    cur = _fake_db(monkeypatch, [{"id": "u1"}])
    assert repo.user_in_tenant(T, "+1555", phones=("1555",)) == {"id": "u1"}
    sql, params = cur.sql[-1]
    assert "tenant_id = %s" in sql and params[0] == T and params[2] == ["+1555", "1555"]


def test_render_text_fallback_lists_options_and_footer():
    from chat import render_text
    c = cards.build("stale_decision", "Still valid?", iid="ini_x", did=3, lang="ar")
    out = render_text.text(c)
    from chat import card_layout as cl
    p = cl.strip_bidi(out)
    assert "Still valid?" in p and all(f"{x} — " in p for x in ("✅ خلّيه", "🗑️ ألغيه", "✏️ تعديل"))
    assert "/project" not in out and "ini_x" not in out     # 2026-10-27: no typed footer
