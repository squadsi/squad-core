"""addons/chat_profiles.py — what each chat platform looks like to core.

Core never branches on a platform name: it asks the conversation's
ChannelAdapter for capabilities (threads, reply quotes, markup dialect,
reaction tables, message limits). The values below used to be hard-coded
branches in core (v2/channel_markup, v2/request_status, v2/todo_messages,
v2/message_split, shared.STAGE_EMOJI_*); they now belong to the add-ons.
"""
from __future__ import annotations

from channels.base import MarkupDialect

# request status (v2/request_status constants) -> reaction
_RS = ("received", "understanding", "plan_ready", "working", "verifying", "done", "attention", "failed",
       "merged")
# per-step status (v2/todo_messages constants) -> reaction
_TS = ("working", "verifying", "done", "failed", "manual", "skipped", "attention")


def _table(keys, values) -> dict:
    return dict(zip(keys, values, strict=True))


SLACK = {
    "display_name": "Slack",
    "markup": MarkupDialect(bold="*", italic="_", strike="~", links="angle", bullet="• "),
    "max_message_chars": 2800,   # a section block holds 3000 chars of mrkdwn
    # Slack reactions are emoji NAMES (reactions.add/remove)
    "status_reactions": _table(_RS, ("eyes", "mag", "memo", "gear", "test_tube", "white_check_mark", "warning",
                                     "x", "large_purple_circle")),
    "step_reactions": _table(_TS, ("gear", "test_tube", "white_check_mark", "x", "raised_hand",
                                   "black_right_pointing_double_triangle_with_vertical_bar", "warning")),
    "stage_reactions": {"analyzing": ("🔍", "mag"), "planning": ("🗺️", "world_map"),
                        "running": ("🔧", "wrench"), "done": ("✅", "white_check_mark"),
                        "failed": ("❌", "x")},
}

WHATSAPP = {
    "display_name": "WhatsApp",
    "markup": MarkupDialect(bold="*", italic="_", strike="~", links="paren", bullet=""),
    "max_message_chars": 3800,   # hard cap 4096
    "status_reactions": _table(_RS, ("👀", "🔍", "📝", "⚙️", "🧪", "✅", "⚠️", "❌", "🟣")),
    "step_reactions": _table(_TS, ("⚙️", "🧪", "✅", "❌", "✋", "⏭️", "⚠️")),
    "stage_reactions": SLACK["stage_reactions"],
}

# Telegram bots may only react with the fixed allowlist
# (core.telegram.org/bots/api#reactiontypeemoji) — closest allowed glyphs.
TELEGRAM = {
    "display_name": "Telegram",
    "markup": MarkupDialect(bold="*", italic="_", strike="", links="keep", bullet=""),
    "max_message_chars": 3800,   # 4096 after entity parsing
    "status_reactions": _table(_RS, ("👀", "🤔", "✍", "👨💻", "🤓", "🎉", "🤨", "😢", "🏆")),
    "step_reactions": _table(_TS, ("👨\u200d💻", "🤓", "🎉", "😢", "✍", "🤷", "🤨")),
    "stage_reactions": {"analyzing": ("👀", "eyes"), "planning": ("✍", "writing_hand"),
                        "running": ("👨💻", "technologist"), "done": ("✅", "white_check_mark"),
                        "failed": ("❌", "x")},
}
