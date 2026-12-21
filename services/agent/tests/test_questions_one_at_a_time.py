"""test_questions_one_at_a_time — owner bugs 2026-10-27 (Acme Funnels).

Live: six architecture cards were posted as a batch next to a plan card. The
owner pressed ✏️ on one card after the other and typed the same short answer
each time; four answers were dropped by the 120 s same-text message dedup
(message.deduplicated) — the card kept "… is answering", nothing recorded —
and approving the plan was refused in English with internal ids and a typed
command.

  A. a typed answer after ✏️ is keyed on THAT card: the same text to two
     different cards is never a duplicate; it lands on exactly the pressed
     card's decision and the card shows the recorded answer.
  B. ONE question at a time: a round is created queued and only its head is
     posted ("سؤال 1 من 4"); an answer posts the next; a question created
     while another is shown waits (no card, no escalation timer).
  C. the plan is never drafted / shown while a blocking question is open; a
     plan drafted before the answers is withdrawn by the system; approve on
     an old plan card → a friendly card + 🏗️ كمّل الأسئلة (no ids, no command).

EN + AR, Slack + Telegram. Synthetic fixtures only (no customer content).
"""
from __future__ import annotations

import pathlib
import re

import pytest

from chat import actions, cards, pending, repo  # noqa: F401
from initiatives import approvals, escalation, notify, question_queue, store
from initiatives import architecture as arch
from tests.test_chat_ux_p1 import T, _card, _click, _run, _updates, cards_on, env  # noqa: F401

_AGENT = pathlib.Path(__file__).resolve().parents[1]
IID = "ini_q1"
_IDS = re.compile(r"ini_[0-9a-f]+|#\d+|/project ")


# ── a tiny decision_log for the queue (only the SQL shapes it uses) ──────

class FakeDB:
    def __init__(self):
        self.rows: dict = {}
        self.n = 100

    def add(self, *, subject_kind="", subject_key="", status="proposed", queued=None,
            dtype="open_question", iid=IID, q=None):
        self.n += 1
        snap = {"A": "alex", "C": []}
        if queued is not None:
            snap["queued"] = queued
        if q:
            snap["q"] = q
        self.rows[self.n] = {"id": self.n, "tenant_id": T, "initiative_id": iid,
                             "decision_type": dtype, "status": status,
                             "source": "question:squad" if dtype != "plan_approval" else "plan",
                             "subject_kind": subject_kind, "subject_key": subject_key,
                             "title": f"q{self.n}", "raci_snapshot": snap, "decided_by": None}
        return self.n

    def fetch_all(self, sql, params=()):
        if "source LIKE" in sql:
            t, iid, _ = params
            return [dict(r) for r in sorted(self.rows.values(), key=lambda r: r["id"])
                    if r["tenant_id"] == t and r["initiative_id"] == iid
                    and r["status"] == "proposed" and r["source"].startswith("question:")]
        if "subject_key LIKE" in sql:
            # 2026-10-31: the round's own subject_kind (architecture / discovery) and
            # auto-decided rows (decided_facts) don't count
            t, iid, kind, like, auto_by = params
            return [{"id": r["id"], "status": r["status"]}
                    for r in sorted(self.rows.values(), key=lambda r: r["id"])
                    if r["initiative_id"] == iid and r["subject_kind"] == kind
                    and str(r["subject_key"]).startswith(like[:-1])
                    and r["status"] in ("proposed", "active", "rejected")
                    and (r.get("decided_by") or "") != auto_by]
        if "decision_type = ANY" in sql:   # 2026-10-29: check-in / done gates on screen
            t, iid, types = params
            return [{"id": r["id"], "raci_snapshot": r["raci_snapshot"]}
                    for r in sorted(self.rows.values(), key=lambda r: r["id"])
                    if r["initiative_id"] == iid and r["status"] == "proposed"
                    and r["decision_type"] in types
                    and ("gate_msg" not in sql or ("gate_msg" in r["raci_snapshot"]
                                                   and "queued" in r["raci_snapshot"]))]
        raise AssertionError("unexpected SQL " + sql[:60])

    def fetch_one(self, sql, params=()):
        raise AssertionError("unexpected SQL " + sql[:60])

    def execute(self, sql, params=()):
        if "raci_snapshot - 'queued'" in sql:
            r = self.rows.get(int(params[0]))
            if r and r["status"] == "proposed" and "queued" in r["raci_snapshot"]:
                r["raci_snapshot"].pop("queued")
                return 1
            return 0
        if "decision_type = 'plan_approval'" in sql:
            r = self.rows.get(int(params[1]))
            if r and r["status"] == "proposed" and r["decision_type"] == "plan_approval":
                r.update(status="superseded", outcome=params[0])
                return 1
            return 0
        raise AssertionError("unexpected SQL " + sql[:60])


