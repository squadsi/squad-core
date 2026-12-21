"""commands/handlers/lifecycle.py — /retry, /cancel, /skip.

These mutate state. Each:
  1. Resolves the ref to an entity (404 cleanly if missing)
  2. Builds an Actor from CommandContext.meta
  3. Calls the service method, which is responsible for the
     state-machine validity check + audit-log write
  4. Renders the OpResult to a customer-facing message

Note on ref scope:
  /retry takes a milestone ref (S-XXX.M3) — that's the unit of replay.
  /cancel takes a spec ref     (S-XXX)     — cancel terminates the
                                              whole spec; finer-grain
                                              cancellation isn't a
                                              real customer ask.
  /skip   takes a milestone ref (S-XXX.M3) — same scope as /retry.
"""
from __future__ import annotations

from ..context import CommandContext
from ..errors import InvalidState, NotFound
from ..registry import get_services, register_handler
from ..result import CommandResult
from ..services import Actor


@register_handler(
    name="retry",
    description="Re-dispatch a failed milestone (e.g. /retry S-A4F2H7.M3)",
    scope="tenant_member",
)
async def cmd_retry(ctx: CommandContext, ref: str) -> CommandResult:
    services = get_services()
    actor = _actor_from(ctx)

    ms = await services.milestone.get_by_ref(ref, ctx.tenant_id)
    if ms is None:
        raise NotFound(ref)

    res = await services.milestone.retry(ms.id, actor)
    if not res.ok:
        # State-machine refusal (e.g. milestone is still executing).
        # InvalidState renders as ❌ with the message verbatim.
        raise InvalidState(res.message or "couldn't retry that milestone")
    return CommandResult.ok(
        f"🔁 Re-dispatched `{ms.ref_code}` — _{ms.project_name}_. "
        f"I'll work it through and ping you on next status."
    )


@register_handler(
    name="cancel",
    description="Cancel a running spec (e.g. /cancel S-A4F2H7)",
    scope="tenant_member",
)
async def cmd_cancel(ctx: CommandContext, ref: str) -> CommandResult:
    services = get_services()
    actor = _actor_from(ctx)

    detail = await services.spec.get_by_ref(ref, ctx.tenant_id)
    if detail is None:
        raise NotFound(ref)

    res = await services.spec.cancel(detail.spec.id, actor)
    if not res.ok:
        raise InvalidState(res.message or "couldn't cancel that spec")
    return CommandResult.ok(
        f"🚫 Cancelled `{detail.spec.ref_code}`. No further work will run."
    )


@register_handler(
    name="skip",
    description="Skip a milestone and move on (e.g. /skip S-A4F2H7.M3)",
    scope="tenant_member",
)
async def cmd_skip(ctx: CommandContext, ref: str) -> CommandResult:
    services = get_services()
    actor = _actor_from(ctx)

    ms = await services.milestone.get_by_ref(ref, ctx.tenant_id)
    if ms is None:
        raise NotFound(ref)

    res = await services.milestone.skip(ms.id, actor)
    if not res.ok:
        raise InvalidState(res.message or "couldn't skip that milestone")
    return CommandResult.ok(
        f"⏭️ Skipped `{ms.ref_code}` — _{ms.project_name}_."
    )


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────

def _actor_from(ctx: CommandContext) -> Actor:
    """The dispatcher stamps the resolved Actor into ctx.meta['actor'].
    If anything else built the context (a test, a misbehaving adapter),
    we fall back to assembling a synthetic actor — never crash here."""
    actor = ctx.meta.get("actor") if isinstance(ctx.meta, dict) else None
    if isinstance(actor, Actor):
        return actor
    return Actor(
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        channel=ctx.channel,
        label=ctx.actor_label,
    )
