"""sq-card-1121 (owner 2026-11-21): the Slack card of the Advisor follow-up (superagent#58 · v1API#461).

Built from that card: a result verdict sent while the journey + CI still ran, MSA lines inside a Levantine card,
«waiting for CI» next to «the repo has no checks», «الفريق» next to «Squad», «build/CI still running» with the build
check off, a page recommendation for a back-end + agent change, and the acceptance line as its own post.
"""
import asyncio
import re
import time
from datetime import datetime, timezone

import pytest

from v2 import card_sentences as cs
from v2 import fixed_sentences as fx
from v2 import owner_gate as og
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import result_card as rc
from v2.orchestration import result_settle as rs
from v2.orchestration import success_gate as sg


@pytest.fixture(autouse=True)
def _legacy_hold_wording(monkeypatch):
    """Pins the hold wording before pr-hold-no-chores (2026-11-22; the new wording: test_pr_quality_2026_11_22)."""


SA = "https://github.com/Example-Academy/superagent/pull/58"
V1 = "https://github.com/Example-Academy/v1API/pull/461"
NOW_ISO = datetime.now(timezone.utc).isoformat()
NOB = {"base": "main", "state": "not_on_base", "branches": [], "workflows": 1}

# the gate exactly as finalize stored it at 18:08 (v1API's CI pending, superagent without CI on main)
GATE_1808 = {"status": "awaiting_ci", "positive": False, "reasons": ["awaiting_ci"], "lang": "ar", "phone": "9053",
             "channel": "slack", "chat_id": "D0AQ", "failing": [],
             "prs": [{"url": SA, "project_id": "proj_sa", "ci": "none", "sandbox": "toggle_off", "verdict": "none",
                      "ci_presence": NOB},
                     {"url": V1, "project_id": "proj_v1", "ci": "pending", "sandbox": "toggle_off",
                      "verdict": "pending"}]}
JOURNEY_FAILED = {"status": "failed", "at": NOW_ISO, "passed": 0, "items": 1,
                  "rows": [{"journey": "owner-advisor-learning-path", "actor": "owner", "ok": False,
                            "reason": "no control on / for: دورة, course"}]}
SUMMARY = "\n".join(["*⚠️ Applied — but not yet verified*", "", "*What the plan was:*", "1. x", "",
                     f"🔗 Review & merge: {SA}", f"🔗 Review & merge: {V1}"])


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


class Store:
    def __init__(self, an):
        self.spec = {"id": "spec_1", "tenant_id": "t1", "session_id": "s1", "analysis": an}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_kw):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}


def _run(c):
    return asyncio.run(c)


def _plain(s):
    return re.sub("[\u2066-\u2069\u200e\u200f]", "", cs.strip(s or ""))


# ── 2. no verdict while the checks run ────────────────────────────────────
def test_pending_names_what_still_runs():
    assert rs.pending({"journey": {"status": "running", "at": NOW_ISO}, "success_gate": GATE_1808}) == ["journey", "ci"]
    assert rs.pending({"journey": JOURNEY_FAILED, "success_gate": {**GATE_1808, "status": "unverified_no_ci"}}) == []
    old = datetime.fromtimestamp(time.time() - 10 * 3600, timezone.utc).isoformat()
    assert rs.pending({"journey": {"status": "running", "at": old}}) == []     # a stale "running" holds nothing


def test_held_card_waits_while_anything_runs_and_quiet_never_sends():
    an = {"journey": {"status": "running", "at": NOW_ISO}, "success_gate": GATE_1808,
          rs.KEY: {"msg": SUMMARY, "lang": "ar", "at": time.time()}}
    st = Store(an)
    assert not _run(rs.maybe_send("spec_1", get_spec=st.get, update_spec=st.update, claim=lambda k, t: True))
    st.spec["analysis"]["journey"] = JOURNEY_FAILED
    st.spec["analysis"]["success_gate"] = {**GATE_1808, "status": "unverified_no_ci",
                                           "quiet_until": time.time() + 3600}
    assert not _run(rs.maybe_send("spec_1", get_spec=st.get, update_spec=st.update, claim=lambda k, t: True))