@pytest.fixture
def qw(monkeypatch):
    db = FakeDB()
    sent, timers = [], []
    monkeypatch.setattr(store, "_db", lambda: db)
    from initiatives import plan_store
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    monkeypatch.setattr(store, "get_decision",
                        lambda t, did: dict(db.rows[int(did)]) if int(did) in db.rows else None)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "name": "Funnels", "status":
                                                    "planning", "charter_json": {}})
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "name": "Alex"})
    monkeypatch.setattr(store, "resolve_cell", lambda *a, **k: {})

    def upd(t, did, patch):
        db.rows[int(did)]["raci_snapshot"].update(patch)
    monkeypatch.setattr(store, "update_snapshot", upd)

    def open_q(*, tenant_id, initiative_id, question, snapshot, decision_type, asked_by,
               subject_kind=None, subject_key=None):
        did = db.add(subject_kind=subject_kind or "", subject_key=subject_key or "",
                     dtype=decision_type)
        db.rows[did]["title"] = question[:300]
        return did
    monkeypatch.setattr(store, "open_question", open_q)

    def open_q_once(*, tenant_id, initiative_id, question, snapshot, decision_type, asked_by,
                    subject_kind, subject_key):
        for r in sorted(db.rows.values(), key=lambda r: r["id"]):
            if r["initiative_id"] == initiative_id and r["status"] == "proposed" and \
                    r["subject_kind"] == subject_kind and r["subject_key"] == subject_key and \
                    r["source"].startswith("question:"):
                return r["id"], False
        return open_q(tenant_id=tenant_id, initiative_id=initiative_id, question=question,
                      snapshot=snapshot, decision_type=decision_type, asked_by=asked_by,
                      subject_kind=subject_kind, subject_key=subject_key), True
    monkeypatch.setattr(store, "open_question_once", open_q_once)
    from initiatives import raci
    monkeypatch.setattr(raci, "snapshot", lambda cell, **kw: {"A": "alex", "C": []})

    async def send(t, user, en, ar, **kw):
        sent.append({"en": en, "ar": ar, **kw})
        return {"sent": True, "channel": "slack"}
    monkeypatch.setattr(notify, "send", send)
    monkeypatch.setattr(notify, "record", lambda res: {"sent": True})
    monkeypatch.setattr(escalation, "schedule", lambda **kw: timers.append(kw))
    return db, sent, timers


def _questions(sent):
    return [s for s in sent if s.get("kind") == "question"]


def _arch_round(monkeypatch, lang="ar", cats=("language_framework", "database", "auth",
                                               "hosting")):
    monkeypatch.setattr(arch, "scope_repos", lambda t, i: [])
    monkeypatch.setattr(arch, "stacks_line", lambda t, i: "")
    monkeypatch.setattr(arch, "_targets", lambda t, i: "")
    items = [{"cat": c, "texts": [f"use {c}"], "idx": [], "evidence": []} for c in cats]
    ini = {"id": IID, "name": "Funnels", "charter_json": {}}
    return _run(arch._ask(T, ini, items, key_prefix="plan:90:", lang=lang))


# ── B. one question at a time ────────────────────────────────────────────

@pytest.mark.parametrize("lang,first,second", [("ar", "سؤال 1 من 4", "سؤال 2 من 4"),
                                               ("en", "Question 1 of 4", "Question 2 of 4")])
