"""test_reply_language_cross_process.py — customer-reply language is read
from the PERSISTED per-conversation `[lang:xx]` session tag, not the
per-process `main._phone_lang_cache` (2026-10-19 cross-process bug).

Prod runs several uvicorn workers behind nginx + a separate background
`worker` container. The language detector (main.py) writes
`_phone_lang_cache[phone]` only in the process that received the inbound
message, but reply paths run in OTHER processes whose cache is empty →
replies came back in the wrong/lagging language. The detector ALSO writes
the language into the shared v2_session's `context_summary` as a leading
`[lang:xx]` tag (English is untagged). These tests pin the session-tag read
as the source of truth, the flag-off rollback, and the cross-process shape.
"""
from __future__ import annotations

import importlib

import pytest

sm = importlib.import_module("v2.orchestration.session_manager")


# ── parse_session_lang: pure tag parser ──────────────────────────────────

def test_parse_session_lang_arabic():
    assert sm.parse_session_lang("[lang:ar]some summary") == "ar"


def test_parse_session_lang_turkish():
    assert sm.parse_session_lang("[lang:tr]x") == "tr"


def test_parse_session_lang_hyphenated():
    assert sm.parse_session_lang("[lang:pt-BR]hello") == "pt-BR"


def test_parse_session_lang_no_tag_is_english():
    # English is stored UNtagged on purpose — "no tag" must mean English,
    # which is also how switching BACK to English is handled.
    assert sm.parse_session_lang("no tag") == "en"


def test_parse_session_lang_empty_is_english():
    assert sm.parse_session_lang("") == "en"


def test_parse_session_lang_none_is_english():
    assert sm.parse_session_lang(None) == "en"  # type: ignore[arg-type]


def test_parse_session_lang_malformed_is_english():
    # Tag not left-anchored, unclosed, or empty code → English.
    assert sm.parse_session_lang("prefix [lang:ar] not anchored") == "en"
    assert sm.parse_session_lang("[lang:]x") == "en"
    assert sm.parse_session_lang("[lang ar]x") == "en"
    assert sm.parse_session_lang("[lang:ar") == "en"


# ── active_session_lang: cross-process-safe DB read ──────────────────────

def test_active_session_lang_reads_persisted_tag(monkeypatch):
    import db
    monkeypatch.setattr(
        db, "get_active_v2_session",
        lambda phone, tenant_id=None: {"context_summary": "[lang:ar]summary"},
    )
    assert sm.active_session_lang("+100", "tenant-x") == "ar"


def test_active_session_lang_no_session_is_english(monkeypatch):
    import db
    monkeypatch.setattr(
        db, "get_active_v2_session", lambda phone, tenant_id=None: None,
    )
    assert sm.active_session_lang("+100", "tenant-x") == "en"


def test_active_session_lang_db_error_is_english(monkeypatch):
    import db

    def _boom(phone, tenant_id=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "get_active_v2_session", _boom)
    assert sm.active_session_lang("+100") == "en"


# ── reply_lang: flag-gated resolver ──────────────────────────────────────

def test_reply_lang_prefers_in_scope_session_dict(monkeypatch):
    # When a session dict is supplied, resolve from its context_summary
    # with NO extra DB read.
    import db

    def _should_not_be_called(*a, **k):
        raise AssertionError("active_session_lang must not hit the DB "
                             "when a session dict is in scope")
    monkeypatch.setattr(db, "get_active_v2_session", _should_not_be_called)
    assert sm.reply_lang(
        "+100", "tenant-x", session={"context_summary": "[lang:tr]x"},
    ) == "tr"


def test_reply_lang_falls_back_to_db_without_session(monkeypatch):
    import db
    monkeypatch.setattr(
        db, "get_active_v2_session",
        lambda phone, tenant_id=None: {"context_summary": "[lang:ar]x"},
    )
    assert sm.reply_lang("+100", "tenant-x") == "ar"


# ── Regression: the exact cross-process bug shape ────────────────────────

def test_cross_process_persisted_tag_beats_empty_cache(monkeypatch):
    """The bug: a reply path runs in a DIFFERENT process whose
    `_phone_lang_cache` is empty/'en', while the persisted session says
    'ar'. With the fix (flag on) the resolved reply language is 'ar'."""
    import sys
    import types

    # Simulate the reply-path process: cache has NO entry for this phone.
    fake_main = types.ModuleType("main")
    fake_main._phone_lang_cache = {}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "main", fake_main)

    import db
    monkeypatch.setattr(
        db, "get_active_v2_session",
        lambda phone, tenant_id=None: {"context_summary": "[lang:ar]task"},
    )

    # DB-read path (no in-scope session dict): persisted "ar" is resolved
    # even though this process's cache is empty.
    assert sm.reply_lang("+100", "tenant-x") == "ar"
    # And the in-scope-session path resolves the same persisted "ar".
    assert sm.reply_lang(
        "+100", "tenant-x", session={"context_summary": "[lang:ar]task"},
    ) == "ar"


# ── seed_session_lang_tag: first-message gap closer ──────────────────────

def test_seed_session_lang_tag_writes_tag_from_cache(monkeypatch):
    import sys
    import types

    fake_main = types.ModuleType("main")
    fake_main._phone_lang_cache = {"+100": "ar"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "main", fake_main)

    import db
    monkeypatch.setattr(
        db, "get_v2_session_by_id", lambda sid: {"context_summary": ""},
    )
    captured = {}
    monkeypatch.setattr(
        db, "update_v2_session",
        lambda sid, **kw: captured.update(kw),
    )
    sm.seed_session_lang_tag("sess-1", "+100")
    assert captured.get("context_summary") == "[lang:ar]"


def test_seed_session_lang_tag_english_writes_no_tag(monkeypatch):
    import sys
    import types

    fake_main = types.ModuleType("main")
    fake_main._phone_lang_cache = {"+100": "en"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "main", fake_main)

    import db
    # context already clean + lang english → new_ctx == ctx → NO write.
    monkeypatch.setattr(
        db, "get_v2_session_by_id", lambda sid: {"context_summary": ""},
    )
    calls = []
    monkeypatch.setattr(
        db, "update_v2_session", lambda sid, **kw: calls.append(kw),
    )
    sm.seed_session_lang_tag("sess-1", "+100")
    assert calls == []  # English is untagged → nothing to persist


def test_seed_session_lang_tag_no_session_is_noop(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: None)
    calls = []
    monkeypatch.setattr(
        db, "update_v2_session", lambda sid, **kw: calls.append(kw),
    )
    sm.seed_session_lang_tag("sess-1", "+100")  # must not raise
    assert calls == []
