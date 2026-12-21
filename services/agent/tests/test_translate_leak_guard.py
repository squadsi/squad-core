"""Prod 2026-10-21 ~04:28 UTC (Slack, tenant_aa43b315…): the Arabic plan card
reached the customer prefixed with the translator model's own narration
(language_layer.translate_from_english, stage metadata = claude-haiku-5-5).

These tests pin the translate-leak-guard behaviour on that exact output and
variants: envelope extraction, meta + wrong-language detection, salvage, one
strict retry on a different stage, deterministic fallback, and the same guard
on the audience plain rewrite and the clarify-question translator. No LLM.
"""
import asyncio

import pytest

from v2 import translate_guard as tg

_PLAN_AR = (
    "📋 *الخطة*\n\n"
    "سنضيف زر تصدير إلى صفحة التقارير حتى يتمكن المستخدمون من تنزيل النتائج.\n"
    "1. إضافة الزر في أعلى الصفحة\n"
    "2. تنزيل الملف بصيغة CSV"
)
# The exact text that shipped (meta header + English narration + lone "." + plan).
_LEAKED = (
    "ترجمة البيانات السابقة إلى العربية، مع الحفاظ على العناصر المحمية كما هي:\n\n"
    "I'll translate the message while keeping placeholders byte-identical.\n\n"
    ".\n\n"
    "Wait—I need to be careful: the instructions say output only the translation. "
    "Here's the translation.\n\n" + _PLAN_AR
)
_SRC_EN = (
    "📋 *The plan*\n\n"
    "We will add an export button to the reports page so users can download the results.\n"
    "1. Add the button at the top of the page\n"
    "2. Download the file as CSV"
)


@pytest.fixture(autouse=True)
def _guard_on(monkeypatch):
    monkeypatch.delenv("SQ_TRANSLATE_RETRY_TASK", raising=False)


