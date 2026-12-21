"""
contracts/command_parser.py — Parse !bug !task !user_story !feature commands.

Pure (only `re`) and dependency-free, so the API edge can parse commands without
importing Core. Moved here from v2/orchestration/command_parser.py (which now
re-exports for back-compat).

Supports both ! and / prefixes (Slack intercepts /, so ! is the primary).

Hierarchy and which engine handles each command:
  !bug         → V1 engine, creates a `bug` entity (1 user message
                 = 1 bug, may have N milestones across projects)
  !task        → V1 engine, creates a `task` entity (sibling of bug,
                 same pipeline, different label — used for new
                 implementation work rather than fixing defects)
  !user_story  → V2 spec engine, creates a `user_story` entity which
                 fans out to bug/task children per project. This was
                 previously the !task command — renamed in the
                 entities-hierarchy migration.
  !feature     → V2 sprint engine, creates a `feature` entity that
                 sprint planner decomposes into multiple user stories.
  (no command) → default to bug (V1)

Commands are stripped from the message text before processing.

Backwards compatibility: the old !task command (V2 spec-driven) is
still accepted and aliased to !user_story so existing users / docs
don't break. The new !task is V1-only.
"""

import re

# Accept both ! and / prefix — Slack blocks /, WhatsApp allows both
_COMMAND_RE = re.compile(
    r'^[!/](?P<cmd>bug|task|user_story|userstory|feature)\b\s*',
    re.IGNORECASE,
)

# Aliases in other languages (with ! or / prefix)
_ALIASES = {
    "خطأ": "bug",
    "مهمة": "task",
    "قصة": "user_story",
    "ميزة": "feature",
    "باق": "bug",
    "خلل": "bug",
    "مشكلة": "bug",
}

_ALIAS_RE = re.compile(
    r'^[!/](?P<cmd>' + '|'.join(re.escape(a) for a in _ALIASES) + r')\b\s*',
    re.IGNORECASE,
)


def parse_command(text: str) -> tuple[str, str]:
    """
    Parse command from message text.

    Returns:
        (command, remaining_text)
        command is one of: "bug", "task", "user_story", "feature", or "".
        When NO command prefix is present, command is "" — the brain
        decides scope from message content. (Pre-2026-04-28 this used
        to default to "bug" which made every Slack message look like
        a bug in the logs. Now the orchestrator is the only entry
        point regardless of label, so the default-bug mislabel is
        gone.)
        remaining_text is the message without the command prefix.

    Note: !userstory (no underscore) is normalized to "user_story" so
    users don't have to remember the exact form.
    """
    text = text.strip()

    # Check English commands (! or / prefix)
    m = _COMMAND_RE.match(text)
    if m:
        cmd = m.group("cmd").lower()
        if cmd == "userstory":
            cmd = "user_story"
        remaining = text[m.end():].strip()
        return cmd, remaining

    # Check localized aliases
    m = _ALIAS_RE.match(text)
    if m:
        alias = m.group("cmd")
        cmd = _ALIASES.get(alias, "")
        remaining = text[m.end():].strip()
        return cmd, remaining

    # No command — leave empty; brain classifies from content
    return "", text