def test_a_round_posts_only_its_head_then_the_next_after_an_answer(qw, monkeypatch, lang, first,
                                                                    second):
    db, sent, timers = qw
    ids = _arch_round(monkeypatch, lang)
    assert len(ids) == 4
    qs = _questions(sent)
    assert len(qs) == 1, "a batch of cards was posted"
    assert qs[0]["card"]["decision_id"] == ids[0]
    assert first in qs[0]["card"]["ar" if lang == "ar" else "en"]
    assert [t["decision_id"] for t in timers] == [ids[0]]          # queued ones: no timer
    assert all(db.rows[i]["raci_snapshot"].get("queued") for i in ids[1:])
    # nothing answered → advancing again posts nothing (the head stays)
    assert _run(question_queue.advance(T, IID)) == 0 and len(_questions(sent)) == 1
    db.rows[ids[0]]["status"] = "active"                            # the owner answered
    assert _run(question_queue.advance(T, IID)) == ids[1]
    qs = _questions(sent)
    assert len(qs) == 2 and qs[1]["card"]["decision_id"] == ids[1]
    assert second in qs[1]["card"]["ar" if lang == "ar" else "en"]


def test_a_question_asked_while_another_is_shown_waits_its_turn(qw):
    db, sent, timers = qw
    ini = {"id": IID, "name": "Funnels"}
    d1 = _run(approvals.ask_open_question(tenant_id=T, initiative=ini, question="Q one?"))
    d2 = _run(approvals.ask_open_question(tenant_id=T, initiative=ini, question="Q two?"))
    assert [q["card"]["decision_id"] for q in _questions(sent)] == [d1]
    assert db.rows[d2]["raci_snapshot"]["queued"] is True
    assert [t["decision_id"] for t in timers] == [d1]
    db.rows[d1]["status"] = "active"
    assert _run(question_queue.advance(T, IID)) == d2
    assert [q["card"]["decision_id"] for q in _questions(sent)] == [d1, d2]


def test_answering_a_question_advances_the_queue():
    src = (_AGENT / "initiatives" / "store.py").read_text()
    body = src[src.index("def answer_question("):src.index("def update_snapshot(")]
    assert "question_queue.schedule_advance(tenant_id, initiative_id)" in body


def test_a_queued_question_never_escalates(qw):
    db, sent, timers = qw
    did = db.add(queued=True)
    import initiatives.escalation as esc
    from initiatives import flag
    orig = esc.flag.is_active
    try:
        esc.flag.is_active = lambda t: True
        out = _run(esc.escalate({"tenant_id": T, "decision_id": did, "asked_user": "alex",
                                 "step": 0}))
    finally:
        esc.flag.is_active = orig
    assert out["outcome"] == "queued" and sent == []
    assert flag  # imported for the patch target


def test_show_gate_presents_only_the_head_with_its_counter(qw, monkeypatch):
    db, sent, timers = qw
    a = db.add(subject_kind="architecture", subject_key="plan:90:database",
               q={"en": "DB?", "ar": "قاعدة البيانات؟", "lang": "ar"})
    db.add(subject_kind="architecture", subject_key="plan:90:auth", queued=True,
           q={"en": "Auth?", "ar": "تسجيل الدخول؟", "lang": "ar"})
    db.add(subject_kind="architecture", subject_key="plan:90:language_framework",
           status="active")
    from chat import guide_cards, ui
    from initiatives import guide
    monkeypatch.setattr(guide, "tracker_for", lambda t, ini, lang: "▶ القرارات")
    monkeypatch.setattr(repo, "open_for_decision", lambda t, did: [])
    shown = []

    async def here(**kw):
        shown.append(kw)
        return True
    monkeypatch.setattr(actions, "present_here", here)
    o = ui.Origin(T, "alex", "slack", "alex", "D1", "ar")
    assert _run(guide_cards.show_gate(o, {"id": "alex"}, {"id": IID, "name": "Funnels"},
                                      "arch")) == ""
    assert len(shown) == 1 and shown[0]["decision_id"] == a
    assert "سؤال 2 من 3" in shown[0]["body"] and "قاعدة البيانات؟" in shown[0]["body"]
    # the plan button while a question is open shows the question, never the plan
    shown.clear()
    assert _run(guide_cards.show_gate(o, {"id": "alex"}, {"id": IID, "name": "Funnels"},
                                      "gate")) == ""
    assert shown[0]["decision_id"] == a


