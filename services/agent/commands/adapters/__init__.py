"""commands/adapters/ — per-channel translation layer.

Each adapter:
  1. Receives an inbound message in the channel's native shape
  2. Builds a CommandContext
  3. Calls dispatcher.dispatch()
  4. If dispatch returns a CommandResult, sends it back via the
     channel's native API; otherwise returns None so the existing
     flow can take over.

Adapters MUST NOT contain command logic — that lives in handlers.
"""
