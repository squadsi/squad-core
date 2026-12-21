"""services/agent/commands/ — slash-command subsystem.

Self-contained module that owns:

  * The /command grammar (parser + dispatcher)
  * A registry of available commands (`@command` decorator)
  * Channel-agnostic handlers — they depend only on Protocols defined
    in this module, NOT on v2/ or any orchestrator code
  * Per-channel adapters that translate inbound messages to dispatch
    calls and back

Why this is its own module
--------------------------
Commands are a cross-cutting concern that cuts across WhatsApp, Slack,
Discord, Telegram. Living inside any one orchestrator would tie us to
that channel. Living in v2/ would couple us to the spec pipeline.
This module is the one place /command logic exists, period.

Hard rule
---------
No file under commands/ may `from v2.…` or `from agent.v2.…`. Concrete
implementations of the Protocols in `services.py` get wired in by
`bootstrap.py` at app boot. This boundary is what makes the module
testable + replaceable.

Public API
----------
    from agent.commands import dispatch, register, install
    register(spec_service=…, milestone_service=…, …)  # one-time at boot
    result = await dispatch("/status S-A4F2H7", ctx)

For channel adapters:
    from agent.commands.adapters.message import maybe_handle_command
"""
from .context import CommandContext
from .dispatcher import dispatch
from .registry import register_handler, set_services
from .result import CommandResult

__all__ = [
    "register_handler",
    "set_services",
    "dispatch",
    "CommandContext",
    "CommandResult",
]
