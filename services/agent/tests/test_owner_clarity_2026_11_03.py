"""test_owner_clarity_2026_11_03 — owner questions only for business choices, in the card's
language, whole, and never a chain.

  a) titles / cards in the card's language, never cut mid-word;
  b) code-level plan points (field / format / class / endpoint / table / where code lives / who
     runs tests) are settled by Squad, never asked;
  c) "you decide" → decided; "it does not exist" → dropped; "didn't understand" → decided
     (code-level) or ONE simpler re-ask;
  d) presets never take for granted a list / document that Squad's records don't show;
  e) at most MAX_FOLLOWUPS follow-ups per point, then Squad decides.
  Flag off = the old behaviour.

Synthetic fixtures only (an invented bakery shop — no customer content).
"""
from __future__ import annotations

import asyncio

import pytest

from initiatives import assumption_check as ac
from initiatives import owner_clarity as oc
from initiatives import plain_question as pq
from initiatives import replan_answer as ra

T, IID = "tenant_oc", "ini_oc1"
INI = {"id": IID, "name": "Bakery orders"}
CODE_AR = "شكل الاستجابة ثابت (id, kind, next) واسم الحقل وقيمه من قائمة الأصناف المعتمدة من المورّد."
CODE_EN = "The order export logic lives in Bakery API and the order table already holds the slot."
TESTS_AR = "اختبارات التحميل (50 طلب، 3 فروع) يشغّلها فريق المخبز في بيئتهم."
BIZ_AR = "الخصم على الطلب بلا حد من النظام، وصاحب المخبز مسؤول عن قيمته."
BIZ_EN = "A refund is allowed up to 24 hours after the order."


def _run(c):
    return asyncio.run(c)


def _plain(s: str) -> str:
    from chat import card_layout as cl
    for ch in cl.BIDI:
        s = s.replace(ch, "")
    return s


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    from flags import service as fs
    monkeypatch.setattr(fs, "get", lambda *a, **k: "")
    monkeypatch.setattr(oc, "_phrase_call", lambda msgs: "{}")     # no LLM in unit tests


# ── b) what a plan point is about ─────────────────────────────────────────

@pytest.mark.parametrize("text", [CODE_AR, CODE_EN, TESTS_AR,
                                  "Who runs the acceptance tests for the checkout?",
                                  "ملفات خدمة الطباعة غير مدرجة في خريطة الكود، فتحدد خطوة الجرد مسارها.",
                                  "تقرير المبيعات يعمل في Bakery Web فقط."])
def test_code_level_points_are_squads(text):
    assert oc.topic_kind(text) == oc.CODE


@pytest.mark.parametrize("text", [BIZ_AR, BIZ_EN, "Only managers can see the daily totals — "
                                                  "who can see the report is a permission."])
def test_business_points_go_to_the_owner(text):
    assert oc.topic_kind(text) == oc.BUSINESS


# ── c) what the owner's reply means ───────────────────────────────────────

@pytest.mark.parametrize("ans,want", [
    ("مش عارف، قرر إنت", oc.DELEGATE), ("you decide", oc.DELEGATE),
    ("اعملها انت على ذوقك", oc.DELEGATE), ("I don't know, do whatever you think", oc.DELEGATE),
    ("Check the code yourself and go on", oc.DELEGATE),
    ("ما عندنا هيك قائمة أصلاً", oc.NONE), ("There is no such report.", oc.NONE),
    ("غير موجودة عنا", oc.NONE), ("مش فاهم شو بدك", oc.UNCLEAR),
    ("ليش عم تسألني هالشي؟", oc.UNCLEAR), ("what do you mean?", oc.UNCLEAR),
    ("صح", ""), ("use the branch table", ""), ("ما في مشكلة", ""), ("", "")])
def test_answer_intent(ans, want):
    assert oc.answer_intent(ans) == want


def test_plan_for_answer_caps_and_routes():
    assert oc.plan_for_answer(CODE_AR, None, "قرر إنت") == oc.DELEGATE
    assert oc.plan_for_answer(CODE_AR, None, "there is none") == oc.NONE
    assert oc.plan_for_answer(CODE_AR, None, "مش فاهم") == oc.CODE
    assert oc.plan_for_answer(BIZ_AR, None, "مش فاهم", asks=1) == "reask"
    assert oc.plan_for_answer(BIZ_AR, None, "مش فاهم", asks=1 + oc.MAX_FOLLOWUPS) == oc.CODE
    assert oc.plan_for_answer(BIZ_AR, None, "خليه 10%") == ""