def test_sweep_forces_a_card_that_waited_too_long(monkeypatch):
    an = {"journey": {"status": "running", "at": NOW_ISO}, "success_gate": GATE_1808,
          rs.KEY: {"msg": SUMMARY, "lang": "en", "at": time.time() - 4 * 3600}}
    st = Store(an)
    got = []

    async def ms(sid, force=False, **kw):
        got.append(force)
        return True
    monkeypatch.setattr(rs, "maybe_send", ms)
    out = _run(rs.sweep_once(fetch_rows=lambda: [{"id": "spec_1"}], get_spec=st.get))
    assert out == {"scanned": 1, "sent": 1} and got == [True]


def test_journey_finish_uses_the_gate_as_it_stands_now():
    st = Store({"success_gate": {**GATE_1808, "status": "unverified_no_ci",
                                 "prs": [GATE_1808["prs"][0], {**GATE_1808["prs"][1], "verdict": "green"}]}})
    v = rs.fresh_verdict("spec_1", dict(GATE_1808), get_spec=st.get)
    assert v["status"] == "unverified_no_ci" and v["prs"][1]["verdict"] == "green"
    an = {"success_gate": v}
    kinds = [r["kind"] for r in prg.reasons(an, pr_url=V1, project_id="proj_v1")]
    assert prg.AWAITING_CI not in kinds          # no «build/CI still running» re-written at 18:20


def test_after_journey_sends_the_held_card_not_a_lone_line(monkeypatch):
    calls = []

    async def ms(sid, **kw):
        calls.append(sid)
        return True

    async def lone(*a, **k):
        calls.append("lone")
    st = Store({rs.KEY: {"msg": SUMMARY, "at": time.time()}})
    monkeypatch.setattr(rs, "maybe_send", ms)
    monkeypatch.setattr(sg, "_send", lone)
    _run(rs.after_journey("spec_1", JOURNEY_FAILED, {"phone": "1", "lang": "ar"}, get_spec=st.get))
    assert calls == ["spec_1"]


def test_progress_card_other_languages():
    en = _plain(rs.progress_card(GATE_1808, ["journey", "ci"], "en", mins=45))
    assert "ONE final card" in en and "CI on v1API#461" in en and "superagent#58" in en
    msa = _plain(rs.progress_card(GATE_1808, ["journey"], "ar", "msa", mins=45))
    assert "تجري الفحوصات الأخيرة" in msa and "هلق" not in msa
    gulf = rs.progress_card(GATE_1808, ["journey"], "ar", "gulf", mins=45)
    assert cs.SLOT_START in gulf          # rendered by the language layer in the reader's dialect


def test_change_surface():
    assert rs.change_surface([{"files_changed": ["app/advisor/prompt.py", "MAS.APII/AdvisorController.cs"]}]) == "server"
    assert rs.change_surface([{"files_changed": {"src/pages/courses.tsx": "+1"}}]) == "page"


# ── 3. contradictions ─────────────────────────────────────────────────────
def test_waiting_for_ci_names_the_pr_that_waits():
    w = [_plain(x) for x in rc.warnings(GATE_1808, lang="ar")]
    assert any("لسا عم يستنّى Squad نتيجة الـ CI على v1API#461" in x for x in w)
    assert not any("superagent#58 (لحد" in x for x in w)


def test_ci_running_is_not_build_ci():
    assert prg.what_line({"kind": prg.AWAITING_CI}) == "its CI checks on GitHub are still running"
    assert "البناء" not in prg._what_msa({"kind": prg.AWAITING_CI})


def test_next_is_what_the_owner_must_do_and_card_says_we():
    rs_ = [{"kind": prg.JOURNEY_RUNNING}, {"kind": prg.UNVERIFIED, "build": "toggle_off", "ci_presence": NOB}]
    nxt = prg.next_line(rs_)
    assert "marks it ready by itself" not in nxt
    hl = [_plain(x) for x in prg.hold_lines(SA, rs_, None, "ar")]
    assert "تلقائيًا عند نجاحه" not in hl[-1]
    bullets = prg.card_bullets([{"url": SA, "ready": False, "reasons": [{"kind": prg.JOURNEY_RUNNING}]},
                                {"url": V1, "ready": False, "reasons": [{"kind": prg.AWAITING_CI}]}], "en")
    # neutral voice (2026-12-25): the card names Squad, never «we / our»
    assert bullets and all(" we " not in f" {b} " and "our " not in b for b in bullets)
    assert any("Squad marks" in b for b in bullets)