# ── C. the plan waits for every answer ───────────────────────────────────

def test_plan_is_not_drafted_while_a_question_is_open(qw, monkeypatch):
    db, sent, timers = qw
    db.add(subject_kind="architecture", subject_key="kickoff:7:database")
    from initiatives import flag, gates
    from initiatives import plan as pl
    monkeypatch.setattr(flag, "is_active", lambda t: True)

    async def gate(t, ini, lang=""):
        return []
    monkeypatch.setattr(arch, "kickoff_gate", gate)
    monkeypatch.setattr(pl, "llm_json", lambda *a, **k: pytest.fail("plan drafted early"))
    out = _run(gates.draft_plan(T, IID))
    assert out["reason"] == "questions_open" and len(out["questions"]) == 1
    assert not [s for s in sent if s.get("kind") == "plan_approval"]


def test_a_plan_draft_that_raises_questions_is_withdrawn_never_shown(qw, monkeypatch):
    db, sent, timers = qw
    from initiatives import gates
    pdid = db.add(dtype="plan_approval")
    ini = {"id": IID, "name": "Funnels"}
    _run(approvals.request_decision(tenant_id=T, initiative=ini, decision_id=pdid, en="plan",
                                    ar="خطة", kind="plan_approval"))
    assert len(sent) == 1                                 # nothing open → the plan is shown
    sent.clear()
    db.rows.pop(pdid)
    pdid = db.add(dtype="plan_approval")
    db.add(subject_kind="architecture", subject_key=f"plan:{pdid}:hosting")
    held = _run(approvals.request_decision(tenant_id=T, initiative=ini, decision_id=pdid,
                                           en="plan", ar="خطة", kind="plan_approval"))
    assert held == {"held": True} and sent == []
    monkeypatch.setattr(actions, "close_decision", _noop_close)
    assert _run(gates.withdraw_plan(T, IID, pdid, reason="drafted before the answers"))
    assert db.rows[pdid]["status"] == "superseded" and db.rows[pdid]["decided_by"] is None
    assert db.rows[pdid]["outcome"].startswith("withdrawn by system")


async def _noop_close(*a, **k):
    return 0


def test_plan_draft_source_withdraws_instead_of_posting_with_questions():
    src = (_AGENT / "initiatives" / "gates.py").read_text()
    body = src[src.index("async def draft_plan("):src.index("async def withdraw_plan(")]
    i_ask = body.index("architecture.ask_for_plan(")
    i_withdraw = body.index("await withdraw_plan(")
    i_post = body.index("approvals.request_decision(")
    assert i_ask < i_withdraw < i_post
    assert "decision card(s)" not in body                  # the old "see the cards" tail


def test_last_plan_answer_withdraws_the_old_draft_and_redrafts(qw, monkeypatch):
    db, sent, timers = qw
    from initiatives import gates, plan_store
    pdid = db.add(dtype="plan_approval")
    withdrawn, sched = [], []

    async def wd(t, i, did, **kw):
        withdrawn.append(did)
        db.rows[did]["status"] = "superseded"
        return True
    monkeypatch.setattr(gates, "withdraw_plan", wd)
    monkeypatch.setattr(gates, "schedule_plan", lambda t, i, **kw: sched.append(kw))
    monkeypatch.setattr(plan_store, "pending", lambda t, i, types=None: (
        {"id": pdid} if db.rows[pdid]["status"] == "proposed" else None))
    monkeypatch.setattr(arch, "answered", lambda t, i: [{"text": "Database: SQL Server"}])
    q2 = db.add(subject_kind="architecture", subject_key=f"plan:{pdid}:auth")
    _run(arch._follow_up(T, IID, f"plan:{pdid}:database", "alex"))
    assert withdrawn == [] and sched == []                 # one still open → wait
    db.rows[q2]["status"] = "active"
    _run(arch._follow_up(T, IID, f"plan:{pdid}:auth", "alex"))
    assert withdrawn == [pdid] and sched and sched[0]["key"] == f"arch:{pdid}"
    assert "Database: SQL Server" in sched[0]["note"]
    assert any("خلصت الأسئلة" in s["ar"] for s in sent)
    assert not any(_IDS.search(s["ar"]) or _IDS.search(s["en"]) for s in sent)


