"""Tests for the channel progress-message humanizer in spec_pipeline.

Covers the helpers behind the `💭 … — Analysis: …` bubbles and the
internal-tool-name suppression — the 2026-05-20 work to stop leaking
raw tool names (`atlas_endpoint`) and noisy model monologue to
customers on Slack / WhatsApp.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from v2.orchestration.spec_pipeline import (
    _clean_progress_sentence,
    _internal_tool_label,
    _pretty_progress_enabled,
    _rephrase_progress,
)

pytestmark = pytest.mark.usefixtures("stub_model_resolver")  # no hidden default model in squad-core

# ── _internal_tool_label — kill the raw-tool-name leak ───────────────────

def test_atlas_endpoint_is_not_leaked():
    # The exact name that leaked to a customer ("⚙️ … Planning:
    # atlas_endpoint") must map to a friendly phrase.
    label = _internal_tool_label("atlas_endpoint")
    assert label is not None
    assert "atlas" not in label.lower()
    assert label == "mapping the codebase"


def test_atlas_prefix_variants_mapped():
    for name in ("atlas_search", "atlas_symbol", "atlas_file", "atlas_anything"):
        assert _internal_tool_label(name) == "mapping the codebase"


def test_unknown_internal_tool_suppressed():
    # An unrecognized internal tool produces NO bubble (None) rather
    # than leaking its raw name.
    assert _internal_tool_label("some_private_tool_v3") is None
    assert _internal_tool_label("") is None


def test_label_is_case_insensitive():
    assert _internal_tool_label("ATLAS_ENDPOINT") == "mapping the codebase"


# ── _clean_progress_sentence ─────────────────────────────────────────────

def test_clean_takes_first_sentence():
    text = "Found the bug. Now I'll write the fix. And then test it."
    assert _clean_progress_sentence(text) == "Found the bug."


def test_clean_strips_markdown_emphasis():
    assert _clean_progress_sentence("**Checking the service layer**") == \
        "Checking the service layer"


def test_clean_handles_newline_split():
    assert _clean_progress_sentence("Reading the controller\nnext step") == \
        "Reading the controller"


def test_clean_empty_input():
    assert _clean_progress_sentence("") == ""
    assert _clean_progress_sentence("   ") == ""


def test_flag_on(monkeypatch):
    assert _pretty_progress_enabled() is True


# ── _rephrase_progress — LLM rewrite, three outcomes ─────────────────────

def test_rephrase_returns_clean_line():
    with patch("v2.brain.classify", return_value={"message": "Checking the quiz scoring logic"}):
        out = _rephrase_progress("الآن سأبحث عن MatchedPairsDTO", "sess-1")
    assert out == "Checking the quiz scoring logic"


def test_rephrase_empty_message_when_contentless():
    # Model judged the note contentless → returns "" (caller skips bubble).
    with patch("v2.brain.classify", return_value={"message": ""}):
        out = _rephrase_progress("ok", "sess-1")
    assert out == ""


def test_rephrase_returns_none_on_classify_failure():
    # classify() returns {} on total LLM failure → None (caller falls
    # back to the cleaned raw sentence).
    with patch("v2.brain.classify", return_value={}):
        out = _rephrase_progress("Found the endpoint", "sess-1")
    assert out is None


def test_rephrase_returns_none_on_exception():
    with patch("v2.brain.classify", side_effect=RuntimeError("bedrock down")):
        out = _rephrase_progress("Found the endpoint", "sess-1")
    assert out is None


def test_rephrase_calls_classify_with_dialogue_classification_tier():
    """2026-05-25: task_type was 'routing'; changed to
    'dialogue_classification'. The old routing chain put
    deepseek-v4-flash (non-thinking, prose-first) at P1, which
    truncated mid-JSON and triggered chain-walks to haiku + v3.2
    that raised in real traffic — 2 wasted Bedrock calls per
    progress message. dialogue_classification's P1 is haiku-4.5
    which emits clean ```json {"message":"..."} for this prompt.
    Direct hit, no chain walk."""
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return {"message": "done"}

    with patch("v2.brain.classify", side_effect=_capture):
        _rephrase_progress("some note", "sess-7")

    # dialogue_classification tier (Haiku 4.5 primary), no escalation
    # for a cosmetic rewrite, and the session id flows through for
    # cost attribution.
    assert captured["task_type"] == "dialogue_classification"
    assert captured["escalate_on_fail"] is False
    assert captured["session_id"] == "sess-7"
    assert captured["kind"] == "progress_humanize"
