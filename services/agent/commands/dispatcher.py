"""commands/dispatcher.py — single entry point for every channel.

`dispatch(text, ctx)` is what every channel adapter calls:

    result = await dispatch("/status S-A4F2H7", ctx)
    if result is None:
        # Not a slash command — caller falls through to LLM intent
    else:
        await send(result.text)

Pipeline:
  1. Parse `text` → ParsedCommand or None
  2. Look up the registered CommandSpec
  3. Verify channel exposure (per-command channel allowlist)
  4. Verify caller scope via AuthService
  5. Map positional args → handler kwargs
  6. Invoke handler, catch CommandError → safe text

Never raises. The handler is responsible for its own try/except where
relevant; anything that escapes lands in the catch-all here.
"""
from __future__ import annotations

import logging
from typing import Optional

from .context import CommandContext
from .errors import (
    BadArguments,
    CommandError,
    NotFound,
    ScopeDenied,
    UnknownCommand,
    render_error_text,
)
from .parser import ParsedCommand, parse
from .registry import CommandSpec, get_services, lookup
from .result import CommandResult

_log = logging.getLogger("squadcode.commands.dispatcher")


async def dispatch(raw: str, ctx: CommandContext) -> Optional[CommandResult]:
    """Returns None if `raw` isn't a slash command; CommandResult
    otherwise. Adapters that get None should fall through to their
    existing message-handling flow."""
    parsed = parse(raw)
    if parsed is None:
        return None

    spec = lookup(parsed.name)
    if spec is None and parsed.name.startswith("sq-"):
        # Slack's manifest forces the /sq- namespace (Slack reserves /help,
        # /status, …), so customers LEARN the command as "/sq-ask" there and
        # then type it on WhatsApp/Telegram too (2026-07-19 incident).
        # Accept the alias on every channel — one mental name everywhere.
        stripped = parsed.name[len("sq-"):]
        alias_spec = lookup(stripped)
        if alias_spec is not None:
            parsed = ParsedCommand(name=stripped, args=parsed.args)
            spec = alias_spec
    if spec is None:
        return _err(UnknownCommand(parsed.name))
    _pre = getattr(spec.handler, "sq_precheck", None)  # flag-dark commands (/project)
    if _pre is not None and not _pre(ctx):
        return _err(UnknownCommand(parsed.name))

    if spec.channels and ctx.channel not in spec.channels:
        # Pretend it doesn't exist on this channel — the customer
        # shouldn't be able to enumerate channel-restricted commands.
        return _err(UnknownCommand(parsed.name))

    # Scope check before any work — cheap and avoids handler having to
    # remember to gate themselves.
    try:
        services = get_services()
    except RuntimeError as e:
        _log.error("dispatch.no_services", command=parsed.name, error=str(e))
        return CommandResult.error(
            "command system not initialized — please retry in a moment"
        )

    try:
        actor = await services.auth.resolve(
            ctx.channel, ctx.channel_user_id, ctx.meta or None,
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("dispatch.auth_resolve_failed",
                     command=parsed.name, error=str(e)[:200])
        actor = None
    if actor is None:
        return CommandResult.denied("you don't have access to this workspace")

    try:
        allowed = await services.auth.has_scope(actor, spec.scope)
    except Exception as e:  # noqa: BLE001
        _log.warning("dispatch.scope_check_failed",
                     command=parsed.name, error=str(e)[:200])
        allowed = False
    if not allowed:
        return _err(ScopeDenied())

    try:
        kwargs = _bind_args(spec, parsed)
    except BadArguments as e:
        return _err(e)

    # Stamp the resolved Actor onto the context so handlers see it.
    # Frozen dataclass → use replace-style copy via dict.
    enriched_meta = dict(ctx.meta or {})
    enriched_meta["actor"] = actor
    handler_ctx = CommandContext(
        tenant_id=actor.tenant_id or ctx.tenant_id,
        user_id=actor.user_id or ctx.user_id,
        channel=ctx.channel,
        channel_user_id=ctx.channel_user_id,
        channel_chat_id=ctx.channel_chat_id,
        message_id=ctx.message_id,
        locale=ctx.locale,
        meta=enriched_meta,
    )

    # 2026-10-29 Phase 6 / 19: the command runs as the caller's OWN channel
    # event (security/decision_actor.py) — outside the running service (a
    # shell replaying someone's command) it is refused and recorded.
    import contextlib

    from security import decision_actor as _da
    try:
        _owner = (_da.as_owner(handler_ctx.user_id, handler_ctx.channel)
                  if handler_ctx.user_id else contextlib.nullcontext())
        _owner.__enter__()
    except _da.ReplayRefused as e:
        _da.audit_replay_refused(tenant_id=handler_ctx.tenant_id, user_id=handler_ctx.user_id,
                                 what=f"/{parsed.name}", channel=str(handler_ctx.channel or ""))
        _log.warning("dispatch.replay_refused command=%s error=%s", parsed.name, str(e)[:200])
        return CommandResult.denied("a user's command can only come from that user's own chat")
    try:
        return await spec.handler(handler_ctx, **kwargs)
    except CommandError as e:
        return _err(e)
    except Exception as e:  # noqa: BLE001
        _log.exception("dispatch.handler_crashed",
                       command=parsed.name, error=str(e)[:200])
        return CommandResult.error("something went wrong handling that command")
    finally:
        _owner.__exit__(None, None, None)


# ─────────────────────────────────────────────────────────────────────
# Argument binding
# ─────────────────────────────────────────────────────────────────────

def _bind_args(spec: CommandSpec, parsed: ParsedCommand) -> dict:
    """Map the positional arg list onto the handler's named params.

    Rules:
      * required params (no default) must be present
      * optional params can be omitted
      * extra args → BadArguments
      * when `spec.freetext_param` is set, that (last) param absorbs ALL
        remaining tokens joined as one string — no "too many args" error
    """
    required = [n for n in spec.args if n not in spec.optional_args]
    if len(parsed.args) < len(required):
        missing = required[len(parsed.args):]
        raise BadArguments(
            f"/{spec.name} needs: {' '.join(f'<{n}>' for n in missing)}"
        )

    # ── Free-text binding: the last param swallows the rest of the line ──
    if spec.freetext_param is not None:
        # Leading params (everything before the free-text param) bind one
        # token each; the free-text param gets the rest, space-joined.
        lead = spec.args[:-1]
        kwargs = dict(zip(lead, parsed.args[:len(lead)]))
        rest = parsed.args[len(lead):]
        if rest:
            kwargs[spec.freetext_param] = " ".join(rest)
        # If `rest` is empty the free-text param simply isn't passed —
        # it must be optional (have a default) for that to be valid,
        # which the handler declares. No too-many-args check here.
        return kwargs

    if len(parsed.args) > len(spec.args):
        raise BadArguments(
            f"/{spec.name} takes at most {len(spec.args)} arg(s); "
            f"got {len(parsed.args)}"
        )
    return dict(zip(spec.args, parsed.args))


def _err(e: CommandError) -> CommandResult:
    if isinstance(e, NotFound):
        return CommandResult.not_found(render_error_text(e))
    if isinstance(e, ScopeDenied):
        return CommandResult.denied(render_error_text(e))
    return CommandResult.error(render_error_text(e))
