"""
v2/emoji_normalize.py — Normalize emoji shortcodes to Unicode.

Slack events sometimes deliver emojis as colon-wrapped shortcodes
(`:white_check_mark:`) instead of the Unicode codepoint (`✅`). Every
approval/rejection handler in the orchestrator compares text against
`\\u2705` / `\\u274c`, so a shortcoded ✅ falls through the approval
path, hits the "is this a new task?" classifier, closes the session,
and the user's original task is lost.

This module normalizes a small set of approval-related shortcodes at
the message ingress point (main.handle_message) so every downstream
check works uniformly. We deliberately limit the mapping to approval
signals — general emoji normalization would be noisy and risky.
"""

from __future__ import annotations

import re

# Approval / rejection / thumb shortcodes → Unicode.
# Keep this list narrow: only emojis that are meaningful to the state
# machine. Each maps to the exact codepoint that downstream handlers
# already compare against.
_APPROVAL_SHORTCODES: dict[str, str] = {
    # ✅
    "white_check_mark": "\u2705",
    "check_mark_button": "\u2705",
    "white-check-mark": "\u2705",
    # ❌
    "x": "\u274c",
    "cross_mark": "\u274c",
    "heavy_multiplication_x": "\u274c",
    # 👍
    "+1": "\U0001f44d",
    "thumbsup": "\U0001f44d",
    "thumbs_up": "\U0001f44d",
    # 👎
    "-1": "\U0001f44e",
    "thumbsdown": "\U0001f44e",
    "thumbs_down": "\U0001f44e",
}

_SHORTCODE_RE = re.compile(r":([a-z0-9_+\-]+):", re.IGNORECASE)


def normalize_approval_emojis(text: str) -> str:
    """
    Replace approval-related Slack shortcodes with their Unicode emoji.
    Leaves all other shortcodes and text untouched.
    """
    if not text or ":" not in text:
        return text

    def _repl(m: re.Match) -> str:
        key = m.group(1).lower()
        return _APPROVAL_SHORTCODES.get(key, m.group(0))

    return _SHORTCODE_RE.sub(_repl, text)
