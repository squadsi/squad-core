"""spec_gen not-ok routing (incident 2026-10-21, session 49a4f579).

A confidence-gate REJECT must become ONE grounded clarification in the session
language, a diagnosis "no code defect" must become a plain finding + options,
and error_spec_failed must never blame the input ("send shorter"). Hermetic:
generate_spec / clarification / translation are mocked (no DB, no LLM).
"""
from __future__ import annotations

import sys
import types

import pytest

from v2.orchestration import spec_gen_reject as sgr
from v2.orchestration.spec_orchestrator import SpecOrchestrator

# The diagnosis agent's real closing prose from the incident (prod log).
_INCIDENT_PROSE = (
    "I did not call submit_root_cause, because I found no code defect to point at. "
    "The error comes from a deliberate fail-safe that fires when the Redis cache can't "
    "be reached: the auth server returns temporarily_unavailable instead of issuing a "
    "code it could not store. Fixing it means restoring Redis availability."
)
_REJECT_Q = "هل المشكلة تظهر لكل المستخدمين أو بعد فترة خمول فقط؟"


@pytest.fixture(autouse=True)
def _stub_main(monkeypatch):
    if "main" not in sys.modules:
        _fake = types.ModuleType("main")
        _fake._phone_lang_cache = {}
        monkeypatch.setitem(sys.modules, "main", _fake)
    yield


class _Rec:
    def __init__(self):
        self.sent = []

    async def __call__(self, phone, msg, channel=None, chat_id=None):
        self.sent.append(msg)


def _reject_result(question=_REJECT_Q, intent="إصلاح رسالة خدمة تسجيل الدخول غير متاحة مؤقتاً"):
    return {"ok": False, "error": "low_confidence_after_retry",
            "parsed": {"intent": intent, "todos": [], "confidence": 0.0,
                       "error": question, "reasoning": "spec generation failed: x"}}


def _wire(monkeypatch, *, result, session_data, lang="ar", nontechnical=False,
          emit_ok=True):
    import v2.orchestration.spec_orchestrator as so
    sess = {"id": "sess_1", "phone": "p1", "channel": "slack", "chat_id": "c1",
            "workspace_id": "ws1", "data": session_data}
    closed = []
    monkeypatch.setattr(so.session_manager, "get_session_by_id", lambda s: sess)
    monkeypatch.setattr(so.session_manager, "update", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "close", lambda sid, st: closed.append(st))
    monkeypatch.setattr(so.session_manager, "reply_lang", lambda *a, **k: lang)
    monkeypatch.setattr("v2.agents.spec_generator.generate_spec", lambda **kw: result)
    monkeypatch.setattr(SpecOrchestrator, "_get_user_projects",
                        lambda self, phone, tid: {"p1": {"name": "P1", "repos": {}}})
    monkeypatch.setattr(SpecOrchestrator, "_resolve_role", lambda self, phone: "owner")
    monkeypatch.setattr(so, "_opener_is_nontechnical", lambda phone, tid: nontechnical)
    clar = []

    async def _fake_clar(self, **kw):
        clar.append(kw)
        return emit_ok
    monkeypatch.setattr(SpecOrchestrator, "_emit_grounded_clarification", _fake_clar)

    async def _fake_tr(text, target):
        # mirrors the real short-circuit: already in the target script → as-is
        if any("؀" <= ch <= "ۿ" for ch in text):
            return text
        return f"[{target}] {text}"
    monkeypatch.setattr("v2.language_layer.translate_from_english", _fake_tr)
    return clar, closed


async def _run(rec):
    await SpecOrchestrator(rec).handle_spec_gen_job(
        session_id="sess_1", spec_request='{"error":"temporarily_unavailable"}',
        tenant_id="t")


def _failed_texts():
    from i18n.strings import STRINGS
    return set(STRINGS["error_spec_failed"].values())


# ── 1. confidence-gate reject → grounded clarification, never error_spec_failed

