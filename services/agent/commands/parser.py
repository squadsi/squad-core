"""commands/parser.py — turn `/cmd arg "quoted thing" foo` into pieces.

Tiny shell-like parser. Stays under 60 LoC because slash commands
shouldn't grow into a full DSL — anything that needs more structure
than this should be a multi-step flow, not a one-liner command.

Grammar (informal):
  command   := slash name [args]
  slash     := '/'
  name      := [a-z][a-z0-9_-]* ['@' bot] (case-insensitive; Telegram groups
                                          send /cmd@BotName — the @bot
                                          suffix is stripped)
  args      := token (whitespace+ token)*
  token     := quoted_string | bareword
  quoted    := '"' (\\\\.|[^"])* '"'      (backslash escape)
  bareword  := [^"\\s]+                   (until whitespace)

Returns:
  None if input is not a slash command (caller falls through to LLM).
  ParsedCommand otherwise — *never* raises on malformed input;
  the dispatcher decides whether to error.
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ParsedCommand:
    name: str            # lowercased
    args: list[str]      # raw arg list, in order
    bot: str = ""        # `/cmd@BotName` → "BotName" (Telegram); "" otherwise


def parse(raw: str) -> Optional[ParsedCommand]:
    """Return a ParsedCommand if `raw` looks like a slash command.

    Tolerant of:
      * leading / trailing whitespace
      * lowercase or uppercase command name
      * smart quotes (treated as plain ")
      * BOM / non-breaking space at start
    """
    if not raw:
        return None
    s = raw.lstrip("﻿​ ").strip()
    if not s.startswith("/"):
        return None
    # Drop leading slash, normalize smart quotes, split shell-style.
    body = s[1:].replace("“", '"').replace("”", '"')
    if not body:
        return None
    try:
        tokens = shlex.split(body, posix=True)
    except ValueError:
        # shlex raises on unbalanced quotes — degrade to plain split,
        # the handler will surface its own arg error if needed.
        tokens = body.split()
    if not tokens:
        return None
    name = tokens[0].lower()
    bot = ""
    if "@" in name:
        # Telegram addresses a command to one bot in a group:
        # `/project@SquadCodeBot list`. Strip the bot mention so the
        # registry sees `project` (2026-10-25: these fell through to the
        # spec flow). The bot part must look like a Telegram username.
        name, _, bot = tokens[0].partition("@")
        name = name.lower()
        if not _is_valid_bot(bot):
            return None
    # Reject names that aren't a valid identifier-ish — protects the
    # registry from malicious lookups.
    if not _is_valid_name(name):
        return None
    return ParsedCommand(name=name, args=tokens[1:], bot=bot)


def _is_valid_bot(bot: str) -> bool:
    """Telegram bot usernames: [A-Za-z0-9_] (Telegram: 5–32; we allow 1–64)."""
    if not bot or len(bot) > 64:
        return False
    return all(c.isascii() and (c.isalnum() or c == "_") for c in bot)


def _is_valid_name(name: str) -> bool:
    if not name or len(name) > 32:
        return False
    if not name[0].isalpha():
        return False
    return all(c.isalnum() or c in ("_", "-") for c in name)
