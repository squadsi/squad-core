"""v2/action_buttons.py — the action-line convention of chat messages.

A message whose tail is a block of emoji-prefixed action lines offers
buttons:

  Inline (2 buttons on one line):
      ✅ Approve  |  ❌ Revise

  Multi-line (N buttons, one per line):
      ✅ Continue as-is
      📋 Switch to !feature
      ❌ Cancel

Core only PARSES that convention (owner_minimal, route_target, audience).
Rendering real buttons is a chat add-on's job (e.g. addons/slack/blocks.py
renders Block Kit); without one the lines stay plain text and the reply is
the emoji itself.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

# Two-button inline: ✅ <label> | ❌ <label>
_INLINE_APPROVAL_RE = re.compile(
    r"\n*\u2705\s*([^\n|]+?)\s*\|\s*\u274c\s*([^\n]+?)\s*(?=\n|$)",
)
_INLINE_REJECT_FIRST_RE = re.compile(
    r"\n*\u274c\s*([^\n|]+?)\s*\|\s*\u2705\s*([^\n]+?)\s*(?=\n|$)",
)

# Multi-line action block. Each line starts with one of the recognised
# action emojis, optional space, then a label. We scan the tail of the
# message for 2+ consecutive such lines.
_ACTION_EMOJIS: dict[str, tuple[str | None, str]] = {
    # emoji → (button style, semantic hint)
    "\u2705": ("primary", "approve"),       # ✅
    "\u274c": ("danger", "reject"),         # ❌
    "\U0001f4dd": (None, "revise"),         # 📝 — spec-flow revise
    "\U0001f4cb": (None, "switch"),         # 📋
    "\U0001f44d": ("primary", "thumbsup"),  # 👍
    "\U0001f44e": ("danger", "thumbsdown"), # 👎
    "\U0001f4be": (None, "save"),           # 💾
    "\U0001f504": (None, "retry"),          # 🔄
}
# Pattern for a single action line: <emoji><space><label-text>
_ACTION_LINE_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(e) for e in _ACTION_EMOJIS) + r")\s*([^\n]*?)\s*$"
)

# routefix: numbered CHOICE buttons
# (1️⃣ … 5️⃣) — only for a message sent while CHOICE_BUTTONS is set (the ONE
# target question, v2/route_target.ask), so no other message that happens to
# end in keycap lines changes. Appended AFTER the action emojis: Telegram's
# callback index (chat/telegram/msg_buttons) stays stable for the old ones.
_CHOICE_EMOJIS: tuple[str, ...] = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣")
_CHOICE_LINE_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(e) for e in _CHOICE_EMOJIS) + r")\s*([^\n]*?)\s*$"
)
CHOICE_BUTTONS: ContextVar[bool] = ContextVar("sq_choice_buttons", default=False)


# Multi-line (sq_action) buttons append the rendering session_id after this
# sentinel in their `value`, so a click targets the session that RENDERED the
# card — not the clicker's active session. The slack_events sq_action dispatch
# splits it back out. Same cross-session fix the inline form gets via its value;
# the 3-button spec-approval card (✅/📝/❌) went through this path UNFIXED.
SESSION_VALUE_SEP = "|sid:"


def _extract_multiline_actions(text: str) -> tuple[list[tuple[str, str, str | None]], int] | None:
    """Scan the tail of `text` for a contiguous block of action lines.

    Returns (actions, start_index) where:
      * actions = list of (emoji, label, style) in the order they appear
      * start_index = byte offset in `text` where the action block begins

    The block must be 2+ lines (a single emoji line isn't worth a button
    row and is often just a status message). Returns None otherwise.
    """
    # Work line by line from the end backwards until we hit a non-action
    # line or blank separator, then flip the collected list.
    lines = text.splitlines()
    if not lines:
        return None

    collected: list[tuple[str, str, str | None, int]] = []
    # Walk upward from the last line.
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        stripped = line.strip()
        if not stripped:
            if collected:
                # Blank line above the action block — stop, this is the break.
                break
            # Trailing blank lines at the very end — skip them.
            continue
        m = _ACTION_LINE_RE.match(stripped)
        if not m and CHOICE_BUTTONS.get():
            m = _CHOICE_LINE_RE.match(stripped)
        if not m:
            break
        emoji = m.group(1)
        label = (m.group(2) or "").strip()
        style, _ = _ACTION_EMOJIS.get(emoji, (None, ""))
        collected.append((emoji, label, style, idx))

    if len(collected) < 2:
        return None

    collected.reverse()
    actions = [(emoji, label, style) for emoji, label, style, _ in collected]
    first_idx = collected[0][3]

    # Compute byte offset in `text` of line `first_idx` for the caller
    # to strip the action block from the body.
    start_offset = 0
    for i in range(first_idx):
        start_offset += len(lines[i]) + 1  # +1 for the stripped "\n"
    # Back up over any whitespace/newlines immediately before the block.
    while start_offset > 0 and text[start_offset - 1] in ("\n", " ", "\t"):
        start_offset -= 1
    return actions, start_offset