@pytest.mark.asyncio
async def test_confidence_reject_asks_the_specs_own_question(monkeypatch):
    rec = _Rec()
    clar, closed = _wire(monkeypatch, result=_reject_result(), session_data={})
    await _run(rec)
    assert clar and clar[0]["questions"] == [_REJECT_Q]
    assert clar[0]["language"] == "ar"
    assert not (set(rec.sent) & _failed_texts())
    assert closed == ["cancelled"]          # clarification session owns it now


@pytest.mark.asyncio
async def test_confidence_reject_without_question_uses_discovery_question(monkeypatch):
    rec = _Rec()
    clar, _ = _wire(monkeypatch, result=_reject_result(question="Spec confidence too low"),
                    session_data={"discovery_questions": ["أي صفحة تسجيل دخول تقصد بالضبط؟"]})
    await _run(rec)
    assert clar[0]["questions"] == ["أي صفحة تسجيل دخول تقصد بالضبط؟"]


@pytest.mark.asyncio
async def test_confidence_reject_falls_back_to_intent_grounded_question(monkeypatch):
    rec = _Rec()
    clar, _ = _wire(monkeypatch, result=_reject_result(question=""), session_data={})
    await _run(rec)
    q = clar[0]["questions"][0]
    assert "إصلاح رسالة خدمة تسجيل الدخول" in q and "؟" in q


@pytest.mark.asyncio
async def test_english_question_is_translated_to_session_language(monkeypatch):
    rec = _Rec()
    clar, _ = _wire(monkeypatch, result=_reject_result(question="Does it happen for every user?"),
                    session_data={})
    await _run(rec)
    assert clar[0]["questions"] == ["[ar] Does it happen for every user?"]


@pytest.mark.asyncio
async def test_clarification_emit_failure_sends_honest_detail_ask(monkeypatch):
    from i18n.strings import STRINGS
    rec = _Rec()
    _, closed = _wire(monkeypatch, result=_reject_result(), session_data={}, emit_ok=False)
    await _run(rec)
    assert rec.sent == [STRINGS["error_spec_needs_detail"]["ar"]]
    assert closed == ["failed"]


# ── 2. diagnosis "no code defect" → plain finding + options ───────────────

def test_classify_incident_prose_is_no_defect_infra_redis():
    c = sgr.classify_diagnosis_conclusion(_INCIDENT_PROSE)
    assert c["no_code_defect"] is True
    assert c["cause_kind"] == "infra"
    assert c["dependency"]["technical"] == "Redis"
    assert "submit_root_cause" not in c["excerpt"]
    assert c["excerpt"].startswith("I found no code defect") or "fail-safe" in c["excerpt"]


@pytest.mark.parametrize("prose", ["", "UNLOCALIZED",
                                   "The bug is in the login handler; it drops the token."])
def test_classify_non_verdicts_are_none(prose):
    assert sgr.classify_diagnosis_conclusion(prose) is None


@pytest.mark.asyncio
async def test_no_defect_finding_technical_arabic(monkeypatch):
    rec = _Rec()
    concl = sgr.classify_diagnosis_conclusion(_INCIDENT_PROSE)
    clar, closed = _wire(monkeypatch, result=_reject_result(),
                         session_data={"discovery_diagnosis_conclusion": concl})
    await _run(rec)
    msg = rec.sent[0]
    assert "ما لقيت خلل بالكود" in msg and "Redis" in msg and "fail-safe" in msg
    assert "[ar]" in msg                     # the English detail was localized
    q = clar[0]["questions"][0]
    assert "1)" in q and "2)" in q and "3)" in q and "Redis" in q
    assert not (set(rec.sent) & _failed_texts())
    assert closed == ["cancelled"]


@pytest.mark.asyncio
async def test_no_defect_finding_plain_for_tech_support(monkeypatch):
    rec = _Rec()
    concl = sgr.classify_diagnosis_conclusion(_INCIDENT_PROSE)
    clar, _ = _wire(monkeypatch, result=_reject_result(), nontechnical=True,
                    session_data={"discovery_diagnosis_conclusion": concl})
    await _run(rec)
    blob = rec.sent[0] + clar[0]["questions"][0]
    for jargon in ("Redis", "fail-safe", "bug", "cache", "[ar]"):
        assert jargon not in blob
    assert "ما في خطأ برمجي" in rec.sent[0]