def test_verdict_rereads_recorded_words():
    assert oc.verdict(TESTS_AR, None, ["مش فاهم", "ما عندنا هيك اختبارات أصلاً"]) == oc.NONE
    assert oc.verdict(BIZ_AR, None, ["ما بعرف، اعملها انت"]) == oc.DELEGATE
    assert oc.verdict(CODE_AR, None, ["Build it from the approved supplier list as listed."]) \
        == oc.CODE
    assert oc.verdict(BIZ_AR, None, []) == ""
    assert oc.verdict(CODE_AR, None, [], ac_state="decided") == ""
    assert oc.verdict(CODE_AR, None, ["x"], replan_state="proposed") == ""


# ── d) presets that assume something exists ──────────────────────────────

def test_presupposing_presets():
    assert oc.presupposes("Use the approved supplier list as is")
    assert oc.presupposes("القائمة المعتمدة كما هي")
    assert not oc.presupposes("Squad builds it from what already exists")
    assert not oc.presupposes("Use the approved supplier list", known="the supplier list v2")


def test_validate_extra_rejects_code_questions_and_presets():
    spec = {"questions": [{"q": {"ar": "شو اسم الحقل اللي فيه الأصناف؟", "en": "What is the field "
                                 "name that holds the items?"},
                           "options": [{"label": {"ar": "القائمة المعتمدة كما هي",
                                                  "en": "The approved list as is"},
                                        "answer": "Use the current approved list."},
                                       {"label": {"ar": "نبنيها", "en": "Build it"},
                                        "answer": "Build it."}]}]}
    errs = oc.validate_extra(spec)
    assert any("code-level" in e for e in errs) and any("takes for granted" in e for e in errs)
    ok = {"questions": [{"q": {"ar": "قديش أقصى خصم بتسمح فيه؟", "en": "What is the maximum "
                               "discount you allow?"},
                         "options": [{"label": {"ar": "10%", "en": "10%"}, "answer": "10%"}]}]}
    assert oc.validate_extra(ok) == []


def test_generate_with_clarity_retries_code_questions_then_accepts_decide():
    bad = ('{"step": {"ar": "قائمة الأصناف", "en": "Items list"}, "why": {"ar": ["لازم نعرف"], '
           '"en": ["we need it"]}, "questions": [{"q": {"ar": "شو اسم الحقل؟", "en": "Which '
           'field name?"}, "options": [{"label": {"ar": "أ", "en": "a"}, "answer": "a"}, '
           '{"label": {"ar": "ب", "en": "b"}, "answer": "b"}], "recommended": 1, "reason": '
           '{"ar": "لأنه", "en": "because"}}]}')
    dec = ('{"questions": [], "decide": {"ar": "رح نبني القائمة من الأصناف الموجودة بالنظام.", '
           '"en": "We build the list from the items already in the system.", "answer": "Build '
           'from existing items."}}')
    seen: list = []

    def llm(msgs):
        seen.append(msgs)
        return [bad, dec][len(seen) - 1]
    spec, tries, errs = pq.generate("FACTS", llm, clarity=True)
    assert tries == 2 and oc.decide_spec_ok(spec) and not errs
    assert oc.SYSTEM_EXTRA in seen[0][0]["content"]
    assert "code-level" in seen[1][-1]["content"]
    seen.clear()
    pq.generate("FACTS", lambda m: seen.append(m) or bad)          # flag off = old prompt
    assert oc.SYSTEM_EXTRA not in seen[0][0]["content"]


# ── a) titles / cards: the card's language, whole ────────────────────────

def _spec(q_ar: str):
    return {"step": {"ar": "خصم الطلب", "en": "Order discount"},
            "why": {"ar": ["لازم نعرف قديش الخصم."], "en": ["We need the discount rule."]},
            "questions": [{"q": {"ar": q_ar, "en": "What is the maximum discount?"},
                           "options": [{"label": {"ar": "10%", "en": "10%"}, "answer": "10%"},
                                       {"label": {"ar": "بلا حد", "en": "No limit"},
                                        "answer": "No limit."}],
                           "recommended": 1, "reason": {"ar": "أأمن", "en": "safer"}}]}


