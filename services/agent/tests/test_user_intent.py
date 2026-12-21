"""
tests/test_user_intent.py — unit tests for the strict intent parser
used in the spec-approval and confirmation phases.
"""
from __future__ import annotations

import pytest

from v2.orchestration.user_intent import (
    EMOJI_APPROVE,
    EMOJI_CANCEL,
    EMOJI_REVISE,
    parse_confirmation,
    parse_user_intent,
)

# ═════════════════════════════════════════════════════════════════════
# parse_user_intent — spec_pending_approval phase
# ═════════════════════════════════════════════════════════════════════


class TestParseBasicIntents:
    """Every input shape the user said they want. No inference."""

    @pytest.mark.parametrize("text,expect_action", [
        ("✅ Approve all", "approve"),
        ("✅ all", "approve"),
        ("Approve all", "approve"),
        ("✅ Approve", "approve"),
        ("✅", "approve"),
        ("approve", "approve"),
        ("approve all", "approve"),
        ("APPROVE ALL", "approve"),
        ("approve  all  ", "approve"),
    ])
    def test_approve_all_forms(self, text, expect_action):
        p = parse_user_intent(text, n_points=3)
        assert p.action == expect_action, p.error
        assert p.scope == "all"
        assert p.points == []

    @pytest.mark.parametrize("text", [
        "📝 Revise all",
        "Revise all",
        "📝 Revise",
        "📝",
        "revise",
        "REVISE all",
    ])
    def test_revise_all_forms(self, text):
        p = parse_user_intent(text, n_points=3)
        assert p.action == "revise", p.error
        assert p.scope == "all"

    @pytest.mark.parametrize("text", [
        "❌ Cancel",
        "❌",
        "cancel",
        "CANCEL",
        "❌ cancel all",
        "cancel now",
    ])
    def test_cancel_forms(self, text):
        p = parse_user_intent(text, n_points=3)
        assert p.action == "cancel", p.error

    def test_confirm_synonym_maps_to_approve(self):
        p = parse_user_intent("confirm", n_points=3)
        assert p.action == "approve"

    def test_yes_synonym_maps_to_approve(self):
        p = parse_user_intent("yes", n_points=3)
        assert p.action == "approve"

    def test_no_synonym_maps_to_cancel(self):
        p = parse_user_intent("no", n_points=3)
        assert p.action == "cancel"


class TestParseScope:
    """Point-number scoping — 1-indexed, comma/space separated."""

    def test_single_point(self):
        p = parse_user_intent("Approve 2", n_points=5)
        assert p.action == "approve"
        assert p.scope == "points"
        assert p.points == [2]

    def test_multiple_comma(self):
        p = parse_user_intent("Approve 1,3,5", n_points=5)
        assert p.scope == "points"
        assert p.points == [1, 3, 5]

    def test_multiple_space(self):
        p = parse_user_intent("Approve 2 4", n_points=5)
        assert p.points == [2, 4]

    def test_mixed_sep(self):
        p = parse_user_intent("approve 1, 3 5", n_points=5)
        assert p.points == [1, 3, 5]

    def test_emoji_plus_scope(self):
        p = parse_user_intent("📝 2,4", n_points=5)
        assert p.action == "revise"
        assert p.points == [2, 4]

    def test_emoji_keyword_scope(self):
        p = parse_user_intent("📝 Revise 3", n_points=5)
        assert p.action == "revise"
        assert p.points == [3]

    def test_dedup_duplicate_points(self):
        p = parse_user_intent("Approve 1,1,3,3", n_points=5)
        assert p.points == [1, 3]


class TestParseFeedback:
    """Trailing free text after the scope is captured as feedback."""

    def test_feedback_after_point(self):
        p = parse_user_intent(
            "Revise 2 make it async", n_points=5,
        )
        assert p.action == "revise"
        assert p.points == [2]
        assert "make it async" in p.feedback

    def test_feedback_after_all(self):
        p = parse_user_intent(
            "Revise all add error handling everywhere", n_points=5,
        )
        assert p.action == "revise"
        assert p.scope == "all"
        assert "add error handling" in p.feedback

    def test_feedback_after_emoji_only(self):
        p = parse_user_intent("📝 2: use Sonnet not GLM", n_points=5)
        assert p.action == "revise"
        assert p.points == [2]
        assert "Sonnet" in p.feedback


class TestOutOfRange:
    """Invalid point numbers are surfaced as errors, not silently
    clamped or ignored."""

    def test_too_high(self):
        p = parse_user_intent("Approve 99", n_points=5)
        assert p.action == ""
        assert "1-5" in p.error

    def test_zero_is_out_of_range(self):
        p = parse_user_intent("Approve 0", n_points=5)
        assert p.action == ""
        assert "out of range" in p.error.lower()

    def test_negative_treated_as_garbage(self):
        p = parse_user_intent("Approve -2", n_points=5)
        assert p.action == ""


class TestConflicts:
    """Emoji + keyword must agree. Mismatch = error."""

    def test_approve_with_revise_keyword(self):
        p = parse_user_intent("✅ Revise 2", n_points=5)
        assert p.action == ""
        assert "disagree" in p.error.lower() or "Pick one" in p.error

    def test_cancel_with_approve_keyword(self):
        p = parse_user_intent("❌ Approve", n_points=5)
        assert p.action == ""


