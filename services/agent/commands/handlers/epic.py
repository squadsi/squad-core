"""commands/handlers/epic.py — /sq-epic: kick off an Epic from a Drive/PRD/URL.

Slack reserves `/`, so the native command is `/sq-epic` (Squad's slash namespace,
like /sq-analyze). `/sq-epic <intro> <drive-or-url>` fetches the source, analyzes
it, decomposes it into phases→specs, and replies the plan for the founder's
approval. `/sq-epic approve <id>` starts the build; `/sq-epic resume <id>`
un-blocks a parked epic. (`!epic` also works as a plain message on any channel.)

Inert unless epics is on (raises CommandDisabled → honest "not enabled yet"
instead of "unknown command"). Mirrors the ack-first / background-_run shape of
cmd_feature.
"""
from __future__ import annotations

import asyncio
import re

from commands.context import CommandContext
from commands.registry import register_handler
from commands.result import CommandResult


@register_handler(
    name="epic",
    description="Turn a Drive/PRD into a phased build plan (analyze → approve → build)",
    scope="tenant_member",
    freetext=True,
)
async def cmd_epic(ctx: CommandContext, text: str = "") -> CommandResult:

    # Pricing v2: /epic (a PRD → many coordinated PRs) is a Team+ capability.
    # Off until pricing-v2 flips; even then every current plan allows it, so it
    # only gates the new Spark/Builder tiers. Blocked → reply the upgrade prompt.
    from entitlements import check as _ent_check  # Option B: /epic = Team and up
    _d = _ent_check(ctx.tenant_id or "", "epic")
    if not _d.allowed:
        return CommandResult.ok(_d.message)

    body = (text or "").strip()
    if not body:
        return CommandResult.ok(
            "Usage: `/sq-epic <intro> <Google-Drive-folder-or-PRD-link>` — I'll "
            "read it, analyze it, and propose a phased build plan for your approval.")

    # sub-commands: approve / resume
    m = re.match(r"^(approve|resume)\s+(\d+)\s*$", body, re.IGNORECASE)
    if m:
        return await _subcommand(m.group(1).lower(), int(m.group(2)))

    from v2.epics.command import parse_epic_command
    parsed = parse_epic_command(body)
    if parsed.get("link_kind") == "none":
        return CommandResult.ok(
            "Send a link too — a Google Drive folder, a PRD, or a URL. "
            "Example: `/sq-epic Funnels module https://drive.google.com/drive/folders/…`")

    channel = ctx.channel
    chat_id = ctx.channel_chat_id or ctx.channel_user_id

    async def _run() -> None:
        try:
            from commands.handlers.analysis import _lang, _proj_list_for, _resolve_phone
            from shared import wa_send
            from v2 import command_reply as _cr
            from v2.epics.intake import _create_epic
            from v2.epics.pipeline import run_front_half

            # epic messages stay in this chat, never another request's thread.
            _cr.begin("epic", channel, chat_id)
            phone = _resolve_phone(ctx)
            _cr.set_lang(_lang(phone))
            proj = _proj_list_for(phone, ctx.tenant_id)
            if not proj:
                await wa_send(phone or chat_id,
                              "⚠️ No projects on your account — contact your admin.",
                              channel, chat_id)
                return
            epic_id = _create_epic(parsed, tenant_id=ctx.tenant_id,
                                   created_by=phone or chat_id)
            await run_front_half(
                epic_id=epic_id, intro=parsed.get("intro", ""),
                link=parsed.get("link", ""), link_kind=parsed.get("link_kind", ""),
                tenant_id=ctx.tenant_id, owner=phone or chat_id,
                channel=channel, chat_id=chat_id, wa_send=wa_send)
        except Exception as e:  # never crash the dispatcher on a bg failure
            from observability.logging import get_logger
            get_logger("squadcode.epics.cmd").warning(
                "epic background run failed: %s", type(e).__name__)

    asyncio.create_task(_run())
    return CommandResult.ok(
        "🧭 Epic started — pulling the source and analyzing it. I'll come back "
        "with a phased plan for your approval.")


async def _subcommand(verb: str, epic_id: int) -> CommandResult:
    if verb == "resume":
        from v2.epics.orchestrator import resume_epic
        n = await asyncio.to_thread(resume_epic, epic_id)
        return CommandResult.ok(
            f"Resumed epic #{epic_id} — {n} spec(s) re-queued." if n
            else f"Epic #{epic_id}: nothing was blocked to resume.")
    # approve → move to executing so the epic_tick sweep starts building
    from v2.epics.orchestrator import approve_epic
    ok = await asyncio.to_thread(approve_epic, epic_id)
    return CommandResult.ok(
        f"✅ Epic #{epic_id} approved — building phase 1 now. I'll report each PR."
        if ok else f"Epic #{epic_id}: couldn't approve (not found or not decomposed).")