# ── 1. one register in the owner card ─────────────────────────────────────
def test_gate_sees_the_msa_lines_of_the_card():
    lines = ["• 🧭 تُجرَّب رحلة المستخدم على نسخة محلية — يُضاف جدول ✅/❌ إلى طلب الدمج.",
             "1. أصبح بإمكان المستشار الآن قراءة وصف الدورة وموضوعاتها",
             "• لا حاجة لـ ملف تغيير قاعدة البيانات",
             "• طلب الدمج superagent#58 بضلّ مسودة لأنّ فحص رحلة المستخدم لسّا شغّال"]
    idx = og.off_register_lines("\n".join(lines), "ar", "levantine")
    assert idx[:3] == [0, 1, 2] and 3 not in idx


def test_arabic_msa_slots_rewritten_in_the_card_dialect(monkeypatch):
    msa = "المستشار يفهم الآن وصف وموضوعات كل دورة"
    lev = "المستشار صار يفهم هلق وصف وموضوعات كل دورة"
    monkeypatch.setattr(og, "_llm_rewrite", lambda ls, lb: [lev if "يفهم" in x else x for x in ls])

    async def tr(text, lang):
        return text            # the language layer leaves Arabic as it is

    import v2.translate_polish as tp
    monkeypatch.setattr(tp, "arabic_dialect", lambda **k: "levantine")
    out = _run(cs.localize("• " + cs.slot(msa) + "\n*" + cs.slot("How to use:") + "*", "ar", translate=tr))
    out = _plain(out)
    assert lev in out and msa not in out
    assert "كيف بتستعمله:" in out and "طريقة الاستخدام" not in out
    assert og.needs_register("طلب الدمج بضلّ مسودة لأنّ الفحص لسّا شغّال", "levantine") is False
    assert og.needs_register(msa, "msa") is False


def test_fixed_labels_per_dialect():
    assert fx.render("How to use:", "ar", "levantine") == "كيف بتستعمله:"
    assert fx.render("How to use:", "ar", "msa") == "طريقة الاستخدام:"
    run_en = "🧭 Walking the user journeys on a local copy — the ✅/❌ table follows on the PR."
    assert "Squad عم يجرّب" in fx.render(run_en, "ar", "levantine")


def test_owner_journey_line_is_a_slot_not_pr_msa():
    ln = rc.journey_line({"status": "running", "at": NOW_ISO}, "ar")
    assert cs.SLOT_START in ln and "يُضاف" not in ln
    f = _plain(rc.journey_line(JOURNEY_FAILED, "ar"))
    assert "\x60owner-advisor-learning-path\x60" in f and "no control" not in f
    lev = fx.render(f, "ar", "levantine")
    assert lev == "🧭 رحلات المستخدم: 0/1 ✅ — أول ❌ \x60owner-advisor-learning-path\x60 (التفاصيل بجدول الرحلات على طلب الدمج)."
    assert fx.render("🧭 User journeys: 2/2 ✅.", "ar", "levantine") == "🧭 رحلات المستخدم: 2/2 ✅."


def test_owner_bullets_carry_why_not_the_raw_journey_detail_and_no_duplicate_unverified():
    holds = [{"url": SA, "ready": False, "reasons": [{"kind": "journey_failed", "detail": "no control on / for: x"},
                                                      {"kind": prg.UNVERIFIED, "build": "toggle_off", "ci_presence": NOB}]},
             {"url": V1, "ready": False, "reasons": [{"kind": "journey_failed", "detail": "no control on / for: x"}]}]
    b = prg.card_bullets(holds, "en")
    assert all("no control" not in x for x in b) and all("walked on a local copy" in x for x in b)
    g = {**GATE_1808, "status": "unverified_no_ci", "draft_holds": holds}
    w = [_plain(x) for x in rc.warnings(g, lang="ar")]
    assert not any(x.startswith("ما انتأكّد إنه بيبني") for x in w)


def test_draft_link_line_fixed():
    u = "https://github.com/Example-Academy/v1API/pull/461"
    src = f"🔗 Draft pull request (kept as a draft until Squad's checks pass): {u}"
    assert fx.render(src, "ar", "levantine") == f"🔗 مسودة طلب الدمج (بتضل مسودة لحد ما تنجح فحوصات Squad): {u}"


@pytest.fixture(autouse=True)
def _owner_chat_minimal_off(monkeypatch):
    """sq-minicard (2026-11-22): these tests pin the previous owner output (owner-chat-minimal off)."""
