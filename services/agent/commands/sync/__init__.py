"""commands/sync/ — one-shot scripts that propagate the in-process
command registry into external systems (Slack manifest, Telegram
setMyCommands, Discord interactions API).

Each script is independent + safe to re-run. They're invoked by hand
or from CI when a new /command is added — never at runtime.
"""