def test_headline_is_the_whole_question_in_the_card_language():
    q = "قديش أقصى خصم بتسمح فيه على طلب واحد من فروع المخبز كلها بالأعياد والمواسم؟"
    body = pq.body(_spec(q), "ar", project="Bakery orders", goal=3)
    h = oc.headline(body, "ar")
    assert h == f"❓ {q}" and "Order" not in h
    long = "سطر " * 120
    assert oc.headline(long, "ar") == long.strip()           # never a hard slice


def test_question_texts_full_never_cuts():
    text = "نص " * 200
    en, ar = ac.question_texts(text, "خطوة", None, "ar", full=True)
    assert text in ar and text in en
    en0, ar0 = ac.question_texts(text, "خطوة", None, "ar")
    assert text not in ar0                                   # flag off = the old 400 cut


def test_ask_open_question_stores_the_localized_title(monkeypatch):
    from initiatives import approvals, question_queue, raci, store
    got: dict = {}
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u1"})
    monkeypatch.setattr(raci, "snapshot", lambda *a, **k: {"A": "u1"})

    def _once(**kw):
        got.update(kw)
        return 77, True
    monkeypatch.setattr(store, "open_question_once", _once)
    monkeypatch.setattr(store, "update_snapshot", lambda *a: None)
    monkeypatch.setattr(question_queue, "busy", lambda *a, **k: True)

    async def _dec(*a, **k):
        return False
    monkeypatch.setattr(approvals, "_already_decided", _dec)
    head = {"ar": "❓ " + "سؤال طويل " * 40, "en": "❓ q"}
    _run(approvals.ask_open_question(tenant_id=T, initiative=INI, question="EN text",
                                     question_ar="نص", lang="ar", subject_kind="assumption",
                                     subject_key="5", headline=head))
    assert got["title"] == head["ar"].strip()
    got.clear()
    _run(approvals.ask_open_question(tenant_id=T, initiative=INI, question="EN text",
                                     question_ar="نص", lang="ar", subject_kind="assumption",
                                     subject_key="5"))
    assert "title" not in got                                # no headline = old title


def test_insert_decision_keeps_a_full_title():
    from initiatives import store
    rec: list = []

    class _Cur:
        def execute(self, q, p=None):
            rec.append(p)

        def fetchone(self):
            return {"id": 1}
    long = "عنوان " * 100
    store.insert_decision(_Cur(), tenant_id=T, initiative_id=IID, decision_type="open_question",
                          title=long, full_title=True)
    assert rec[-1][3] == long
    store.insert_decision(_Cur(), tenant_id=T, initiative_id=IID, decision_type="open_question",
                          title=long)
    assert rec[-1][3] == long[:300]


def test_followup_card_plain_whole_and_in_its_language():
    prop = {"found": False, "followup": {"ar": "قلّي بكلماتك شو بدك بالضبط؟ " * 20,
                                         "en": "Tell me in your words?"}}
    en, ar = ra.followup_texts(prop, "جواب " * 60, project="Bakery orders", goal=3, full=True)
    p = _plain(ar)
    assert "class" not in p and "endpoint" not in p
    assert ("جواب " * 60).strip() in p and prop["followup"]["ar"].strip() in p
    en0, ar0 = ra.followup_texts(prop, "x", project="Bakery orders", goal=3)
    assert "class" in _plain(ar0)                            # flag off = the old card


def test_phrase_is_validated_and_falls_back():
    good = '{"ar": "رح نبني القائمة من الأصناف الموجودة عندك", "en": "We build the list from the items you already have"}'
    seen: list = []
    d = oc.phrase(oc.CODE, CODE_AR, ["قرر إنت"], call=lambda m: seen.append(m) or good)
    assert d["ar"].startswith("رح نبني") and oc.PHRASE_SYSTEM == seen[0][0]["content"]
    en, ar = oc.decision_lines(oc.CODE, CODE_AR, None, d)
    assert ar.endswith("قلّي إذا بدك غير.") and en.endswith("Tell me if you want something else.")
    bad = '{"ar": "شو اسم الحقل؟", "en": "which field?"}'
    assert oc.phrase(oc.CODE, CODE_AR, [], call=lambda m: bad) == {}
    assert oc.phrase(oc.CODE, CODE_AR, [], call=lambda m: 1 / 0) == {}
    assert oc._clause("أرقام (10 أنواع، 20 حالة) يشغّلها الفريق") == "أرقام يشغّلها الفريق"


