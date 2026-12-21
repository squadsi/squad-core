"""Follow-up to deploys 4b / 5r (2026-11-08): the M4 migration card's translation cache
(v2/migration_owner.render) was keyed only by (language, text), but the shared language layer
renders Arabic in the READER's stored dialect.
One reader's cached Levantine render could be served to another Arabic reader (MSA) or vice
versa. Now keyed by (language, reader's dialect, text) — the closed-note cache's pattern.
All synthetic; translator / flag store mocked; no DB, no LLM.
"""
from __future__ import annotations

import asyncio

import pytest

from cost import context as cc
from v2 import closed_note_i18n as cni
from v2 import migration_owner as mo
from v2 import translate_polish as tp


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_one_register(monkeypatch):
    pass


ALEX = ("sess_alex", "alex_wa")        # stored SQ_AR_DIALECT=levantine (user scope)
OTHER = ("sess_other", "other_wa")     # nothing stored -> MSA
TENANT = "tenant_aa"
LEV, MSA = "شو بدك تعمل بملف تغيير قاعدة البيانات؟", "ماذا تريد أن تفعل بملف تغيير قاعدة البيانات؟"
EN = "What would you like to do with the database change file?"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for f in (cni.FLAG,):
        monkeypatch.delenv(f, raising=False)
    from flags import service
    monkeypatch.setattr(service, "get", lambda key, tenant_id=None, user_id=None, **k:
                        "levantine" if key == "SQ_AR_DIALECT" and user_id == ALEX[1] else None)
    mo._CACHE.clear()
    cni._CACHE.clear()
    tp._reader_cache.clear()
    tp._reader_cache.update({ALEX[0]: (ALEX[1], TENANT), OTHER[0]: (OTHER[1], TENANT)})
    yield
    mo._CACHE.clear()
    cni._CACHE.clear()
    tp._reader_cache.clear()


def _dialect_translator(calls):
    """Mock layer: the output depends on the dialect the REAL label resolves for the reader."""
    async def tr(text, lang):
        label = tp.lang_label(lang, "Arabic")
        calls.append((text, label))
        return LEV if "Levantine" in label else MSA
    return tr


async def _as(reader, coro_fn):
    tok = cc.update(session_id=reader[0], tenant_id=TENANT)
    try:
        return await coro_fn()
    finally:
        cc.reset(tok)


def _marking_translator(calls):
    async def tr(text, lang):
        mark = "شامي" if "Levantine" in tp.lang_label(lang, "Arabic") else "فصحى"
        calls.append(mark)
        out = []
        for ln in text.split("\n"):
            head, sep, rest = ln.partition(". ")
            if sep and head.isdigit():
                out.append(f"{head}. {mark} {rest}")
            else:
                out.append(f"{mark} {ln}" if ln.strip() else ln)
        return "\n".join(out)
    return tr
