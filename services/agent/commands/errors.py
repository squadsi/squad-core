"""commands/errors.py — exception types for the command subsystem.

Every error here renders cleanly into a customer-facing message via
`render_error_text()`. We never leak Python exception strings to chat.
"""
from __future__ import annotations


class CommandError(Exception):
    """Base for anything the command subsystem raises. Carries a
    human-friendly `message` attribute that's safe to show users."""

    message: str = "command failed"

    def __init__(self, message: str = ""):
        if message:
            self.message = message
        super().__init__(self.message)


class UnknownCommand(CommandError):
    """Caller typed `/foo` and `foo` isn't registered."""
    def __init__(self, name: str):
        super().__init__(f"unknown command: /{name}. Try /help.")


class BadArguments(CommandError):
    """Caller's args didn't match the command's declared params."""


class ScopeDenied(CommandError):
    """Caller doesn't have the scope this command requires.

    The message is intentionally vague — we don't reveal which scopes
    exist or why the user lacks them. That's an info-leak surface."""
    def __init__(self, message: str = "you don't have permission to do that"):
        super().__init__(message)


class NotFound(CommandError):
    """Ref-code didn't resolve to anything in the user's tenant."""
    def __init__(self, ref: str):
        super().__init__(f"couldn't find {ref}. Check the code and try again.")


class CommandDisabled(CommandError):
    """Command EXISTS but is dark/flag-gated for this workspace.

    Never render this as "unknown command" — the customer may have seen
    the command advertised (e.g. Slack's manifest autocomplete), and
    "unknown" reads as a broken product (2026-07-19 incident). Say
    honestly that it isn't available yet and give them a working path."""
    def __init__(self, name: str):
        super().__init__(
            f"/{name} isn't available on your workspace yet — it's still "
            "rolling out. Meanwhile, just send your request as a normal "
            "message and I'll take care of it."
        )


class InvalidState(CommandError):
    """Operation can't apply to the entity in its current state.
    e.g. /retry on a milestone that's still executing."""


def render_error_text(err: CommandError) -> str:
    """Render `err` as the body of a customer-facing reply.

    Uses ❌ as a tight visual cue. No stack traces, no jargon, no
    Python-y representation.
    """
    return f"❌ {err.message}"