def test_decision_lines_are_plain_and_arabic():
    for how in (oc.CODE, oc.DELEGATE, oc.NONE):
        en, ar = oc.decision_lines(how, CODE_AR, {"ar": "قائمة الأصناف", "en": "Items list"})
        assert "قلّي إذا بدك غير" in ar and "«قائمة الأصناف»" in ar
        assert not pq.jargon(ar) and "#" not in ar and "class" not in ar
        assert "Tell me if you want something else" in en


# ── settle / precheck / answer paths (DB faked) ──────────────────────────

class _FakeDB:
    def __init__(self):
        self.sql: list = []

    def fetch_all(self, q, p=None):
        self.sql.append((q, p))
        return [{"id": 141}, {"id": 142}] if "UPDATE epic_specs" in q else []

    def fetch_one(self, q, p=None):
        self.sql.append((q, p))
        return {"id": p[2], "initiative_id": IID} if "self_closed" in q else None

    def execute(self, q, p=None):
        self.sql.append((q, p))
        return 1


def _row(title=CODE_AR, **ac_extra):
    return {"id": 371, "initiative_id": IID, "title": title, "raci_snapshot": {
        "acheck": {"kind": "owner", "state": "answered", "milestone_ids": [7], **ac_extra},
        "replan": {"state": "followup", "question_id": 501, "held": [141, 142], "rounds": 1}}}


def _settle_env(monkeypatch, row):
    from initiatives import store
    db = _FakeDB()
    sets: list = []
    snaps: list = []
    released: list = []
    monkeypatch.setattr(oc, "_db", lambda: db)
    monkeypatch.setattr(store, "get_decision", lambda t, d: row if int(d) == 371 else {})
    monkeypatch.setattr(ac, "_set", lambda t, d, a, o: sets.append((a, o)))
    monkeypatch.setattr(store, "update_snapshot", lambda t, d, p: snaps.append(p))
    monkeypatch.setattr(ra, "_release", lambda t, i, st, how, *a: released.append(how))
    return db, sets, snaps, released


def test_settle_row_decides_records_and_releases(monkeypatch):
    db, sets, snaps, released = _settle_env(monkeypatch, _row())
    res = oc.settle_row(T, IID, _row(), how=oc.DELEGATE, words=["قرر إنت"])
    a, outcome = sets[-1]
    assert a["state"] == oc.DECIDED and a["how"] == oc.DELEGATE and a["by"] == "squad"
    assert "left to Squad" in outcome
    brief = [p for q, p in db.sql if "UPDATE epic_specs" in q][0][0]
    assert "DECIDED by Squad" in brief and "do not stop to ask the owner" in brief
    assert released == ["owner_clarity:delegate"] and snaps[-1]["replan"]["state"] == "resolved"
    assert res["state"] == oc.DECIDED and "قلّي إذا بدك غير" in res["line_ar"]


def test_settle_row_drops_on_none(monkeypatch):
    db, sets, snaps, released = _settle_env(monkeypatch, _row(TESTS_AR))
    res = oc.settle_row(T, IID, _row(TESTS_AR), how=oc.NONE, words=["ما عندنا هيك أصلاً"])
    assert sets[-1][0]["state"] == oc.DROPPED and "does not exist" in sets[-1][1]
    brief = [p for q, p in db.sql if "UPDATE epic_specs" in q][0][0]
    assert "DROPPED" in brief and "own tests" in brief
    assert res["state"] == oc.DROPPED
    # already settled → nothing twice
    done = _row(TESTS_AR)
    done["raci_snapshot"]["acheck"]["state"] = oc.DROPPED
    _settle_env(monkeypatch, done)
    assert oc.settle_row(T, IID, done, how=oc.NONE, words=[]) == {}


