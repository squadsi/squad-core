"""Repro loop (Example, 2026-11-03 04:31–04:37 UTC, synthetic replay): a repeat UI bug
request was diagnosed three times and the customer was asked for the page URL TWICE —
once before he sent it and again after a clarifier «نعم». Fix:
  * evidence (URL / screenshot / steps / HAR) is collected from the whole request series;
    an item already provided is never asked for;
  * ONE diagnosis run per series unless new evidence arrived, ONE evidence ask max;
    a failed run with evidence given continues the normal fix pipeline (report attached,
    uncertainty stated in the PR) unless the owner asked for proof first;
  * no re-run after a clarifier "yes" when nothing changed; 🔬 progress once per run;
    final message in the shared card layout; WHY reproduction failed in report + Ops.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from v2 import memory_health as mh
from v2 import memory_wiring as mw
from v2 import prior_attempts as pa
from v2.runtime_diag import engine, intake, report, wiring


@pytest.fixture(autouse=True)
def _legacy_repeat_flow(monkeypatch):
    """These tests pin the pre-2026-11-03 repeat flow (card / stop+ask / diagnoser) = the
    repeat-never-block off rollback path; the default is tested in test_repeat_never_block."""


URL = "https://panel.example-academy.test/courses/course/402/reports"
SLACK_URL = f"<{URL}|panel.example-academy.test/courses/course/402/reports>"
T1 = ("المشكلة الاساسية لم تحل حتى الان !\nصفحة التقرير التي يجب ان تظهر محتويات الدورة تظهر دائما\n"
      "جاري التحميل...\nولا يتم اظهار اي شيئ")
TEN = "tenant_synthetic_rl"


def _r():
    pr = {"url": "https://github.com/Acme/Panel/pull/73", "repo": "Acme/Panel", "number": 73,
          "files": [{"f": "src/app/courses/report.component.ts"}]}
    att = SimpleNamespace(spec_id="spec_prev", ref="S-PREV", message="table of course contents", followup=T1,
                          prs=[pr], outcome="unverified")
    return SimpleNamespace(force_repro=True, symptoms=["جاري التحميل"], attempts=[att], followup_of="spec_prev",
                           followup_ref="S-PREV", stop_ask=True, decision="stop_ask", counted=4, ordinal=5,
                           unverified=3, failed=1)


class _Events:
    """In-memory pipeline_events(kind='memory') for series_runs."""

    def __init__(self):
        self.rows = []

    def record(self, subsystem, op, **kw):
        d = dict(kw.get("detail") or {})
        d["op"] = op
        self.rows.append({"stage": subsystem, "tenant_id": kw.get("tenant_id"), "detail": d})

    def fetch(self, sql, args):
        ten, key = args
        return [{"detail": json.dumps(r["detail"])} for r in self.rows
                if r["stage"] == "repeat" and r["tenant_id"] == ten and r["detail"].get("series") == key
                and r["detail"]["op"] in ("runtime_diag", "series_answered")]


class _SM:
    def __init__(self):
        self.sessions = {}

    def update(self, sid, data=None, **kw):
        s = self.sessions.setdefault(sid, {"id": sid, "data": {}})
        s["data"] = {**(s.get("data") or {}), **(data or {})}

    def get_session_by_id(self, sid):
        return self.sessions.get(sid)


class _Orch:
    def __init__(self):
        self.sent = []

    def _get_user_projects(self, phone, tenant_id):
        return {"p1": {"id": "p1", "repos": {"a": "Acme/Panel"}}}

    async def wa_send(self, phone, text, channel, chat_id):
        self.sent.append(text)


class _FakeDiag:
    """Mimics the engine: no URL anywhere → no_url ask; a URL it cannot map → route_mapping."""

    def __init__(self):
        self.calls = []

    async def __call__(self, **kw):
        self.calls.append(kw)
        paths = intake.url_paths([kw["text"]] + list(kw.get("prior_texts") or []))
        if not paths:
            return {"outcome": "needs_evidence", "why": "no URL", "fail_stage": "no_url",
                    "fail_why": {"en": "no page URL", "ar": "ما في رابط صفحة"},
                    "ask": ["the page URL (copy it from the browser address bar)"]}
        return {"outcome": "needs_evidence", "unmapped_paths": paths, "fail_stage": "route_mapping",
                "fail_why": {"en": f"I couldn't map {paths[0]} to a page of the app's code",
                             "ar": f"ما قدرت اربط {paths[0]} بصفحة بكود التطبيق"},
                "ask": ["a screenshot of the page plus the browser console"]}


@pytest.fixture
def env(monkeypatch):
    ev, sm, orch, diag = _Events(), _SM(), _Orch(), _FakeDiag()
    monkeypatch.setattr(engine, "mode", lambda tenant_id="": "on")
    monkeypatch.setattr(engine, "diagnose_frontend", diag)
    monkeypatch.setattr(mh, "record", ev.record)
    monkeypatch.setattr(mh, "error", lambda *a, **k: None)
    monkeypatch.setattr(report, "upload_shots", lambda rep, key: {})
    seen = {}

    async def _checkout(tenant_id, projects, run_dir, prefer=None):
        seen["prefer"] = prefer
        return {"Panel": "/nonexistent"}
    monkeypatch.setattr(wiring, "_checkout", _checkout)
    monkeypatch.setattr(wiring, "_db_fetch", ev.fetch)
    monkeypatch.setenv("SQ_RUNTIME_DIAG_ROOT", "/tmp/rd-test-rl")
    return SimpleNamespace(ev=ev, sm=sm, orch=orch, diag=diag, seen=seen)


def _run(env, sid, text, session):
    env.sm.sessions[sid] = session
    return asyncio.run(wiring.run_for_repeat(env.orch, sid=sid, session=session, text=text, r=_r(), phone="p",
                                             channel="slack", chat_id="D1", tenant_id=TEN, lang="ar",
                                             session_manager=env.sm))


def _p(card):
    from chat import card_layout as cl
    return cl.strip_bidi(card)


def _progress(sent):
    return [s for s in sent if s.startswith("🔬 قبل أي تعديل جديد")]


def test_exact_sequence_url_asked_once_then_proceed_then_no_rerun(env):
    # 1) repeat bug request, no URL → ONE run, ONE ask (the URL), shared card layout
    s1 = {"id": "clar_1", "data": {"original_text": T1}, "messages": [{"role": "user", "text": T1}]}
    d1 = _run(env, "clar_1", T1, s1)
    assert d1["decision"] == "ask"
    assert "رابط الصفحة بالضبط" in _p(d1["card"]) and "شو صار:" in _p(d1["card"])
    assert len(env.diag.calls) == 1 and len(_progress(env.orch.sent)) == 1
    # 2) the owner sends the exact URL (answer of the repeat-guard clarification)
    s2 = {"id": "clar_2", "data": {"original_text": T1, "repeat_guard": {"origin_sid": "clar_1"},
                                   "clarification_history": [{"round": 1, "answer": SLACK_URL}]}}
    t2 = T1 + "\n\nإجابة العميل على سؤال التكرار / customer's answer: " + SLACK_URL
    d2 = _run(env, "clar_2", t2, s2)
    assert len(env.diag.calls) == 2                       # new evidence → one more run
    assert len(_progress(env.orch.sent)) == 2             # 🔬 once per run
    kw = env.diag.calls[-1]
    assert "/courses/course/402/reports" in intake.url_paths([kw["text"]] + kw["prior_texts"])
    assert d2["decision"] == "proceed_uncertain"          # URL given → don't block
    assert "رابط الصفحة" not in _p(d2["card"])            # never the same ask again
    assert "ما قدرت اربط /courses/course/402/reports" in _p(d2["card"])   # WHY in one plain line
    assert "PR" in _p(d2["card"])
    rep2 = env.sm.sessions["clar_2"]["data"][report.SESSION_KEY]
    assert rep2["uncertain"] is True and rep2["fail_stage"] == "route_mapping"
    assert "NOT PROVEN" in report.prompt_block(rep2) and "route_mapping" in report.prompt_block(rep2)
    assert "Cause not proven" in report.pr_section(rep2)
    # Ops: why it failed is recorded
    runs = [r["detail"] for r in env.ev.rows if r["detail"]["op"] == "runtime_diag"]
    assert [r["fail_stage"] for r in runs] == ["no_url", "route_mapping"]
    assert runs[0]["asked"] == ["url"] and runs[1]["asked"] == []
    # 3) clarifier "I understood … correct?" → «نعم»: the re-entered text lost the URL
    #    (follow-up wrapping truncates) — nothing new → NO re-run, NO ask, NO 🔬 line
    s3 = {"id": "clar_3", "data": {"original_text": T1}, "messages": [{"role": "user", "text": T1}]}
    d3 = _run(env, "clar_3", T1, s3)
    assert d3 == {"decision": "proceed_uncertain", "card": "", "skipped": True}
    assert len(env.diag.calls) == 2 and len(_progress(env.orch.sent)) == 2
    assert not any("رابط الصفحة" in s for s in env.orch.sent[2:])
    assert any(r["detail"]["op"] == "runtime_diag_skip" for r in env.ev.rows)


def test_prior_attempt_repos_are_checked_out_first(env):
    s1 = {"id": "c", "data": {}}
    _run(env, "c", T1, s1)
    assert env.seen["prefer"] == ["acme/panel"]


def test_new_evidence_after_failed_run_reruns_once(env):
    s1 = {"id": "a1", "data": {}}
    _run(env, "a1", T1 + "\n" + URL, s1)
    assert len(env.diag.calls) == 1
    _run(env, "a2", T1 + "\n" + URL, {"id": "a2", "data": {}})     # same evidence → skip
    assert len(env.diag.calls) == 1
    _run(env, "a3", T1 + "\n" + URL + "\nscreenshot.png", {"id": "a3", "data": {}})   # new → run
    assert len(env.diag.calls) == 2


# ── pure pieces ──────────────────────────────────────────────────────────

def test_plan_decision_table():
    no_url = {"outcome": "needs_evidence", "ask": ["the page URL (copy it from the browser address bar)"]}
    unmapped = {"outcome": "needs_evidence", "ask": ["a screenshot of the page plus the browser console"]}
    empty = {"url": [], "screenshot": False, "steps": False, "har": False}
    with_url = {**empty, "url": ["/courses/course/402/reports"]}
    assert wiring.plan_decision(no_url, ev=empty, asked=[], proof_first=False) == ("ask", ["url"])
    assert wiring.plan_decision(no_url, ev=with_url, asked=[], proof_first=False) == ("proceed_uncertain", [])
    assert wiring.plan_decision(unmapped, ev=with_url, asked=["url"], proof_first=False) == ("proceed_uncertain", [])
    # owner explicitly wants proof first: ONE different item, never the URL he gave
    assert wiring.plan_decision(no_url, ev=with_url, asked=[], proof_first=True) == ("ask", ["screenshot"])
    assert wiring.plan_decision(unmapped, ev=with_url, asked=["screenshot"], proof_first=True) == \
        ("proceed_uncertain", [])
    assert wiring.plan_decision({"outcome": "fixed_verified"}, ev=empty, asked=[], proof_first=False) == \
        ("proceed", [])


def test_evidence_from_series_and_link_filtering(monkeypatch):
    monkeypatch.setenv("APP_URL", "https://squad.example.com")   # this instance's own links are not a page
    ev = intake.evidence([SLACK_URL, "https://github.com/Acme/Panel/pull/72", "https://squad.example.com/x/y"])
    assert ev["url"] == ["/courses/course/402/reports"]
    assert intake.evidence(["https://github.com/Acme/Panel/pull/72"])["url"] == []
    assert intake.evidence(["هي الصورة [image: shot.png]"])["screenshot"] is True
    assert intake.evidence(["خطوات: افتح الدورة ثم التقارير"])["steps"] is True
    assert intake.evidence(["1. إجمالي عدد الفيديوهات\n2. إجمالي الأنشطة"])["steps"] is False
    assert intake.proof_first(["أثبتلي السبب قبل ما تعدل"]) and not intake.proof_first([T1])
    m = intake.merge({"url": [], "screenshot": False}, {"url": ["/a/b"], "har": True})
    assert m["url"] == ["/a/b"] and m["har"] is True
    assert intake.evidence_sig(m) == intake.evidence_sig(intake.merge(m, {}))


def test_series_texts_follow_the_origin_chain():
    sm = _SM()
    sm.sessions["o"] = {"id": "o", "data": {"clarification_history": [{"answer": SLACK_URL}]},
                        "messages": [{"role": "user", "text": T1}, {"role": "assistant", "text": "🔬 رابط؟"}]}
    cur = {"id": "c", "data": {"repeat_guard": {"origin_sid": "o"}}}
    texts = wiring.series_texts(text="نعم", session=cur, r=_r(), get_session=sm.get_session_by_id)
    assert "نعم" in texts and SLACK_URL in texts and T1 in texts
    assert not any(t.startswith("🔬") for t in texts)      # Squad's own lines are not evidence


class _FakeRT:
    def __init__(self, root, fw):
        self.index = {}

    def component_chain(self, p):
        return {"matched": False, "components": [], "routes": []}

    def find_by_text(self, q):
        return []

    def all_paths(self):
        return []

    def resolve(self, p):
        return {"params": {}}


def test_engine_says_route_mapping_not_no_url(monkeypatch):
    monkeypatch.setattr(engine.ui_tree, "detect", lambda d: {"framework": "angular", "version": "21"})
    monkeypatch.setattr(engine.ui_tree, "RouteTable", _FakeRT)
    d = engine.Diagnoser(text=T1 + "\n" + SLACK_URL, repos={"Panel": "/x"}, run_dir="/tmp/rd-rl-eng")
    assert d.locate() is None
    assert d.report["fail_stage"] == "route_mapping"
    assert "/courses/course/402/reports" in d.report["fail_why"]["ar"]
    assert all("url" not in a.lower() for a in d.report["ask"])
    d2 = engine.Diagnoser(text=T1, repos={"Panel": "/x"}, run_dir="/tmp/rd-rl-eng2",
                          prior_texts=["https://github.com/Acme/Panel/pull/72"])
    assert d2.locate() is None and d2.report["fail_stage"] == "no_url"


def test_engine_unreproduced_stage_classification():
    d = engine.Diagnoser(text="x", repos={}, run_dir="/tmp/rd-rl-eng3")
    d._classify_unreproduced({"summary": {"final_url": "http://f/login?next=/courses"}}, [{"path": "/a"}], [])
    assert d.report["fail_stage"] == "auth"
    d._classify_unreproduced({"summary": {}}, [{"path": "/a"}], [])
    assert d.report["fail_stage"] == "mock"
    d._classify_unreproduced({"summary": {}, "confirmed": "not_reproduced"}, [{"path": "/a"}], [{"path": "/a"}])
    assert d.report["fail_stage"] == "not_reproduced"


def test_layout_card_never_repeats_a_given_item_and_uses_shared_layout():
    rep = {"outcome": "needs_evidence", "unmapped_paths": ["/courses/course/402/reports"],
           "fail_why": {"ar": "ما قدرت اربط /courses/course/402/reports بصفحة", "en": "couldn't map"}}
    ask = report.layout_card(rep, "ar", decision="ask", ask=["screenshot"])
    ask = _p(ask)
    assert "لقطة شاشة" in ask and "رابط الصفحة" not in ask and "شو صار:" in ask
    en = report.layout_card(rep, "en", decision="proceed_uncertain")
    assert "What happened:" in en and "couldn't map" in en and "not proven" in en


def test_ops_counts_bucket_fail_stage():
    rows = [{"outcome": "needs_evidence", "infra": "", "mode": "on", "ok": True, "fail_stage": "route_mapping",
             "n24": 2, "n14": 3, "last_age_s": 5},
            {"outcome": "not_runnable", "infra": "", "mode": "on", "ok": True, "fail_stage": "build",
             "n24": 1, "n14": 1, "last_age_s": 9}]
    c = mh.runtime_diag_counts(rows)
    assert c["fail_stages"]["route_mapping"] == {"n24": 2, "n14": 3}
    assert c["fail_stages"]["build"]["n24"] == 1
