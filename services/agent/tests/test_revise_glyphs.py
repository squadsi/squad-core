"""2026-07-22 incident — the revise trigger glyph must not be eaten as feedback.

The user clicks 📝 to revise; the emoji arrived AS the message and got stuffed
into `feedback` ("📝"). Because it was non-empty, the "revise with no feedback
yet → open empty window + WAIT for the note" branch was skipped, the window
consumed the emoji, and the user's REAL revision text (typed next) then hit the
new-task disambiguation menu instead of being applied.
"""
import importlib

import pytest

so = importlib.import_module("v2.orchestration.spec_orchestrator")


@pytest.mark.parametrize("bare", ["📝", ":memo:", "  📝 ", "✏️", "✏",
                                  ":pencil:", ":pencil2:"])
def test_bare_revise_glyph_becomes_empty(bare):
    # A feedback that is ONLY the revise trigger → empty → caller waits.
    assert so._strip_revise_glyphs(bare) == ""


def test_real_feedback_with_leading_glyph_is_kept():
    assert so._strip_revise_glyphs("📝 also newpanel and admin panel") == \
        "also newpanel and admin panel"
    assert so._strip_revise_glyphs(":pencil2: fix the coupon box") == \
        "fix the coupon box"


def test_plain_feedback_untouched():
    assert so._strip_revise_glyphs("also newpanel and admin panel") == \
        "also newpanel and admin panel"


def test_empty_and_none():
    assert so._strip_revise_glyphs("") == ""
    assert so._strip_revise_glyphs(None) == ""