class TestGarbage:
    """Inputs that don't match any intent are rejected cleanly — no
    silent revise. This is the core behavior change from the 2026-04-19
    bug where typing anything auto-regenerated the spec."""

    @pytest.mark.parametrize("text", [
        "hello",
        "make it faster",
        "i don't know",
        "1, 3",        # numbers without intent keyword
        "2",
        "what?",
        "   ",
        "",
    ])
    def test_rejected_with_error(self, text):
        p = parse_user_intent(text, n_points=5)
        assert p.action == "", f"Should not auto-dispatch: {text!r}"
        assert p.error, f"Should surface error: {text!r}"


# ═════════════════════════════════════════════════════════════════════
# parse_confirmation — spec_pending_confirmation phase (narrow)
# ═════════════════════════════════════════════════════════════════════


class TestParseConfirmation:
    def test_approve_emoji(self):
        p = parse_confirmation("✅")
        assert p.action == "approve"

    def test_cancel_emoji(self):
        p = parse_confirmation("❌")
        assert p.action == "cancel"

    def test_confirm_keyword(self):
        p = parse_confirmation("confirm")
        assert p.action == "approve"

    def test_back_keyword(self):
        p = parse_confirmation("back")
        assert p.action == "cancel"

    def test_yes_keyword(self):
        p = parse_confirmation("yes")
        assert p.action == "approve"

    def test_no_keyword(self):
        p = parse_confirmation("no")
        assert p.action == "cancel"

    @pytest.mark.parametrize("text", [
        "make it async instead of sync",
        "use Sonnet not GLM",
        "the API should support bulk inserts",
    ])
    def test_free_text_is_feedback(self, text):
        p = parse_confirmation(text)
        assert p.action == ""          # no intent — append to buffer
        assert p.feedback == text

    def test_empty_is_noop(self):
        p = parse_confirmation("")
        assert p.action == ""
        assert p.feedback == ""


# ═════════════════════════════════════════════════════════════════════
# Regression — 2026-04-19 approval loop
# ═════════════════════════════════════════════════════════════════════


class TestApprovalLoopRegression:
    """The prior bug: typed ✅ during spec_pending_approval was
    classified as revise, kicking off a regenerate with "✅" as
    feedback. Every click looped. New grammar MUST classify ✅ as
    approve unambiguously, with any scope."""

    def test_bare_check_is_approve_not_revise(self):
        p = parse_user_intent("✅", n_points=5)
        assert p.action == "approve"
        assert p.scope == "all"

    def test_check_with_text_after_is_still_approve(self):
        # User hits ✅ and then keeps typing — still approve,
        # trailing text becomes feedback (approve doesn't use it
        # but it's captured for audit).
        p = parse_user_intent("✅ approve all do it", n_points=5)
        assert p.action == "approve"


def test_freetext_note_is_not_a_standalone_intent():
    """Root of the 2026-09-09 'Send one of:' bug: the note a customer types
    after clicking 📝 Revise (e.g. 'only backend') is NOT a standalone grammar
    command — parse_user_intent returns no action + the 'Send one of:' error.
    The approval-gate handlers must therefore CAPTURE substantive free text as
    revise feedback, not dead-end it."""
    p = parse_user_intent("only backend", 5)
    assert p.action == "", "'only backend' must not parse as a standalone intent"
    assert p.error and "Send one of" in p.error


def test_both_approval_gates_capture_freetext_as_revise():
    """Both approval-gate handlers in spec_orchestrator (the spec approval gate
    and the analyses/plans gate) must route substantive no-action text to a
    revise (feedback=text) instead of returning the strict-grammar dead-end.
    Read the source file directly (no import — the module is heavy)."""
    import os
    agent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(
        os.path.join(agent_dir, "v2", "orchestration", "spec_orchestrator.py"),
        encoding="utf-8",
    ).read()
    assert src.count("substantive free text") >= 2, (
        "both gates (spec approval + analyses/plans) must capture free text as revise"
    )
    assert 'action="revise", scope="all", points=[], feedback=text' in src


def test_looks_like_revise_note_filters_affirmations():
    """fable review 2026-09-09: the approval-gate free-text→revise capture must
    NOT fire on a bare affirmation/ack ('ok', 'تمام', '👌') — else a customer
    who meant approve gets a revise-all window and their next ✅ fires a
    destructive whole-plan regenerate. Real change notes still route to revise."""
    from v2.orchestration.user_intent import looks_like_revise_note
    for t in ["only backend", "make it shorter", "بدي backend بس",
              "change the endpoint", "backend only please"]:
        assert looks_like_revise_note(t), f"real note should be revise: {t!r}"
    for t in ["ok", "okay", "yes", "\U0001f44c", "تمام", "شكرا", "ماشي", "go",
              "thanks", "", "   ", "k", "no", "\U0001f44d"]:
        assert not looks_like_revise_note(t), f"affirmation/noise should NOT: {t!r}"
