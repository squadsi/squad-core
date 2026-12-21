"""2026-07-22 — the REAL revise-flow root cause (superseded _strip_revise_glyphs).

Two parser bugs broke the revise flow, each sending the user's note to the
new-task "1 or 2" menu instead of applying it:
  A. `:memo:` (Slack shortcode) + pencil variants weren't recognized as revise.
  B. `📝 <free-text note>` errored with "could not parse scope" because the
     text after the emoji was parsed as a point-scope, not feedback.
"""
import importlib

ui = importlib.import_module("v2.orchestration.user_intent")
parse = ui.parse_user_intent


class TestShortcodesAndVariants:
    def test_slack_memo_shortcode(self):
        p = parse(":memo:", 3)
        assert p.action == "revise" and p.feedback == ""

    def test_memo_shortcode_with_note(self):
        p = parse(":memo: also add the admin panel", 3)
        assert p.action == "revise"
        assert p.feedback == "also add the admin panel"

    def test_pencil_variants(self):
        for g in ("✏️", "✏", ":pencil:", ":pencil2:"):
            assert parse(g, 3).action == "revise", g

    def test_approve_cancel_shortcodes(self):
        assert parse(":white_check_mark:", 3).action == "approve"
        assert parse(":x:", 3).action == "cancel"


class TestFreeTextFeedback:
    def test_emoji_plus_prose_is_feedback(self):
        # THE bug: prose after 📝 must be feedback, not a scope error.
        p = parse("📝 also newpanel and admin panel", 3)
        assert p.action == "revise"
        assert p.scope == "all"
        assert p.feedback == "also newpanel and admin panel"

    def test_bare_emoji_waits_for_note(self):
        p = parse("📝", 3)
        assert p.action == "revise" and p.feedback == ""

    def test_scope_plus_feedback_still_parses(self):
        p = parse("📝 2 fix the coupon box", 5)
        assert p.action == "revise"
        assert p.scope == "points" and p.points == [2]
        assert p.feedback == "fix the coupon box"

    def test_revise_all_with_note(self):
        p = parse("📝 all move it below the price", 5)
        assert p.action == "revise" and p.scope == "all"
        assert "below the price" in p.feedback


class TestGuardsPreserved:
    def test_malformed_numeric_scope_still_errors(self):
        # A digit-bearing bad token stays a strict error (not silent approve).
        assert parse("Approve -2", 5).action == ""

    def test_plain_prose_without_emoji_is_not_a_command(self):
        # Bare prose at the approval gate isn't a command (needs an open window).
        assert parse("also newpanel and admin panel", 3).action == ""
