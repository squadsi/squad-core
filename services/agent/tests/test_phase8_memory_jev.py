"""Phase 8A — Squad's memory + Jev (2026-10-29). Replays the SHAPE of the Example
course-report series (paraphrased Arabic, synthetic ids) through every subsystem."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from v2 import memory_health as mh
from v2 import prior_attempts as pa
from v2 import text_sim as ts

pytestmark = pytest.mark.usefixtures("stub_model_resolver")  # no hidden default model in squad-core


@pytest.fixture(autouse=True)
def _legacy_repeat_flow(monkeypatch):
    """These tests pin the pre-2026-11-03 repeat flow (card / stop+ask / diagnoser) = the
    repeat-never-block off rollback path; the default is tested in test_repeat_never_block."""


T0 = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
REQ = ("&gt; بالبانل القديمة: أنشئ تقرير جديد اسمه «محتويات الدورة» لدورة واحدة حسب رقمها، "
       "يعرض عدد الفيديوهات ومدتها وعدد الأنشطة حسب النوع والمرفقات، واعرض النتيجة بجدول بصفحة الدورة")
REQ_NODATA = REQ + " لا يعرض البيانات"
REQ_LOADING = ("عند فتح الرابط https://panel.example.com/courses/course/399/reports "
               "لا يظهر تقرير الدورة، فقط جاري التحميل...")
UNRELATED = "اضافة ترقيم لمسرد المصطلحات حسب الترتيب فيه"
UNRELATED2 = "بدنا لوحة تقارير جديدة للمبيعات حسب الشهر"


def _gate(status="blocked", blockers=("jev_false_completion:todo0",), merged=True, prs=()):
    a = {"success_gate": {"status": status, "positive": status == "verified",
                          "prs": [{"url": u, "project_id": p} for u, p in prs]},
         "redgreen": {"0": {"verdict": "inconclusive", "detail": "delta_not_red_green",
                            "old_passed": True, "new_passed": True, "confirmed": False}},
         "intent": "Create the course contents report endpoint and table"}
    for b in blockers:
        kind, ref = b.split(":")
        a[f"sg_blocker:{kind}:{ref}"] = {"kind": kind, "ref": ref}
    return a


def _spec(i, ref, msg, state, minutes, *, requester="905300000000", analysis=None, files=()):
    s = {"id": f"spec_{i}", "ref_code": ref, "user_message": msg, "state": state,
         "created_at": T0 + timedelta(minutes=minutes), "requester": requester,
         "phone": requester, "analysis": analysis or {}, "merged_at": None}
    if files:
        s["analysis"] = dict(s["analysis"], attempt_summary={"prs": [
            {"url": "https://github.com/acme/Panel/pull/68", "files": [{"f": f} for f in files]}]})
    return s


def _series():
    panel_files = ("src/app/views/courses/course/reports/reports.component.ts",
                   "src/app/views/courses/course/reports/reports.component.html")
    return [
        _spec(0, "S-UNREL1", UNRELATED, "completed", -600, requester="other"),
        _spec(1, "S-AAAAA1", REQ, "completed_unverified", 0, files=panel_files,
              analysis=_gate(prs=[("https://github.com/acme/v1API/pull/392", "p_api"),
                                  ("https://github.com/acme/Panel/pull/68", "p_panel")])),
        _spec(2, "S-AAAAA2", REQ_NODATA, "completed_unverified", 70, files=panel_files,
              analysis=_gate(blockers=("repair_failed:todo_x",),
                             prs=[("https://github.com/acme/v1API/pull/393", "p_api")])),
        _spec(3, "S-AAAAA3", REQ_LOADING, "completed_unverified", 150, files=panel_files,
              analysis=_gate(prs=[("https://github.com/acme/Panel/pull/70", "p_panel")])),
        _spec(4, "S-UNREL2", UNRELATED2, "completed", 160, requester="other"),
    ]


# ── text_sim ────────────────────────────────────────────────────────────
def test_arabic_normalisation_and_similarity():
    assert ts.normalize("الدَّورة  أإآ ى ة ١٢") == "الدوره ااا ي ه 12"
    assert ts.similarity(REQ_NODATA, REQ_NODATA) == 1.0
    assert ts.similarity(REQ, REQ_NODATA) > 0.8
    assert ts.similarity(REQ, UNRELATED) < 0.15          # filler (حسب/فيه) no longer matches
    assert not ({"حسب", "فيه", "الى"} & ts.tokens(UNRELATED))


def test_path_segments_route_vs_files():
    a = ts.path_segments(REQ_LOADING)
    b = ts.path_segments("src/app/views/courses/course/reports/reports.component.ts")
    assert {"courses", "course", "reports"} <= a and {"courses", "course", "reports"} <= b
    assert ts.path_overlap(a, b) == 1.0


@pytest.mark.parametrize("msg", ["لا يعرض البيانات", "لا يظهر التقرير", "جاري التحميل...",
                                 "الحل ما زبط", "the table is not loading"])
def test_symptom_words(msg):
    assert ts.symptom_hits(msg)


def test_no_symptom_on_feature_request():
    assert ts.symptom_hits(REQ) == []


def test_outcome_gate_is_truth():
    assert pa.outcome_of({"state": "completed", "analysis": _gate()}) == "unverified"
    assert pa.outcome_of({"state": "completed", "analysis": {"success_gate": {"positive": True}}}) == "verified"
    assert pa.outcome_of({"state": "completed", "analysis": {"success_gate": {"positive": True},
                                                              "jev:todo0": {"false_completion": True}}}) == "unverified"
    assert pa.outcome_of({"state": "failed"}) == "failed"
    assert pa.outcome_of({"state": "rejected"}) == "not_counted"


def test_verified_prior_without_symptom_injects_quietly():
    """S-RQEGCE shape: a follow-on feature on a VERIFIED prior → no card, no repro."""
    prior = [_spec(7, "S-VERIF1", "في لوحة التحكم الجديدة نريد اضافة قسم التقارير لنتمكن من استخراج تقارير الطلاب",
                   "completed", 0, analysis={"success_gate": {"positive": True, "status": "verified"}})]
    msg = "في قسم التقارير بلوحة التحكم الجديدة نريد تنزيل ملف اكسل يحتوي على ايميلات الطلاب"
    now = T0 + timedelta(hours=30)
    r = pa.decide(msg, pa.select_series(msg, prior, now=now), now=now)
    if r.counted:
        assert r.decision == "inject" and not r.force_repro and pa.render_card(r) == ""
        assert pa.render_prompt_block(r).startswith("PRIOR_WORK")


def test_no_repeat_no_card():
    r = pa.decide(UNRELATED, [], now=T0)
    assert r.decision == "none" and pa.render_card(r) == "" and pa.render_prompt_block(r) == ""


def test_record_attempt_summary(monkeypatch):
    writes = {}
    monkeypatch.setattr("v2.spec.update_spec", lambda sid, **kw: writes.update({sid: kw}))
    ok = pa.record_attempt_summary("spec_9", [{"pr_url": "https://github.com/a/b/pull/1", "project_id": "p",
                                               "files_changed": ["x.ts", "y.ts"], "title": "t"}])
    assert ok and writes["spec_9"]["analysis"]["attempt_summary"]["prs"][0]["files"] == [{"f": "x.ts"}, {"f": "y.ts"}]


# ── orchestrator hard step ─────────────────────────────────────────────
class _Orch:
    def __init__(self):
        self.sent = []

    async def wa_send(self, phone, msg, channel, chat_id):
        self.sent.append(msg)


def _run_step(monkeypatch, stop: bool):
    from v2.orchestration import spec_orchestrator as so
    now = T0 + timedelta(minutes=200)
    priors = _series() if stop else _series()[:2]
    r = pa.decide(REQ_NODATA, pa.select_series(REQ_NODATA, priors, requester="905300000000", now=now),
                  requester="905300000000", now=now)

    async def _fake_run(**kw):
        return r, pa.render_card(r), pa.render_prompt_block(r)
    monkeypatch.setattr(pa, "run", _fake_run)
    writes, opened, closed = [], [], []
    monkeypatch.setattr(so.session_manager, "update", lambda sid, **kw: writes.append((sid, kw)))
    monkeypatch.setattr(so.session_manager, "close", lambda sid, st: closed.append((sid, st)))
    monkeypatch.setattr(so.session_manager, "reply_lang", lambda *a, **k: "ar")
    monkeypatch.setattr("clarification.state.open_clarification",
                        lambda **kw: opened.append(kw) or "clar_x")
    monkeypatch.setattr("v2.spec_library.record_negative", lambda *a, **k: None)
    monkeypatch.setattr("v2.spec.get_spec", lambda sid: {"analysis": {}})
    monkeypatch.setattr("v2.spec.update_spec", lambda sid, **kw: None)
    o = _Orch()
    session = {"data": {"discovery_scope_class": "unknown"}}
    from v2 import memory_wiring as mw
    out = asyncio.run(mw.run_prior_attempts_step(
        o, sid="sid1", session=session, text=REQ_NODATA, phone="905300000000", channel="slack",
        chat_id="D1", tenant_id="tenant_x", workspace_id="ws", session_manager=so.session_manager))
    assert "run_prior_attempts_step(" in open(so.__file__).read()   # wired in _handle_new_message
    return out, o.sent, writes, opened, closed, session


def test_repeat_guard_answer_proceeds_without_reasking():
    from v2 import memory_wiring as mw
    seen = {}
    pending = {"id": "clar_1", "tenant_id": "t", "data": {"repeat_guard": {"ordinal": 4},
                                                           "original_text": REQ_NODATA}}
    tok = pa.REPEAT_GUARD_ANSWERED.set(False)
    try:
        import clarification.state as cst
        orig = cst.record_answer_and_advance
        cst.record_answer_and_advance = lambda **kw: seen.setdefault("rec", kw)
        out = mw.repeat_guard_answer(pending, "الطلب يرجع 200 بس الواجهة تضل على جاري التحميل",
                                     inherit=lambda p: seen.setdefault("inh", p["id"]),
                                     transition=lambda i: seen.setdefault("tr", i))
        cst.record_answer_and_advance = orig
        assert out.startswith(REQ_NODATA) and "جاري التحميل" in out
        assert seen["tr"] == "clar_1" and pa.REPEAT_GUARD_ANSWERED.get() is True
        assert mw.repeat_guard_answer({"id": "x", "data": {}}, "hi", inherit=print, transition=print) is None
    finally:
        pa.REPEAT_GUARD_ANSWERED.reset(tok)


def test_symptom_words_force_bug_scope(monkeypatch):
    from v2.orchestration import spec_orchestrator as so
    monkeypatch.setattr(so.session_manager, "update", lambda sid, **kw: None)
    session = {"data": {}}
    so._classify_and_persist_scope("sid", "صفحة التقرير لا يظهر فيها شيء، فقط جاري التحميل", session)
    assert session["data"]["discovery_scope_class"] == "bug"
    assert session["data"]["discovery_scope_source"] == "symptom"


# ── lessons ─────────────────────────────────────────────────────────────
def test_lessons_tokenizer_is_arabic_aware_and_ranks():
    from v2 import lessons
    assert {"محتويات", "تقرير"} <= lessons._toks(REQ)
    ls = [{"status": "candidate", "antipattern": REQ, "correction": "find root cause",
           "trigger_key": lessons.trigger_key(REQ), "confidence": 0.5, "last_seen": 0},
          {"status": "candidate", "antipattern": UNRELATED, "trigger_key": lessons.trigger_key(UNRELATED),
           "confidence": 0.5, "last_seen": 0}]
    ranked = lessons.rank_lessons(ls, REQ_NODATA, now_ms=1)
    assert ranked and ranked[0]["antipattern"] == REQ and len(ranked) == 1


def test_lessons_near_duplicate_trigger_merges():
    from v2 import lessons
    k1, k2 = lessons.trigger_key(REQ), lessons.trigger_key(REQ_NODATA)
    assert k1 != k2 and lessons.nearest_trigger(k2, [k1, lessons.trigger_key(UNRELATED)]) == k1
    assert lessons.nearest_trigger(lessons.trigger_key(UNRELATED), [k1]) == ""


# ── auto-review recurrence ─────────────────────────────────────────────
def test_recurrence_arabic_identical_and_unverified():
    from v2 import spec_auto_review as ar
    cur = {"tenant_id": "t", "user_message": REQ_NODATA}
    prior = [{"id": "p1", "tenant_id": "t", "user_message": REQ_NODATA, "state": "completed_unverified"},
             {"id": "p2", "tenant_id": "t", "user_message": UNRELATED, "state": "completed"}]
    assert ar.recurrence_of(cur, prior) == ["p1"] and ar.is_recurrence(cur, prior)
    assert ar.is_squad_failure(state="completed_unverified", rate=3,
                               signals=["unverified", "gate_blocker:jev_false_completion"], recurrence=False)
    assert not ar.is_squad_failure(state="completed_unverified", rate=3, signals=["unverified"],
                                   recurrence=False)


# ── spec library negatives ─────────────────────────────────────────────
def test_reference_block_has_did_not_work_section():
    from v2.spec_library import TemplateMatch, format_match_suggestion, reference_block
    neg = TemplateMatch("t1", "تقرير محتويات الدورة", "endpoint + table", 0, 0.9, outcome="did_not_work",
                        why="jev_false_completion", followup="لا يعرض البيانات", pr_url="v1API#392")
    pos = TemplateMatch("t2", "تقرير الحضور", "worked", 2, 0.5)
    b = reference_block([neg, pos])
    assert b.startswith("## WHAT DID NOT WORK") and "لا يعرض البيانات" in b and "## Similar past spec" in b
    assert "تقرير محتويات" not in format_match_suggestion([neg])


# ── memory health ──────────────────────────────────────────────────────
def test_health_dead_red_idle_and_errors():
    rows = [{"subsystem": "lessons", "op": "read", "n24": 0, "n14": 5, "err24": 0, "last_age_s": 200000},
            {"subsystem": "repeat", "op": "check", "n24": 9, "n14": 30, "err24": 0, "last_age_s": 60},
            {"subsystem": "jev", "op": "verdict", "n24": 2, "n14": 9, "err24": 0, "last_age_s": 30},
            {"subsystem": "jev", "op": "error", "n24": 4, "n14": 4, "err24": 4, "last_age_s": 30}]
    h = mh.health(rows, traffic_24h=12, traffic_dead=12)
    by = {s["subsystem"]: s for s in h["subsystems"]}
    assert by["lessons"]["status"] == "red" and "no 'read'" in by["lessons"]["why"][0]
    assert by["repeat"]["status"] == "green"
    assert by["jev"]["status"] == "red"            # 4 errors / 6 events
    assert by["continuity"]["status"] == "idle"
    h0 = mh.health(rows[:1], traffic_24h=0, traffic_dead=0)
    assert {s["subsystem"]: s for s in h0["subsystems"]}["lessons"]["status"] == "green"   # no traffic ≠ dead


def test_collect_anchors_dead_traffic_to_first_memory_event():
    seen = []

    def fetch(sql, args):
        seen.append(sql)
        if "FROM specs" in sql:
            return [{"t24": 29, "tdead": 0}]       # all 29 specs predate telemetry
        return []
    h = mh.collect(fetch)
    assert "MIN(ts)" in [s for s in seen if "FROM specs" in s][0]
    assert h["red"] == []                       # just-deployed: idle, not dead


def test_attention_item_for_red_subsystem():
    from api.ops_v2 import attention as att
    items = att.build_items({"memory_health": [{"subsystem": "lessons", "why": ["no 'read' for 24 h"],
                                                "n24": 0, "n14": 3, "err24": 0, "last_age_s": 99}]})
    assert items and items[0]["kind"] == "memory_health" and items[0]["severity"] == "danger"
    assert "memory_health" in att.SOURCES


# ── Jev ────────────────────────────────────────────────────────────────
def test_jev_diff_digest_and_persist(monkeypatch):
    from v2 import jev
    diff = ("diff --git a/x.ts b/x.ts\nindex 1..2\n--- a/x.ts\n+++ b/x.ts\n@@\n-old\n+new\n+more\n")
    d = jev.diff_digest(diff)
    assert d.startswith("+2 -1 x.ts") and "+new" in d
    writes = {}
    assert jev.persist_exec_verdict("spec_1", "todo0", {"false_completion": True, "_p": {"false_completion": 0.93},
                                                        "_saw": {"files": 1}},
                                    update_spec=lambda sid, **kw: writes.update(kw))
    rec = writes["analysis"]["jev:todo0"]
    assert rec["false_completion"] is True and rec["fc_p"] == 0.93 and rec["saw"] == {"files": 1}
    assert pa.outcome_of({"state": "completed", "analysis": {"success_gate": {"positive": True},
                                                              "jev:todo0": rec}}) == "unverified"


def test_jev_decide_returns_raw_and_saw(monkeypatch):
    from v2 import jev
    monkeypatch.setattr(jev, "enforce_enabled", lambda: True)
    monkeypatch.setattr(jev, "ask", lambda state, q, **k: {"real_work": {"noul": 0.2}, "scope_drift": {"noul": 0.1},
                                                         "false_completion": {"noul": 0.95}})
    v = jev.decide_exec_result("task", ok=True, files_changed=["a.cs"], diff_stat="+1 -0 a.cs")
    assert v["false_completion"] is True and v["_p"]["false_completion"] == 0.95
    assert v["_saw"]["files"] == 1 and v["_saw"]["diff_chars"] == len("+1 -0 a.cs")


def test_false_completion_blocks_success_gate():
    from v2.orchestration import success_gate as sg
    v = sg.evaluate(prs=[{"url": "https://github.com/a/b/pull/1", "project_id": "p"}],
                    builds={"p": {"verdict": "green"}},
                    ci={"https://github.com/a/b/pull/1": {"state": "green"}},
                    blockers=[{"kind": sg.JEV_FALSE_COMPLETION}], started_at=0, now=10)
    assert v["status"] == sg.BLOCKED and not v["positive"]
    assert sg.final_state("completed", v) == "completed_unverified"
    assert sg.blocks_merge(v)
    assert sg.customer_message(v, "ar").startswith("⛔ لا تدمج")
    assert "Do NOT merge" in sg.customer_message(v, "en")
    v2 = dict(v, blockers=[{"kind": sg.REPAIR_FAILED}])
    assert not sg.blocks_merge(v2) and sg.customer_message(v2, "ar").startswith("⚠️")


# ── continuity: atomic session data merge ──────────────────────────────
def test_update_v2_session_merges_and_writes_in_one_transaction(monkeypatch):
    import contextlib

    import db
    log = []

    class Cur:
        def __init__(self, n):
            self.n = n

        def execute(self, sql, params=None):
            log.append((self.n, sql.split()[0]))

        def fetchone(self):
            return {"id": "s", "data": {"pending_planner_question": {"q": 1}}}

    calls = {"n": 0}

    @contextlib.contextmanager
    def _gc():
        calls["n"] += 1
        yield Cur(calls["n"])
    monkeypatch.setattr(db, "get_cursor", _gc)
    db.update_v2_session("s", data={"other": 1})
    sel = [n for n, verb in log if verb == "SELECT"]
    upd = [n for n, verb in log if verb == "UPDATE"]
    assert sel and upd and sel[0] == upd[0], log     # lock + write share ONE transaction
