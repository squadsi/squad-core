"""test_text_intents.py — the intent predicates that OUTLIVED the frozen
orchestrators (extracted verbatim in excellence P0.3), plus the unified
kill registry. Replaces the deleted test_session_kill.py coverage for
exactly the pieces that still run.
"""
from __future__ import annotations

from v2.orchestration.text_intents import (
    _is_approval,
    _is_cancel,
    _is_rejection,
    _normalize_action,
)

# ── approval ─────────────────────────────────────────────────────────────


def test_checkmark_and_words_approve():
    for t in ("✅", "✅ looks good", "yes", "YES", "Yes",
              "yes.", "yes!", "  yes  ", "ok", "approve", "نعم",
              "نَعَم",  # diacritics stripped
              "موافق", "تمام"):
        assert _is_approval(t) is True, t


def test_substring_yes_is_not_approval():
    for t in ("yes please fix the bug", "okay so the issue is",
              "yesterday it broke", ""):
        assert _is_approval(t) is False, t


# ── rejection ────────────────────────────────────────────────────────────


def test_rejection_words_and_emoji():
    for t in ("❌", "no", "reject", "لا", "رفض"):
        assert _is_rejection(t) is True, t
    for t in ("nothing works", "note this down", ""):
        assert _is_rejection(t) is False, t


# ── cancel ───────────────────────────────────────────────────────────────


def test_cancel_multilingual():
    for t in ("cancel", "stop", "إلغاء", "الغاء", "توقف",
              "iptal", "cancelar", "annuler"):
        assert _is_cancel(t) is True, t
    for t in ("please cancel my subscription task and refund", ""):
        assert _is_cancel(t) is False, t  # whole-message match only


def test_normalize_action_unicode_safe():
    assert _normalize_action("  نَعَم!  ") == "نعم"
    assert _normalize_action("YES.") == "yes"
    assert _normalize_action("") == ""


# ── kill registry (the P0.3 unification) ─────────────────────────────────


def test_kill_signal_is_instant_and_bounded(monkeypatch):
    from v2.orchestration import kill_registry as kr
    kr._killed_sessions.clear()
    kr.kill_session("sess_a")
    # instant: no cache, no DB touched
    assert kr.is_session_active("sess_a") is False
    # re-kill moves to end (survives eviction pressure)
    kr.kill_session("sess_b")
    kr.kill_session("sess_a")
    assert list(kr._killed_sessions) == ["sess_b", "sess_a"]


def test_kill_registry_is_the_single_source():
    """The split-brain bug: close() wrote V1's dict while the pipeline
    read V2's. Both consumers must import from kill_registry now."""
    import inspect
    import pathlib

    from v2.orchestration import session_manager
    src = inspect.getsource(session_manager)
    assert "from v2.orchestration.kill_registry import _kill_session" in src
    assert "from v2.orchestration.kill_registry import _notify_requester_on_close" in src
    root = pathlib.Path(__file__).resolve().parents[1]
    pipe = (root / "v2" / "orchestration" / "spec_pipeline.py").read_text()
    assert "from v2.orchestration.kill_registry import _is_session_active" in pipe
    assert "session_orchestrator_v2 import _is_session_active" not in pipe


def test_cache_invalidation(monkeypatch):
    from v2.orchestration import kill_registry as kr
    kr._session_active_cache["sess_c"] = (True, 9999999999.0)
    assert kr.is_session_active("sess_c") is True  # cache hit, no DB
    kr.invalidate_session_cache("sess_c")
    assert "sess_c" not in kr._session_active_cache