@pytest.mark.parametrize("lang", ["en", "ar"])
def test_refusal_copy_has_no_ids_and_no_typed_command(lang):
    from commands.handlers.project import _refusal
    txt = _refusal("questions_open", lang)
    assert not _IDS.search(txt) and "🏗️" in txt
    rows = [{"id": 160, "subject_key": "plan:158:database"},
            {"id": 161, "subject_key": "plan:158:auth"}]
    old = arch.blocked_text(rows, "ini_e96eef638f", lang)
    assert not _IDS.search(old) and "160" not in old
    if lang == "ar":
        assert "سؤال" in txt and "أسئلة" in old


@pytest.mark.parametrize("lang,label,channel", [("ar", "🏗️ كمّل الأسئلة", "slack"),
                                                ("en", "🏗️ Continue the questions", "slack"),
                                                ("ar", "🏗️ كمّل الأسئلة", "telegram")])
def test_approve_with_open_questions_withdraws_and_offers_the_questions(env, cards_on,  # noqa: F811
                                                                        monkeypatch, lang, label,
                                                                        channel):
    fr, w = env
    from chat import guide_cards, ui
    from initiatives import gates, guide
    from initiatives import store as istore
    w.dec(5, dtype="plan_approval")
    aid = _card(fr, w, 5, "plan", lang=lang)
    w.refuse_next = "questions_open"
    withdrawn, shown = [], []

    async def wd(t, i, did, **kw):
        withdrawn.append(did)
        return True
    monkeypatch.setattr(gates, "withdraw_plan", wd)
    monkeypatch.setattr(question_queue, "count_open", lambda t, i: 4)
    monkeypatch.setattr(guide, "tracker_for", lambda t, ini, lg: "")
    monkeypatch.setattr(istore, "get", lambda t, i: {"id": i, "name": "Funnels"})

    async def present(origin, p, prefix=""):
        shown.append(p)
        return ""
    monkeypatch.setattr(ui, "present", present)
    res = _click(aid, "approve", channel=channel)
    assert res.state == "refused" and withdrawn == [5]
    assert len(shown) == 1 and shown[0]["kind"] == "guide"
    assert [o["label"] for o in shown[0]["options"]] == [label]
    assert [o["key"] for o in shown[0]["options"]] == ["arch"]
    assert not _IDS.search(shown[0]["text"]) and not _IDS.search(res.reply or "")
    assert guide_cards  # imported for the patch target


# ── A. a typed answer lands on exactly the pressed card ─────────────────

def _consume(text, channel="slack"):
    return _run(pending.maybe_consume(phone="alex", text=text, channel=channel, chat_id="D1",
                                      tenant_id=T))


def _dup_key(text, channel):
    """main._is_dup's key (main can't be imported in unit tests — the wiring
    is pinned by test_is_dup_keys_on_the_awaited_card_source)."""
    import hashlib
    _short, sfx = pending.dedup_hint("alex", text, T, channel)
    return f"sq:dedup:alex:{hashlib.sha256((text + sfx).encode('utf-8')).hexdigest()}"


def test_is_dup_keys_on_the_awaited_card_source():
    src = (_AGENT / "main.py").read_text()
    d = src[src.index("def _is_dup("):]
    assert d.startswith("def _is_dup(phone: str, text: str, tenant_id: str | None = None, "
                        "channel: str = \"\",")
    assert "_chat_pending.dedup_hint(phone, text, tenant_id, channel)" in d[:1500]
    h = src[src.index("async def handle_message("):]
    assert '_is_dup(phone, text, msg.tenant_id, (msg.channel or "web").lower(),' in h