def test_options_question_survives_customer_safe_filter():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    concl = sgr.classify_diagnosis_conclusion(_INCIDENT_PROSE)
    for lang in ("ar", "en"):
        for nt in (True, False):
            q = sgr.no_defect_options_question(concl, lang, nt)
            assert _customer_safe_question(q) == q, (lang, nt)


@pytest.mark.asyncio
async def test_no_defect_emit_failure_still_delivers_options(monkeypatch):
    rec = _Rec()
    concl = sgr.classify_diagnosis_conclusion(_INCIDENT_PROSE)
    _, closed = _wire(monkeypatch, result=_reject_result(), emit_ok=False,
                      session_data={"discovery_diagnosis_conclusion": concl})
    await _run(rec)
    assert len(rec.sent) == 2 and "1)" in rec.sent[1]
    assert closed == ["failed"]


def test_persist_conclusion_writes_session_data():
    calls = []

    class _SM:
        def update(self, sid, data):
            calls.append((sid, data))
    session = {"data": {"x": 1}}
    sgr.persist_diagnosis_conclusion(_SM(), "sid_1", session, [_INCIDENT_PROSE])
    assert calls and calls[0][1]["discovery_diagnosis_conclusion"]["no_code_defect"]
    assert session["data"]["x"] == 1 and "discovery_diagnosis_conclusion" in session["data"]
    calls.clear()
    sgr.persist_diagnosis_conclusion(_SM(), "sid_1", {}, ["UNLOCALIZED"])
    sgr.persist_diagnosis_conclusion(_SM(), "sid_1", {}, [])
    assert not calls


@pytest.mark.asyncio
async def test_diagnose_exposes_agent_conclusion_via_sink(monkeypatch):
    import v2.agents.diagnosis as diag

    class _Sig:
        source = "t"
        stack_frames: list = []

        def is_actionable(self):
            return True

    class _FakeAgent:
        def __init__(self, **kw):
            self.conclusion_text = _INCIDENT_PROSE

        async def diagnose(self):
            return None
    monkeypatch.setattr(diag, "root_cause_gate_open", lambda d: True)
    monkeypatch.setattr(diag, "extract_signal", lambda *a, **k: _Sig())
    monkeypatch.setattr(diag, "DiagnosisAgent", _FakeAgent)
    sink: list = []
    rc = await diag.diagnose(message="m", projects=[], conclusion_out=sink,
                             enrich_with_llm=False)
    assert rc is None and sink == [_INCIDENT_PROSE]


# ── 3. internal failure → classified honest message ───────────────────────

@pytest.mark.asyncio
async def test_internal_failure_gets_classified_not_clarification(monkeypatch):
    from i18n.strings import STRINGS
    rec = _Rec()
    clar, closed = _wire(monkeypatch, session_data={}, result={
        "ok": False, "error": "RateLimitError: 429 too many requests", "parsed": {}})
    await _run(rec)
    assert not clar
    assert rec.sent == [STRINGS["error_spec_busy"]["ar"]]
    assert closed == ["failed"]


@pytest.mark.asyncio
async def test_unknown_internal_failure_is_honest_temporary_problem(monkeypatch):
    from i18n.strings import STRINGS
    rec = _Rec()
    _wire(monkeypatch, session_data={}, result={"ok": False, "error": "boom", "parsed": {}})
    await _run(rec)
    assert rec.sent == [STRINGS["error_spec_failed"]["ar"]]
    assert "مؤقت" in rec.sent[0] and "أقصر" not in rec.sent[0]


def test_error_spec_failed_never_asks_for_a_shorter_request():
    from i18n.strings import STRINGS
    banned = ("shorter", "أقصر", "kısa", "corta", "courte", "curta", "kürzer",
              "کوتاه", "较短")
    for lang, txt in STRINGS["error_spec_failed"].items():
        assert not any(b in txt for b in banned), lang
    assert STRINGS["error_spec_needs_detail"]["ar"]