def test_settle_closes_open_cards_in_place_and_tells_once(monkeypatch):
    _settle_env(monkeypatch, _row())
    monkeypatch.setattr(oc, "open_cards_for", lambda t, i, d: [480])
    closed: list = []
    told: list = []

    async def _close(t, i, ids, en, ar):
        closed.append((ids, ar))
        return ids

    async def _tell(t, ini, items):
        told.append(items)
        return 1
    monkeypatch.setattr(oc, "close_cards", _close)
    monkeypatch.setattr(oc, "tell", _tell)
    from initiatives import execution
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    res = _run(oc.settle(T, INI, _row(), how=oc.CODE, words=[]))
    assert res["closed"] == [480] and closed[0][1].startswith("✅ حسمتها لحالي")
    assert len(told) == 1


def test_close_cards_marks_self_closed_and_edits_copies(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(oc, "_db", lambda: db)
    from initiatives import escalation, step_watch
    from security import audit
    monkeypatch.setattr(audit, "record", lambda *a, **k: 9)
    monkeypatch.setattr(escalation, "cancel_for_decision", lambda *a, **k: None)
    edited: list = []

    async def _cc(t, ids, en, ar):
        edited.append((ids, ar))
        return 1
    monkeypatch.setattr(step_watch, "close_cards", _cc)
    out = _run(oc.close_cards(T, IID, [480], "closed", "تسكّرت"))
    assert out == [480] and edited == [([480], "تسكّرت")]
    q, p = [x for x in db.sql if "self_closed" in x[0]][0]
    assert "status = 'proposed'" in q and "decided_by IS NULL" in q      # owner's row guard
    assert '"reason": "squad_decided"' in p[0]


def _precheck_env(monkeypatch, rows, pq_out):
    from initiatives import approvals, architecture
    asked: list = []
    settled: list = []
    told: list = []
    monkeypatch.setattr(ac, "pending_rows", lambda t, i, m: rows)
    monkeypatch.setattr(ac, "_set", lambda *a: None)
    monkeypatch.setattr(architecture, "project_lang", lambda ini: "ar")

    async def _rw(*a, **k):
        return dict(pq_out)
    monkeypatch.setattr(pq, "rewrite", _rw)

    async def _ask(**kw):
        asked.append(kw)
        return 600 + len(asked)
    monkeypatch.setattr(approvals, "ask_open_question", _ask)

    async def _settle(t, ini, r, **kw):
        settled.append((r["id"], kw["how"]))
        return {"did": r["id"], "line_en": "e", "line_ar": "ع"}
    monkeypatch.setattr(oc, "settle", _settle)

    async def _tell(t, ini, items):
        told.append(items)
        return 1
    monkeypatch.setattr(oc, "tell", _tell)
    return asked, settled, told


def _prow(i, title, kind="owner"):
    return {"id": i, "title": title, "raci_snapshot": {"acheck": {
        "kind": kind, "state": "pending", "milestone_ids": [7],
        "check": {"kind": kind, "routes": [], "idents": [], "tokens": []}}}}


def test_precheck_settles_code_points_and_asks_only_business(monkeypatch):
    card = pq.body(_spec("قديش أقصى خصم؟"), "ar", project="Bakery orders", goal=3)
    asked, settled, told = _precheck_env(
        monkeypatch, [_prow(1, CODE_AR), _prow(2, TESTS_AR), _prow(3, BIZ_AR)],
        {"en": "EN card", "ar": card, "snap": {"plain_q": {}},
         "headline": {"ar": "❓ قديش أقصى خصم؟", "en": "❓ max?"}})
    out = _run(ac.precheck(T, INI, {"id": 7}, {"id": 141, "title": "s", "phase_id": 7}))
    assert settled == [(1, oc.CODE), (2, oc.CODE)]
    assert out == {"hold": True, "assumption": 3, "asked": 601}
    assert len(asked) == 1 and asked[0]["headline"]["ar"] == "❓ قديش أقصى خصم؟"
    assert len(told) == 1 and len(told[0]) == 2                  # ONE message for both


def test_precheck_llm_says_nothing_needs_the_owner(monkeypatch):
    asked, settled, told = _precheck_env(monkeypatch, [_prow(3, BIZ_AR)],
                                         {"decide": {"ar": "قررت", "en": "decided"}, "snap": {}})
    out = _run(ac.precheck(T, INI, {"id": 7}, {"id": 141, "title": "s", "phase_id": 7}))
    assert out == {} and settled == [(3, oc.CODE)] and not asked


def _answer_env(monkeypatch, title, **ac_extra):
    from initiatives import execution, store
    row = {"id": 371, "title": title, "raci_snapshot": {"acheck": {
        "milestone_ids": [7], "state": "asked", **ac_extra}}}
    monkeypatch.setattr(store, "get_decision", lambda t, d: row)
    sets: list = []
    monkeypatch.setattr(ac, "_set", lambda t, d, a, o: sets.append((dict(a), o)))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    started: list = []
    monkeypatch.setattr(ra, "start", lambda **kw: started.append(kw) or {"replan": "queued"})
    settled: list = []
    monkeypatch.setattr(oc, "settle_row", lambda t, i, r, **kw: settled.append(kw["how"]) or {
        "did": 371, "line_en": "e", "line_ar": "ع"})
    monkeypatch.setattr(ac, "_spawn_tell", lambda *a: None)
    return sets, started, settled


def test_delegation_is_decided_never_a_replan(monkeypatch):
    sets, started, settled = _answer_env(monkeypatch, CODE_AR)
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 500, "subject_key": "371"},
                       answer="مش عارف، اعملها انت بالطريقة الأفضل", user_id="u1")
    assert out == {"assumption": 371, "clarity": oc.DELEGATE}
    assert settled == [oc.DELEGATE] and not started


