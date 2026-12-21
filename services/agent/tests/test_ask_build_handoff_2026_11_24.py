"""continuing an /ask answer into a build (live case ASK-CP8VYY,
Acme Slack DM, 2026-11-24 10:57–10:58).

Exact sequence the owner hit:
  1. /sq-ask «كيف بقدر ضيف بانر للفانل ؟» → answer + an italic/code footer with /build ASK-CP8VYY
  2. she pasted the footer: «_<bt>/build ASK-CP8VYY<bt>_» → was a NEW request → discovery → clarifier
  3. «cancek» / «cancel» → a nonsense clarifier («هل قصدك تلغي البني…»)
  4. /sq-build _<bt>ASK-CP8VYY<bt>_ → English ack, then «ما في تحليل محفوظ … شغّل /analyze أول شي»
"""
from __future__ import annotations

import asyncio
import time

import pytest

from v2 import ask_build_handoff as H

PASTED = "_" + "\x60/build ASK-CP8VYY\x60" + "_"
SLASH_ARG = "_" + "\x60ASK-CP8VYY\x60" + "_"
ROW = {
    "ref_code": "ASK-CP8VYY", "tenant_id": "tenant_aa43", "phone": "user_x", "channel": "slack",
    "workspace_id": "ws_1", "user_message": "كيف بقدر ضيف بانر للفانل ؟",
    "discovery_report": {"qa": {"answer": "البانر مبني في الكود لكن لا توجد شاشة إدارة لتعديله."},
                         "raw_text": "", "component_inventory": []},
    "discovery_summary": "ميزة البانر", "discovery_affected_project_ids": ["p1"],
    "discovery_confidence": 0.76, "state": "completed", "created_at": time.time() - 900,
}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


# ── refs / wrapped commands ──

@pytest.mark.parametrize("raw", [SLASH_ARG, "ASK-CP8VYY", "ask-cp8vyy", "*ASK-CP8VYY*", "«ASK-CP8VYY»",
                                 "\x60ASK-CP8VYY\x60.", " _ASK-CP8VYY_ "])
def test_clean_ref_strips_any_formatting(raw):
    assert H.clean_ref(raw) == "ASK-CP8VYY"


def test_unwrap_pasted_footer_command():
    assert H.unwrap_command(PASTED) == "/build ASK-CP8VYY"
    assert H.unwrap_command("*\x60/ask why?\x60*") == "/ask why?"
    assert H.unwrap_command("/build ASK-CP8VYY") is None          # already a command
    assert H.unwrap_command("كيف بقدر ضيف بانر") is None            # plain text


# ── plain continue phrases ──

@pytest.mark.parametrize("txt", ["كمّل", "كمل", "نفّذ", "نفذها", "ابني", "ابنيها", "يلا كمّل", "تمام نفّذ",
                                 "كمّل لو سمحت", "ابني الحل", "نفّذ ASK-CP8VYY", "build it", "Go ahead",
                                 "continue please", "ok build it", "devam et", "weiter", "hazlo", "vas-y",
                                 "ادامه", "继续"])
def test_continue_phrases(txt):
    assert H.is_continue(txt)


@pytest.mark.parametrize("txt", ["cancel", "cancek", "كيف بقدر ضيف بانر للفانل ؟", "لا", "no",
                                 "build a new admin page for the banner with a preview and colors",
                                 "ابني صفحة جديدة للأدمن فيها معاينة للبانر وألوان", "شو صار؟", ""])
def test_not_continue(txt):
    assert not H.is_continue(txt)


# ── the inbound hook ──

def _wire(monkeypatch, row=ROW, active=None):
    monkeypatch.setattr(H, "latest_saved", lambda tid, ph, hours=24: row)
    import v2.orchestration.session_manager as sm
    monkeypatch.setattr(sm, "get_active_session", lambda phone, tenant_id=None: active)


def test_pasted_footer_becomes_the_build_command(monkeypatch):
    _wire(monkeypatch)
    assert H.rewrite_inbound(text=PASTED, phone="user_x", tenant_id="tenant_aa43") == "/build ASK-CP8VYY"


def test_plain_continue_builds_latest_answer(monkeypatch):
    _wire(monkeypatch)
    assert H.rewrite_inbound(text="كمّل", phone="user_x", tenant_id="tenant_aa43") == "/build ASK-CP8VYY"


def test_plain_continue_without_saved_answer_is_untouched(monkeypatch):
    _wire(monkeypatch, row=None)
    assert H.rewrite_inbound(text="كمّل", phone="user_x", tenant_id="tenant_aa43") is None


def test_plain_continue_belongs_to_a_newer_open_request(monkeypatch):
    _wire(monkeypatch, active={"id": "s1", "updated_at": time.time()})
    assert H.rewrite_inbound(text="كمّل", phone="user_x", tenant_id="tenant_aa43") is None


def test_older_open_request_does_not_steal_continue(monkeypatch):
    _wire(monkeypatch, active={"id": "s1", "updated_at": time.time() - 3 * 3600})
    assert H.rewrite_inbound(text="نفّذ", phone="user_x", tenant_id="tenant_aa43") == "/build ASK-CP8VYY"


def test_cancel_is_never_a_build(monkeypatch):
    _wire(monkeypatch)
    for t in ("cancel", "cancek", "الغ"):
        assert H.rewrite_inbound(text=t, phone="user_x", tenant_id="tenant_aa43") is None




