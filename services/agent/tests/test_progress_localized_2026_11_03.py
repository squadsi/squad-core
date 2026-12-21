"""progress-localized (Alex 2026-11-03, Acme funnels project, epic 31 /
step 120): an Arabic project thread gets every pipeline progress / status /
clarification line in Arabic, and ONE line per todo start; English unchanged.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from v2 import prelocalized
from v2 import progress_i18n as pl
from v2 import todo_messages as tm

EN_TEMPLATE = re.compile(
    r"Spec approved|Working through|\bRunning\b|\btodo \d|planner needs|clarification|"
    r"\bblocked\b|\bcrashed\b|re-planning|Auto-retry|\bApproved\b|Cancelled|Build check")
AR = re.compile("[\u0600-\u06FF]")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _epic_session(lang="ar"):
    return {"id": "ecec109b-test", "phone": "epic:31:120", "channel": "epic",
            "chat_id": "epic:31:120", "tenant_id": "tenant_test_internal",
            "context_summary": f"[lang:{lang}]", "data": {}}


# ── English stays byte-for-byte the legacy text ─────────────────────────

def test_english_is_the_legacy_text():
    assert pl.spec_approved(3, "en") == (
        "✅ Spec approved. Working through 3 todos. I'll send you the PR(s) as each todo completes.")
    assert pl.spec_approved(1, "en") == (
        "✅ Spec approved. Working through 1 todo. I'll send you the PR(s) as each todo completes.")
    assert pl.running("🔧 Running", "Acme Main App", 0, 3, "add field", "en") == (
        "🔧 Running *Acme Main App* — todo 1/3: add field")
    assert pl.clarification("Acme Main App", 2, 3, "Which fields?", "en") == (
        "❓ *Acme Main App* (todo 3/3) — planner needs clarification:\nWhich fields?"
        "\n\n_Reply with your answer and I'll continue this todo with it, or send ❌ to cancel._")
    assert pl.blocked("P", 0, 2, "E", "en") == "❌ *P* — todo 1/2 blocked: E"
    assert pl.crashed("P", 1, 2, "E", "en") == "❌ *P* — todo 2/2 crashed: E"
    assert pl.replan_ack("P", 1, "en") == "✅ Got it — re-planning *P* (todo 2) with your answer."
    assert pl.preview_reply_ack("approved", False, 1, 3, "en") == "✅ Approved — starting todo 2/3..."
    assert pl.preview_reply_ack("feedback", True, 1, 3, "en") == (
        "🔄 Got it — retrying todo 2/3 with your feedback...")
    assert pl.cancelled_before(1, "en") == "❌ Cancelled — stopping before todo 2."
    for txt in (pl.spec_approved(3, "en"), pl.running("🔧 Running", "P", 0, 1, "t", "en")):
        assert not prelocalized.has(txt)          # English stays translatable for other readers


def test_legacy_retry_escalation_text_unchanged():
    got = pl.retries_exhausted("P", 0, 2, 4, "T", "boom", "", "next", "squadcode/x", "en")
    assert got == "\n".join([
        "❌ *P* — todo 1/2 failed after 4 attempts: _T_", "", "*Last reason:* boom", "",
        "*Auto-retry exhausted — what do you want to do?*",
        "  • Send feedback (specific guidance) — I'll re-run todo 1 one more time",
        "  • Reply *skip* — continue with todo 2: _next_ from `squadcode/x`",
        "  • Reply *cancel* — abort the remaining todos"])


# ── Arabic: built, pre-localized, no English template words ─────────────

@pytest.mark.parametrize("text", [
    pl.spec_approved(3, "ar"), pl.spec_approved_analyzing(2, "ar"),
    pl.running("🔧 Running", "Acme Main App", 0, 3, "نموذج الخطوة", "ar"),
    pl.running("🔄 Revising", "Acme Main App", 1, 3, "x", "ar"),
    pl.blocked("P", 0, 3, "PLAN_PARSE_FAILED", "ar"), pl.crashed("P", 0, 3, "KeyError", "ar"),
    pl.clarification("Acme Main App", 2, 3, "ما هي أسماء الحقول؟", "ar"),
    pl.replan_ack("P", 2, "ar"), pl.resume_failed("ar"),
    pl.attempt_failed("P", 0, 3, 1, 4, "t", "err", "", "ar"),
    pl.retries_exhausted("P", 0, 3, 4, "t", "err", "", "n", "main", "ar"),
    pl.todo_done_preview("P", "", 0, 3, "t", "n", "https://x", "b", "ar"),
    pl.preview_reply_ack("approved", False, 1, 3, "ar"), pl.cancelled_before(1, "ar"),
    pl.build_broke(2, "ar"), pl.retry_budget_used(3, 3, 1, 3, "ar"),
    pl.build_passed("P", "ar"), pl.build_skipped("P", "ar"), pl.final_build("ar"),
])
def test_arabic_lines_are_arabic_and_prelocalized(text):
    assert prelocalized.has(text)
    body = prelocalized.strip(text)
    assert AR.search(body)
    assert not EN_TEMPLATE.search(body), body


def test_arabic_step_wording_reuses_the_per_todo_label():
    assert "الخطوة 1 من 3" in pl.running("🔧 Running", "P", 0, 3, "t", "ar")
    assert "(الخطوة 3 من 3)" in pl.clarification("P", 2, 3, "q", "ar")
    assert pl.ar_count(1) == "خطوة واحدة" and pl.ar_count(2) == "خطوتين"
    assert pl.ar_count(3) == "3 خطوات" and pl.ar_count(12) == "12 خطوة"


def test_status_catalogue_treats_arabic_twins_like_english():
    from v2 import request_status as rs
    for en, ar in [(pl.spec_approved(3, "en"), pl.spec_approved(3, "ar")),
                   (pl.running("🔧 Running", "P", 0, 3, "t", "en"),
                    pl.running("🔧 Running", "P", 0, 3, "t", "ar")),
                   (pl.final_build("en"), pl.final_build("ar"))]:
        assert rs.classify(ar)[:2] == rs.classify(en)[:2] != (None, False)
    # the planner question is never a status bubble (a decision card may quote it)
    assert rs.classify(pl.clarification("P", 2, 3, "ما هي الحقول؟", "ar"))[1] is False


def test_project_step_progress_lines_never_become_card_quotes():
    from initiatives.execution import is_progress_text
    assert is_progress_text(prelocalized.strip(pl.spec_approved(3, "ar")))
    assert is_progress_text(pl.spec_approved(3, "ar"))
    assert not is_progress_text(pl.clarification("P", 2, 3, "ما هي الحقول؟", "ar"))


def test_drafting_ack_has_an_arabic_copy():
    from i18n.strings import t
    assert t("spec_processing_ack", "en") == (
        "✅ Got it — drafting your plan now. I'll send it here shortly.")
    from v2 import request_status as rs
    assert rs.classify(t("spec_processing_ack", "ar"))[1] is True


def test_merged_line_arabic():
    from v2.merged_final_state import merged_line
    assert merged_line([{"number": 64, "merged_by": "acme-owner"}], "ar") == "🟣 انعمل merge — PR #64 (من @acme-owner)"


def test_epic_sink_strips_sentinels(monkeypatch):
    rows = []

    class _Cur:
        def execute(self, sql, args):
            rows.append(args)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import db
    import initiatives.halt as halt
    monkeypatch.setattr(halt, "epic_halted", lambda _e: "")
    monkeypatch.setattr(db, "get_cursor", lambda: _Cur())
    from v2.epics.driver import record_epic_msg
    record_epic_msg(31, "epic:31:120", pl.spec_approved(3, "ar"))
    import json
    msg = json.loads(rows[0][1])["message"]
    assert not prelocalized.has(msg) and msg.startswith("✅ تمت الموافقة")


# ── the reader's language ───────────────────────────────────────────────

def test_lang_for_epic_uses_project_then_session(monkeypatch):
    import v2.epics.driver as drv
    monkeypatch.setattr(drv, "epic_lang", lambda phone: "ar")
    assert pl.lang_for(_epic_session("en")) == "ar"
    monkeypatch.setattr(drv, "epic_lang", lambda phone: "")
    assert pl.lang_for(_epic_session("ar")) == "ar"
    assert pl.lang_for(_epic_session("en")) == "en"
    assert pl.lang_for(phone="epic:31:120", fallback="ar") == "ar"


# ── replay of the exact epic 31 / step 120 sequence ─────────────────────

TODOS = [
    {"id": "t1", "title": "توسيع FunnelStep / FunnelStepPatch بوضع الدفع",
     "description": "نموذج الخطوة وحزمة التعديل (FunnelStep / FunnelStepPatch) فيهما اليوم حقول المنتج"},
    {"id": "t2", "title": "إضافة جلب دورات صاحب الفانل في funnel.service",
     "description": "تُضاف في خدمة الفانل (funnel.service) دالة تستدعي قائمة الدورات"},
    {"id": "t3", "title": "مفتاح الوضع (دورة / مبلغ مخصص) في محرر خطوة الدفع",
     "description": "في محرر خطوة الدفع يُضاف مفتاح بين وضعين"},
]
QUESTION = "ما هي أسماء الحقول التي يستخدمها الخادم لوضع الدفع؟"


def _replay(monkeypatch, lang):
    """The step's message stream: spec approved → per todo (start message +
    the milestone start line, gated exactly as spec_pipeline does) → the
    planner question on todo 3. Returns what reached the thread."""
    import shared
    import v2.epics.driver as drv
    from v2 import request_status as rs
    from v2.orchestration import planner_park as pp
    sent: list[str] = []

    async def _sink(phone, text, channel="whatsapp", chat_id=None):
        assert channel == "epic"
        sent.append(prelocalized.strip(text))

    async def _render(session, body):
        return body, lang

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(shared, "wa_send", _sink)
    monkeypatch.setattr(drv, "epic_lang", lambda phone: lang)
    monkeypatch.setattr(tm, "_load_record_sync", lambda _tid: {})
    monkeypatch.setattr(tm, "_save_record_sync", lambda _tid, _rec: None)
    monkeypatch.setattr(tm, "_render", _render)
    monkeypatch.setattr(rs, "mark", _noop)
    session = _epic_session(lang)
    total = len(TODOS)

    async def _one_todo(idx, todo):
        await tm.start(session, "spec_bb8e7ceccc264d9c", todo, idx, total)
        if pl.start_line_needed(idx, todo["id"]):
            await _sink(session["phone"], pl.say(session, "running", action="🔧 Running",
                        pname="Acme Main App", idx=idx, total=total,
                        title=todo["description"][:63]), "epic", session["chat_id"])
        if idx == 2:
            pending = {"project_name": "Acme Main App", "todo_idx": idx, "total": total,
                       "question": QUESTION, "lang": pp._reader_lang(session)}
            await _sink(session["phone"], pp.question_text(pending), "epic", session["chat_id"])

    async def _run():
        await _sink(session["phone"], pl.say(session, "spec_approved", total=total), "epic",
                    session["chat_id"])
        for i, t in enumerate(TODOS):
            await asyncio.create_task(_one_todo(i, t))   # each todo in its own task context
    asyncio.run(_run())
    return sent


def test_arabic_replay_all_arabic_one_line_per_todo(monkeypatch):
    sent = _replay(monkeypatch, "ar")
    assert sent, "nothing reached the thread"
    for s in sent:
        assert not EN_TEMPLATE.search(s.split("\n")[0]), s
        assert AR.search(s), s
    starts = [s for s in sent if s.startswith("⚙️ الخطوة")]
    assert [s.split(":")[0] for s in starts] == ["⚙️ الخطوة 1 من 3", "⚙️ الخطوة 2 من 3",
                                                 "⚙️ الخطوة 3 من 3"]
    assert not [s for s in sent if s.startswith(("🔧", "🔄"))]   # no second start line
    assert sent[0].startswith("✅ تمت الموافقة على الخطة — أشتغل على 3 خطوات")
    assert sent[-1].startswith("❓ *Acme Main App* (الخطوة 3 من 3) — محتاج توضيح")
    assert QUESTION in sent[-1]


def test_english_replay_text_unchanged_one_line_per_todo(monkeypatch):
    sent = _replay(monkeypatch, "en")
    assert sent[0] == pl.spec_approved(3, "en")
    assert [s.split(":")[0] for s in sent if s.startswith("⚙️ Step")] == [
        "⚙️ Step 1 of 3", "⚙️ Step 2 of 3", "⚙️ Step 3 of 3"]
    assert not [s for s in sent if s.startswith("🔧 Running")]
    assert sent[-1].startswith("❓ *Acme Main App* (todo 3/3) — planner needs clarification:")


def test_pipeline_gates_the_running_line():
    """spec_pipeline sends the milestone start line only through the gate and
    the builder (the replay above exercises that same pair)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent
           / "v2/orchestration/spec_pipeline.py").read_text(encoding="utf-8")
    i = src.index('_progress.start_line_needed(idx, ms.get("todo_id") or "")')
    assert '_progress.say(session, "running"' in src[i:i + 400]
