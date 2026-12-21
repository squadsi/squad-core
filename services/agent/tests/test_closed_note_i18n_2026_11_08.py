"""Deploy 5 (reduced, on deploy 4b) — closed-note-i18n (2026-11-08, owner-approved scope).

The closed-plan note is composed in English (same-thread wording kept) and rendered ONCE in the
request's STORED language (ar / tr / de …), pre-localized, through the shared language layer — i.e.
deploy 4b's path: leftover English patched and Arabic in the reader's stored
dialect. All synthetic; translator mocked.
"""
from __future__ import annotations

import re

import pytest

from cost import context as cc
from v2 import closed_note_i18n as cni
from v2 import language_layer as ll
from v2 import prelocalized as pl
from v2 import translate_polish as tp


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_one_register(monkeypatch):
    pass


RTL = re.compile("[\u200e\u200f\u2066-\u2069]")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for f in (cni.FLAG,):
        monkeypatch.delenv(f, raising=False)
    cni._CACHE.clear()
    tp._reader_cache.clear()
    from flags import service
    monkeypatch.setattr(service, "get", lambda *a, **k: None)     # nothing stored = MSA
    yield
    cni._CACHE.clear()
    tp._reader_cache.clear()


EN_NOTE = "ℹ️ That plan is closed, so I didn't act on it. I have 2 questions for you first, here in this thread."
CANNED = {
    "ar": "ℹ️ هذه الخطة مغلقة، لذلك لم أتخذ أي إجراء عليها. لديّ سؤالان لك أولًا، هنا في هذه المحادثة.",
    "tr": "ℹ️ Bu plan kapalı, bu yüzden üzerinde işlem yapmadım. Önce size 2 sorum var, burada, bu konuşmada.",
    "de": "ℹ️ Dieser Plan ist geschlossen, daher habe ich nichts unternommen. Ich habe zuerst 2 Fragen an Sie, hier in diesem Thread.",
}


def _session(lang, sid="d9c37f5f", phone="u1"):
    return {"id": sid, "tenant_id": "tenant_aa", "phone": phone, "state": "cancelled",
            "context_summary": "", "data": {"anchor": {"lang": lang, "channel": "slack",
                                                       "chat_id": "D1", "root": "179.1"}}}


def _translator(calls):
    async def _t(text, lang):
        calls.append((text, lang))
        return CANNED[lang]
    return _t


async def _async(v):
    return v