# ── /build itself ──

class _Orch:
    def __init__(self):
        self.calls = []

    async def handle_build_from_analysis(self, **kw):
        self.calls.append(kw)
        return ""


def _run_build(monkeypatch, ref, rows, latest=None, mem=None):
    import sys
    import types

    import shared
    import v2.analysis_store as store
    from commands.context import CommandContext
    from commands.handlers import analysis as A
    sent = []
    orch = _Orch()
    tasks = []
    monkeypatch.setattr(store, "get_analysis_by_ref", lambda r, tid: rows.get(r))
    monkeypatch.setattr(H, "latest_saved", lambda tid, ph, hours=24: latest)
    monkeypatch.setattr(H, "last_ask", lambda ph, tid, hours=24: mem)
    monkeypatch.setattr(A, "_resolve_phone", lambda ctx: "user_x")
    monkeypatch.setattr(A, "_lang", lambda phone: "en")
    monkeypatch.setattr(A, "_proj_list_for", lambda phone, tid: [{"workspace_id": "ws_1"}])
    monkeypatch.setitem(sys.modules, "main", types.SimpleNamespace(_get_spec_orchestrator=lambda: orch))

    async def _send(to, msg, channel=None, chat_id=None, *a, **k):
        sent.append(msg)
    monkeypatch.setattr(shared, "wa_send", _send)

    async def _go():
        real = asyncio.create_task

        def _ct(coro):
            t = real(coro)
            tasks.append(t)
            return t
        monkeypatch.setattr(asyncio, "create_task", _ct)
        ctx = CommandContext(tenant_id="tenant_aa43", channel="slack", channel_user_id="U1",
                             channel_chat_id="D1", meta={"slack_team_id": "T1"})
        res = await A.cmd_build(ctx, ref=ref)
        while any(not t.done() for t in tasks):
            await asyncio.gather(*tasks)
        return res
    res = asyncio.run(_go())
    return res, sent, orch


def test_live_sequence_slash_build_with_pasted_ref(monkeypatch):
    """/sq-build with the pasted ref → no English ack, an Arabic «building» line with a clean id,
    the build starts from the stored question + answer; no /analyze chore."""
    res, sent, orch = _run_build(monkeypatch, SLASH_ARG, {"ASK-CP8VYY": ROW})
    assert res.text == ""                                  # no ack in the wrong language
    assert len(sent) == 1
    line = sent[0]
    assert "ASK-CP8VYY" in line and "\x60" not in line and "_" not in line
    assert "Building" not in line and "/analyze" not in line
    assert any("\u0600" <= c <= "\u06FF" for c in line)    # her language
    assert len(orch.calls) == 1
    call = orch.calls[0]
    assert call["text"].startswith("كيف بقدر ضيف بانر للفانل")
    assert "الجواب المحفوظ" in call["text"]
    raw = call["prefetched_discovery"]["discovery_report_raw"]
    assert "كيف بقدر ضيف بانر" in raw and "لا توجد شاشة إدارة" in raw
    assert call["prefetched_discovery"]["analysis_ref"] == "ASK-CP8VYY"


def test_missing_row_uses_newest_saved_answer(monkeypatch):
    res, sent, orch = _run_build(monkeypatch, "ASK-ZZZZZZ", {"ASK-CP8VYY": ROW}, latest=ROW)
    assert len(orch.calls) == 1 and orch.calls[0]["prefetched_discovery"]["analysis_ref"] == "ASK-CP8VYY"
    assert not any("/analyze" in s for s in sent)


def test_missing_row_rederives_from_remembered_ask(monkeypatch):
    mem = {"question": "كيف بقدر ضيف بانر للفانل ؟", "answer": "لا توجد شاشة إدارة للبانر.",
           "tenant_id": "tenant_aa43", "ts": time.time()}
    res, sent, orch = _run_build(monkeypatch, "ASK-ZZZZZZ", {}, latest=None, mem=mem)
    assert len(orch.calls) == 1
    assert "لا توجد شاشة إدارة" in orch.calls[0]["prefetched_discovery"]["discovery_report_raw"]
    assert sent and all("/analyze" not in s and "Building" not in s for s in sent)


def test_nothing_at_all_asks_for_the_request_without_chores(monkeypatch):
    res, sent, orch = _run_build(monkeypatch, "ASK-ZZZZZZ", {}, latest=None, mem=None)
    assert not orch.calls
    assert sent and "/analyze" not in sent[0] and "\x60" not in sent[0]


# ── the /ask footer ──

@pytest.mark.parametrize("lang", ["ar", "en", "tr", "de"])
def test_ask_footer_has_no_markdown_around_ids(lang):
    import re

    from i18n.strings import t
    s = t("ask_saved_footer", lang, ref="ASK-CP8VYY")
    assert "ASK-CP8VYY" in s and "\x60" not in s and not s.startswith("_") and "/build" not in s
    # the suggested reply really continues the answer
    m = re.search(r"[«“„「]([^»”“」]+)[»”“」]", s)
    assert m and H.is_continue(m.group(1)), s


def test_ar_strings_are_msa():
    from i18n.strings import t
    for k in ("ask_saved_footer", "build_from_ask_intent", "build_rederive", "build_need_request"):
        s = t(k, "ar", ref="ASK-X")
        for tok in ("شو", "هلق", "بدك", "مشان", "هيك", "ما في"):
            assert tok not in s, (k, tok)