def test_does_not_exist_drops_the_point(monkeypatch):
    sets, started, settled = _answer_env(monkeypatch, TESTS_AR)
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 500, "subject_key": "371"},
                       answer="ما عندنا هيك اختبارات أصلاً", user_id="u1")
    assert out["clarity"] == oc.NONE and settled == [oc.NONE] and not started


def test_unclear_business_point_is_asked_once_more_then_decided(monkeypatch):
    sets, started, settled = _answer_env(monkeypatch, BIZ_AR, asks=1)
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 500, "subject_key": "371"},
                       answer="مش فاهم شو بدك", user_id="u1")
    assert out["clarity"] == "reask" and sets[-1][0]["state"] == ac.PENDING
    assert sets[-1][0]["reask"]["answer"] == "مش فاهم شو بدك" and not started
    sets, started, settled = _answer_env(monkeypatch, BIZ_AR, asks=1 + oc.MAX_FOLLOWUPS)
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 501, "subject_key": "371"},
                       answer="ليش عم تسألني؟", user_id="u1")
    assert out["clarity"] == oc.CODE and settled == [oc.CODE]


def test_a_concrete_answer_keeps_the_replan_path(monkeypatch):
    sets, started, settled = _answer_env(monkeypatch, CODE_AR)
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 500, "subject_key": "371"},
                       answer="it is in the branch service", user_id="u1")
    assert out.get("replan") == "queued" and started and not settled


def test_followup_answers_settle_and_are_capped(monkeypatch):
    from initiatives import execution, store
    st = {"state": "followup", "rounds": 1, "notes": [], "question_id": 477, "answer": "مش فاهم"}
    row = {"title": TESTS_AR, "raci_snapshot": {"replan": st, "acheck": {}}}
    monkeypatch.setattr(store, "get_decision", lambda t, d: row)
    monkeypatch.setattr(ra, "_save", lambda *a: None)
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    got: list = []
    monkeypatch.setattr(oc, "settle_row", lambda t, i, r, **kw: got.append(kw) or {"did": 371})
    monkeypatch.setattr(ac, "_spawn_tell", lambda *a: None)
    q = {"id": 478, "subject_key": "371:1", "raci_snapshot": {"replan_followup": {
        "assumption": 371, "round": 1}}}
    out = ra.on_answer(tenant_id=T, initiative_id=IID, question=q,
                       answer="ما عندنا هيك شي أصلاً", user_id="u1")
    assert out == {"replan": "settled", "clarity": oc.NONE}
    assert got[-1]["words"] == ["مش فاهم", "ما عندنا هيك شي أصلاً"]
    st.update(rounds=oc.MAX_FOLLOWUPS)
    row["title"] = BIZ_AR
    q2 = {**q, "raci_snapshot": {"replan_followup": {"assumption": 371,
                                                     "round": oc.MAX_FOLLOWUPS}}}
    out = ra.on_answer(tenant_id=T, initiative_id=IID, question=q2, answer="10 بالمية",
                       user_id="u1")
    assert out["clarity"] == oc.CODE                         # cap reached → Squad decides


