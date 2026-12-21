"""Prod 2026-08-18: a clarify question shipped to a customer with the
translation layer's own reasoning printed in front of it —

  "هذا النص بالفعل باللغة العربية بالكامل، وليس هناك كلمات إنجليزية تقنية تحتاج
   إلى ترجمة أو الاحتفاظ بها. وفقاً للقاعدة 8، يجب إرجاع النص دون تغيير."

Root: main.py translates every outbound reply when the USER's language != en,
but the pipeline already emitted this clarify in Arabic. Translating ar→ar made
the model narrate `translate_from_english`'s Rule 8 instead of returning text.
The `_leak_signals` guard is English-only, so the Arabic narration slipped past.

Two deterministic defenses (no LLM in these tests):
  * same-language short-circuit skips the LLM entirely, and
  * `_is_translation_meta_leak` catches the narration in any language.
"""
import asyncio

import pytest

from v2.language_layer import (
    _is_translation_meta_leak,
    detect_language,
    translate_from_english,
)

# The exact string that shipped to the customer.
_LEAKED = (
    "هذا النص بالفعل باللغة العربية بالكامل، وليس هناك كلمات إنجليزية تقنية "
    "تحتاج إلى ترجمة أو الاحتفاظ بها. وفقاً للقاعدة 8، يجب إرجاع النص دون تغيير."
)
_CLEAN_Q = "في أي قسم من لوحة التحكم تحاول تعديل بيانات المستخدم؟"


def test_meta_leak_detects_the_real_shipped_string():
    assert _is_translation_meta_leak(_LEAKED) is True


def test_meta_leak_ignores_a_normal_arabic_question():
    assert _is_translation_meta_leak(_CLEAN_Q) is False


def test_meta_leak_english_forms():
    assert _is_translation_meta_leak("Per rule 8, return the text unchanged.")
    assert _is_translation_meta_leak("The text is already in the target language.")
    assert _is_translation_meta_leak("There are no translatable words here.")
    # a plain English bug report must not trip it
    assert not _is_translation_meta_leak(
        "The delete button on the users page returns a 404.")


def test_meta_leak_does_not_fire_on_legit_content():
    """fable FP probes (2026-08-18): the guard must NOT fall back to English on
    real customer content that happens to mention rules / 'unchanged' / 'already
    in …'. Each of these previously false-fired."""
    for legit in [
        "Firewall rule 2 blocks the webhook callback.",
        "ESLint rule 4 flags the unused import.",
        "القاعدة 3 للتحقق من كلمة المرور لا تعمل",          # 'validation rule 3'
        "الحذف يترك الصفوف الموجودة دون تغيير",             # 'leaves rows unchanged'
        "الزر موجود بالفعل باللوحة الجانبية",               # 'already in the side dashboard'
        "نحتاج ميزة الترجمة في الإعدادات",                  # 'need a translation feature'
    ]:
        assert not _is_translation_meta_leak(legit), legit


def test_same_language_shortcircuit_returns_input_without_llm(monkeypatch):
    """An already-Arabic reply, target=ar, must return verbatim and NEVER reach
    the LLM. NOTE: translate_from_english has a broad `except` that would swallow
    a raised AssertionError (fable caught this making the test tautological), so
    we RECORD calls and return a DISTINCT sentinel instead."""
    import claude_runner
    calls = []
    monkeypatch.setattr(
        claude_runner, "quick_llm",
        lambda *a, **k: (calls.append(1), "ترجمة زائفة")[1], raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit",
                        lambda _m: 1024, raising=False)
    out = asyncio.run(translate_from_english(_CLEAN_Q, "ar"))
    assert out == _CLEAN_Q and not calls


def test_mixed_reply_one_arabic_word_still_translates(monkeypatch):
    """Dominance gate: a mostly-English reply with a single Arabic word must NOT
    short-circuit — it must reach the translator (fable's worst-case: the English
    approval card with an Arabic user_message fallback)."""
    import claude_runner
    calls = []
    monkeypatch.setattr(claude_runner, "quick_llm",
                        lambda *a, **k: (calls.append(1), "بطاقة مترجمة")[1],
                        raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit",
                        lambda _m: 1024, raising=False)
    reply = ("Here is what I will do: add a rating (تقييم) page to the users "
             "section, wire the endpoint, and show results.")
    out = asyncio.run(translate_from_english(reply, "ar"))
    assert calls, "mostly-English reply must reach the translator, not skip"
    assert out == "بطاقة مترجمة"


def test_english_reply_still_reaches_translation(monkeypatch):
    """A genuinely English reply, target=ar, must NOT short-circuit — it must
    call the translator (proven by the sentinel return)."""
    import claude_runner
    monkeypatch.setattr(claude_runner, "quick_llm",
                        lambda *a, **k: "نص مترجم", raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit",
                        lambda _m: 1024, raising=False)
    out = asyncio.run(translate_from_english(
        "The delete user button returns a 404 error.", "ar"))
    assert out == "نص مترجم"


def test_guard_falls_back_when_llm_narrates_instructions(monkeypatch):
    """If the LLM narrates the rules (in Arabic) on a genuinely English input,
    the guard must drop the narration and fall back to the original text."""
    import claude_runner
    monkeypatch.setattr(claude_runner, "quick_llm",
                        lambda *a, **k: _LEAKED, raising=False)
    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda _t: ("m", None), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit",
                        lambda _m: 1024, raising=False)
    src = "The delete user button returns a 404 error."
    out = asyncio.run(translate_from_english(src, "ar"))
    assert out == src
    assert "القاعدة" not in out


def test_detect_language_baseline():
    # sanity: both the leak and the clean Q are Arabic (so the short-circuit
    # would have fired on the real clarify text).
    assert detect_language(_CLEAN_Q) == "ar"
    assert detect_language(_LEAKED) == "ar"