def _patch_llm(monkeypatch, replies, calls):
    import claude_runner

    def fake(*a, **k):
        calls.append(k.get("task_type"))
        r = replies[min(len(calls) - 1, len(replies) - 1)]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(claude_runner, "quick_llm", fake, raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit", lambda _m: 1024, raising=False)


# ── detector ─────────────────────────────────────────────────────────────

def test_exact_leak_is_detected():
    assert tg.leak_reason(_LEAKED, "ar", _SRC_EN)


@pytest.mark.parametrize("line", [
    "ترجمة البيانات السابقة إلى العربية، مع الحفاظ على العناصر المحمية كما هي:",
    "مع الحفاظ على العناصر المحمية كما هي",
    "I'll translate the message while keeping placeholders byte-identical.",
    "Wait—I need to be careful: the instructions say output only the translation.",
    "Here's the translation.",
    "Here is the Arabic translation:",
    "Let me translate this carefully.",
    "I will preserve the placeholders as-is.",
    "إليك الترجمة:",
    "سأقوم بترجمة الرسالة",
    "Translation:",
    "<out>نص</out>",
])
def test_meta_variants_detected(line):
    assert tg.leak_reason(line + "\n" + _PLAN_AR, "ar", _SRC_EN), line


def test_english_sentence_in_arabic_answer_is_language_mismatch():
    out = _PLAN_AR + "\nThis is a note that the model added on its own."
    assert tg.leak_reason(out, "ar", _SRC_EN) == "lang_mismatch"


def test_clean_arabic_with_inline_technical_terms_passes():
    out = "سنضيف endpoint جديد في ⟦0⟧ ونحدّث migration الخاص بـ Postgres.\n✅ Approve\n❌ Cancel"
    src = "We add a new endpoint in ⟦0⟧ and update the Postgres migration.\n✅ Approve\n❌ Cancel"
    assert tg.leak_reason(out, "ar", src) is None
    assert tg.leak_reason(_PLAN_AR, "ar", _SRC_EN) is None


def test_untranslated_source_line_is_not_a_leak():
    src = "Looks good — go ahead now\nWe add a page."
    out = "Looks good — go ahead now\nسنضيف صفحة."
    assert tg.leak_reason(out, "ar", src) is None


def test_meta_word_present_in_source_is_content_not_leak():
    src = "Keep the input placeholders unchanged on the signup form."
    assert tg.leak_reason("Keep the input placeholders unchanged on the signup form, please.", "en", src) is None


def test_english_rewrite_with_normal_promises_is_clean():
    src = "We will send you an update when the change is live."
    assert tg.leak_reason("I'll keep you posted and make sure you get an update when it is live.", "en", src) is None


# ── envelope / mask / salvage / fallback ─────────────────────────────────

def test_extract_takes_only_the_last_out_block():
    raw = "I'll translate it.\n<out>draft</out>\nWait.\n<out>" + _PLAN_AR + "</out>\nDone."
    assert tg.extract(raw) == _PLAN_AR
    assert tg.extract("noise <out>" + _PLAN_AR) == _PLAN_AR   # cut-off closing tag
    assert tg.extract(_PLAN_AR) == _PLAN_AR


def test_tokens_roundtrip():
    assert tg.to_tokens("a __PROTECTED_0__ b __PROTECTED_12__") == "a ⟦0⟧ b ⟦12⟧"
    assert tg.from_tokens("a ⟦ 0 ⟧ b ⟦12⟧") == "a __PROTECTED_0__ b __PROTECTED_12__"


def test_salvage_recovers_the_plan_from_the_exact_leak():
    assert tg.salvage(_LEAKED, "ar", _SRC_EN) == _PLAN_AR


def test_salvage_refuses_when_meta_is_interleaved():
    mixed = _PLAN_AR.replace("\n1.", "\nHere's the translation.\n1.")
    assert tg.salvage(mixed, "ar", _SRC_EN) is None


def test_fallback_uses_i18n_template_lines():
    from i18n.strings import STRINGS
    en, ar = STRINGS["received_processing"]["en"], STRINGS["received_processing"]["ar"]
    assert tg.fallback_text(en + "\nfree text line", "ar") == ar + "\nfree text line"
    assert tg.fallback_text("free text", "ar") == "free text"


# ── translate_from_english end-to-end (stubbed LLM) ──────────────────────

def test_translate_exact_leak_never_reaches_customer(monkeypatch):
    from v2.language_layer import translate_from_english
    calls = []
    _patch_llm(monkeypatch, [_LEAKED], calls)
    out = asyncio.run(translate_from_english(_SRC_EN, "ar"))
    assert out == _PLAN_AR          # salvaged: meta paragraphs cut, no retry needed
    for bad in ("ترجمة البيانات السابقة", "العناصر المحمية", "I'll translate", "Wait", "placeholders"):
        assert bad not in out


def test_translate_retries_on_a_different_stage_then_succeeds(monkeypatch):
    from v2.language_layer import translate_from_english
    calls = []
    hopeless = "I'll translate this.\nHere's the translation: " + _PLAN_AR   # one paragraph, can't salvage
    _patch_llm(monkeypatch, [hopeless, "<out>" + _PLAN_AR + "</out>"], calls)
    out = asyncio.run(translate_from_english(_SRC_EN, "ar"))
    assert out == _PLAN_AR
    assert calls == ["metadata", "analysis"]


def test_translate_double_leak_falls_back_to_original(monkeypatch):
    from v2.language_layer import translate_from_english
    calls = []
    hopeless = "Wait — the instructions say output only the translation. " + _PLAN_AR
    _patch_llm(monkeypatch, [hopeless], calls)
    out = asyncio.run(translate_from_english(_SRC_EN, "ar"))
    assert out == _SRC_EN and len(calls) == 2


def test_translate_llm_error_falls_back_to_original(monkeypatch):
    from v2.language_layer import translate_from_english
    calls = []
    _patch_llm(monkeypatch, [RuntimeError("bedrock down")], calls)
    assert asyncio.run(translate_from_english(_SRC_EN, "ar")) == _SRC_EN


def test_translate_masks_code_and_never_mentions_placeholders(monkeypatch):
    from v2.language_layer import translate_from_english
    seen = {}
    import claude_runner

    def fake(messages=None, **k):
        seen["system"] = messages[0]["content"]
        seen["user"] = messages[1]["content"]
        return "<out>اقرأ ⟦0⟧ ثم افتح ⟦1⟧</out>"
    monkeypatch.setattr(claude_runner, "quick_llm", fake, raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit", lambda _m: 1024, raising=False)
    out = asyncio.run(translate_from_english(
        "Read `config.yaml` then open https://example.com/a/b", "ar"))
    assert "`config.yaml`" in out and "https://example.com/a/b" in out
    assert "⟦0⟧" in seen["user"] and "__PROTECTED_" not in seen["user"]
    assert "byte-identical" not in seen["system"] and "placeholder" not in seen["system"].lower()


def test_flag_off_is_legacy(monkeypatch):
    from v2.language_layer import translate_from_english
    calls = []
    _patch_llm(monkeypatch, ["نص مترجم"], calls)
    assert asyncio.run(translate_from_english("The delete button returns a 404 error.", "ar")) == "نص مترجم"
    assert calls == ["metadata"]


# ── audience plain rewrite + clarify-question translator ─────────────────

def test_audience_rewrite_leak_retries_then_scrub_fallback(monkeypatch):
    import v2.language_layer as ll
    from v2 import audience as aud
    seen = []

    async def fake_llm(system, text, task_type="metadata"):
        seen.append(task_type)
        return "I'll rewrite the message for a non-technical reader. Here's the rewritten version: " + _PLAN_AR

    async def fake_tr(text, lang):
        return "ترجمة نظيفة"
    monkeypatch.setattr(aud, "_llm", fake_llm)
    monkeypatch.setattr(ll, "translate_from_english", fake_tr)
    out = asyncio.run(aud.render(_SRC_EN, lang="ar", level=aud.NON_TECHNICAL))
    assert seen == ["metadata", "analysis"]
    assert out == "ترجمة نظيفة" and "I'll" not in out


def test_audience_rewrite_salvages_the_exact_leak(monkeypatch):
    from v2 import audience as aud

    async def fake_llm(system, text, task_type="metadata"):
        assert "<out>" in system
        return _LEAKED
    monkeypatch.setattr(aud, "_llm", fake_llm)
    out = asyncio.run(aud.render(_SRC_EN, lang="ar", level=aud.NON_TECHNICAL))
    assert "العناصر المحمية" not in out and "Wait" not in out and "سنضيف زر تصدير" in out


def test_smart_question_leak_falls_back_to_english(monkeypatch):
    from v2.reasoning import smart_questions as sq
    calls = []
    _patch_llm(monkeypatch, ["Here's the translation: هل يمكنك توضيح الصفحة؟"], calls)
    q = "Can you point me to where in the app you see this issue?"
    assert sq._translate_question(q, "ar") == q and len(calls) == 2


def test_smart_question_clean_translation(monkeypatch):
    from v2.reasoning import smart_questions as sq
    calls = []
    _patch_llm(monkeypatch, ["<out>أين ترى هذه المشكلة في التطبيق؟</out>"], calls)
    assert sq._translate_question("Where in the app do you see this issue?", "ar") == \
        "أين ترى هذه المشكلة في التطبيق؟"