def _run_env(monkeypatch, title, interp, prop):
    from initiatives import approvals, architecture, plan_store, store
    from initiatives import step_bounds_recheck as sbr
    st = {"state": "pending", "question_id": 477, "answer": "مش فاهم", "milestone_ids": [7],
          "held": [141], "rounds": 0, "notes": []}
    rows = [{"id": 371, "title": title, "st": st,
             "raci_snapshot": {"replan": st, "acheck": {"check": {"kind": "owner"}}}}]
    steps = [{"id": 141, "epic_id": 3, "phase_id": 7, "title": "Print the order slip",
              "status": "planned", "brief": "b", "depends_on": []}]
    monkeypatch.setattr(ra, "enabled", lambda t="": True)
    monkeypatch.setattr(ra, "_pending_rows", lambda t, i: rows)
    monkeypatch.setattr(ra, "_steps", lambda t, i: steps)
    monkeypatch.setattr(ra, "_save", lambda *a: None)
    monkeypatch.setattr(ra, "locate", lambda *a, **k: [])
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d, "raci_snapshot": {}})
    monkeypatch.setattr(store, "tenant_repos", lambda t: [{"name": "Bakery API"}])
    monkeypatch.setattr(sbr, "card_ctx", lambda *a, **k: ("Bakery orders", 3))
    monkeypatch.setattr(plan_store, "event", lambda *a: None)
    monkeypatch.setattr(architecture, "project_lang", lambda ini: "ar")
    asked: list = []

    async def _ask(**kw):
        asked.append(kw)
        return 700
    monkeypatch.setattr(approvals, "ask_open_question", _ask)
    settled: list = []

    async def _settle(t, ini, r, **kw):
        settled.append(kw["how"])
        return {"did": 371}
    monkeypatch.setattr(oc, "settle", _settle)
    seq = [interp, prop, prop]
    prompts: list = []

    def llm(system, prompt):
        prompts.append(system)
        return seq.pop(0) if seq else {}
    return asked, settled, llm, prompts


def test_replan_never_asks_the_owner_for_a_class_name(monkeypatch):
    nf = {"found": False, "followup": {"ar": "أي كلاس؟", "en": "which class?"}}
    asked, settled, llm, prompts = _run_env(monkeypatch, CODE_AR,
                                            {"confirms": False, "search": ["Slip"]}, nf)
    out = _run(ra.advance(T, INI, llm=llm))
    assert out == {"replan": "settled", "clarity": oc.CODE} and not asked
    assert ra.SYS_INTERPRET_CLARITY in prompts[0] and ra.SYS_REWRITE_CLARITY in prompts[1]


def test_replan_llm_delegation_settles(monkeypatch):
    asked, settled, llm, _p = _run_env(monkeypatch, BIZ_AR,
                                       {"confirms": False, "intent": "delegate"}, {})
    out = _run(ra.advance(T, INI, llm=llm))
    assert out["clarity"] == oc.DELEGATE and settled == [oc.DELEGATE] and not asked


def test_replan_business_followup_is_plain(monkeypatch):
    nf = {"found": False, "followup": {"ar": "قديش بدك يكون أقصى خصم؟",
                                       "en": "What max discount do you want?"}}
    asked, settled, llm, _p = _run_env(monkeypatch, BIZ_AR, {"confirms": False}, nf)
    out = _run(ra.advance(T, INI, llm=llm))
    assert out["replan"] == "followup" and not settled
    ar = _plain(asked[0]["question_ar"])
    assert "قديش بدك يكون أقصى خصم؟" in ar and "class" not in ar
    assert asked[0]["headline"]["ar"]


def test_clarify_lets_unclear_replies_reach_the_answer_path(monkeypatch):
    from initiatives import clarify, store
    monkeypatch.setattr(store, "may_decide", lambda d, u: True)

    async def _cls(*a, **k):
        return {"intent": "question", "source": "floor"}
    monkeypatch.setattr(clarify, "classify", _cls)
    dec = {"id": 9, "status": "proposed", "subject_kind": "replan", "title": "q"}
    assert _run(clarify.clarify_decision_reply(tenant_id=T, ini=INI, dec=dec,
                                               text="ليش عم تسألني هالشي؟", user_id="u1",
                                               lang="ar", where="card")) is None