def test_answer_lands_on_the_last_pressed_card_and_the_card_shows_it(env, cards_on,  # noqa: F811
                                                                     monkeypatch):
    fr, w = env
    fr.users[(T, "alex")] = {"id": "alex", "role": "owner", "name": "Alex"}
    w.dec(9, dtype="open_question", source="question:squad")
    w.dec(10, dtype="open_question", source="question:squad")
    a1, a2 = _card(fr, w, 9, "question", lang="ar"), _card(fr, w, 10, "question", lang="ar")
    _click(a1, "answer")
    _click(a2, "answer")                                         # pressed another card
    assert fr.ctx[(T, "alex")]["pending_input"]["action_id"] == a2
    _consume("SQL Server 2022")
    assert w.calls[-1][1].split(" ", 2)[1:] == ["10", "SQL Server 2022"]
    assert w.decisions[9]["status"] == "proposed"                # the other one is untouched
    last = [u for u in _updates(w) if u["ts"] == "10.0"][-1]
    txt = " ".join(str(b) for b in last["blocks"])
    assert "«SQL Server 2022»" in txt
    # a1 is still answerable — its text lands on 9
    _click(a1, "answer")
    _consume("PostgreSQL")
    assert w.calls[-1][1].split(" ", 2)[1:] == ["9", "PostgreSQL"]


def test_answer_quote_is_clipped_and_single_line():
    assert actions.answer_quote("a\n b") == " — «a b»"
    assert actions.answer_quote("") == ""
    assert len(actions.answer_quote("x" * 500)) < 170


def test_continue_questions_label_is_in_the_arabic_table():
    assert cards.localize_label("🏗️ Continue the questions", "ar") == "🏗️ كمّل الأسئلة"



# ── D. the one-off re-present (system) ──────────────────────────────────

def test_represent_script_parses_lost_times_only():
    from scripts import projects_questions_represent as s
    assert s._lost(["--lost", "160=23:29", "161=23:30", "bad", "9=2330", "--send"]) == \
        {160: "23:29", 161: "23:30"}


def test_rebuild_question_writes_todays_card_in_the_projects_language(monkeypatch):
    from tests.test_kickoff_arch_order import FB_NEST, FF_UNKNOWN, OWNER, V1
    monkeypatch.setattr(arch, "_card_ctx", lambda t, ini, more=(): (
        [V1, FB_NEST, FF_UNKNOWN], "x", "", list(OWNER), ""))
    monkeypatch.setattr(arch, "answered", lambda t, i: [])
    dec = {"raci_snapshot": {"arch": {"cat": "database", "texts": [
        "FunnelsBack: NestJS API with PostgreSQL"], "idx": [], "stage": "plan"}}}
    p = arch.rebuild_question(T, {"id": IID, "charter_json": {"kickoff": {"lang": "ar"}}}, dec)
    assert p["q"]["lang"] == "ar" and p["q"]["v"] == 2
    for name in ("⚠️", "توصيتي", "PostgreSQL"):
        assert name in p["q"]["ar"], name
    for name in ("FunnelsBack", "Funnels Front", "NestJS", "PostgreSQL"):   # 🔎 details
        assert name in p["q"]["details_ar"], name
    assert not _IDS.search(p["q"]["ar"])
    assert arch.rebuild_question(T, {"id": IID}, {"raci_snapshot": {}}) == {}


@pytest.mark.parametrize("lang,word", [("ar", "ما وصل"), ("en", "didn't reach")])
def test_lost_answer_line_is_shown_with_the_question(qw, lang, word):
    db, sent, timers = qw
    did = db.add(q={"en": "DB?", "ar": "قاعدة؟", "lang": lang})
    db.rows[did]["raci_snapshot"].update(lost_at="23:29", asked={"sent": True})
    _run(approvals.send_question(tenant_id=T, initiative={"id": IID, "name": "Funnels"},
                                 decision_id=did))
    card = _questions(sent)[0]["card"]["ar" if lang == "ar" else "en"]
    assert word in card and "23:29 UTC" in card and not _IDS.search(card)
    assert timers[-1]["key_suffix"] == ":shown"            # its own timer (re-presented)

