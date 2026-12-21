"""Deploy 4b (2026-11-08): customer-card translation quality — leftover English words in
script-language translations are patched (prod: the Arabic M4 card shipped "قبل merging");
Arabic uses the reader's stored dialect (Levantine for the owner), else MSA. Synthetic."""
from __future__ import annotations

import asyncio

import pytest

from v2 import language_layer as ll
from v2 import translate_polish as tp


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_one_register(monkeypatch):
    pass


AR_LEAK = ("⚠️ مطلوب ملف تغيير لقاعدة البيانات. هذه الخطوة تغيّر نموذج البيانات:\n"
           "• MAS.Data/Models/MAS_DEF_User.cs · يضيف حقلين (firstSignin, userSource)\n"
           "أضف ملف تغيير قاعدة البيانات قبل merging لهذه التغييرات عبر GitHub.")
EN_SRC = ("⚠️ A database change file is needed. This step changes the data model:\n"
          "• `MAS.Data/Models/MAS_DEF_User.cs` · adds 2 fields (firstSignin, userSource)\n"
          "Before merging, add a database change file for these changes on GitHub.")


@pytest.fixture(autouse=True)
def _no_store(monkeypatch):
    from flags import service
    monkeypatch.setattr(service, "get", lambda *a, **k: None)
    tp._reader_cache.clear()


def test_leftover_english_word_found_but_paths_ids_and_terms_kept():
    shield = list(ll._protect_code(EN_SRC)[1].values())
    assert tp.leftover_words(AR_LEAK, shield, "ar") == ["merging"]


def test_patch_never_worse():
    assert tp.patch_leftovers(AR_LEAK, [], "ar", ask=lambda w, l: {"merging": "merging"}) == AR_LEAK   # no script
    def boom(w, l):
        raise RuntimeError("down")
    assert tp.patch_leftovers(AR_LEAK, [], "ar", ask=boom) == AR_LEAK


def test_guarded_translator_prompt_carries_dialect(monkeypatch):
    from v2 import translate_guard as tg
    monkeypatch.setattr(tp, "_reader", lambda: ("alex", ""))
    from flags import service
    monkeypatch.setattr(service, "get", lambda *a, **k: "levantine")
    seen = {}

    def fake(call, attempts, **kw):
        seen["sys"] = attempts[0][0]
        return "<out>تمام</out>"
    monkeypatch.setattr(tg, "guarded_complete", fake)
    asyncio.run(ll._guarded_translate("Done", "ar", "Done", {}))
    assert "Levantine" in seen["sys"]
    assert "Squad and squad-core are names" in seen["sys"]   # prod proof: "Squad" was translated as a word


def test_translate_from_english_end_to_end_patches_ar(monkeypatch):
    async def raw(text, lang):
        return AR_LEAK
    monkeypatch.setattr(ll, "_translate_from_english_raw", raw)
    monkeypatch.setattr(tp, "_ask_llm", lambda words, label: {w: "الدمج" for w in words})
    out = asyncio.run(ll.translate_from_english(EN_SRC, "ar"))
    assert "merging" not in out and "الدمج" in out and "MAS.Data/Models/MAS_DEF_User.cs" in out
