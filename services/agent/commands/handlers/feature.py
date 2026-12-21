"""commands/handlers/feature.py — /feature collaborative feature design.

Thin command: ack within Slack's 3s budget, then in a background task create
the `feature_designing` session and send the kickoff. EVERY refine reply after
this is a plain message routed by SpecOrchestrator._route_session
(state=feature_designing) into v2.feature_design — one owner of the loop, two
entry points (the command kickoff + the routed refine).

Inert unless feature-cmd-enabled is on (raises NotFound → behaves as if the
command doesn't exist). Mirrors the ack-first / background-_run shape of
cmd_ask / cmd_analyze.
"""
from __future__ import annotations

import asyncio

from commands.context import CommandContext
from commands.registry import register_handler
from commands.result import CommandResult


@register_handler(
    name="feature",
    description="Design a new feature together, then hand it off to build",
    scope="tenant_member",
    freetext=True,
)
async def cmd_feature(ctx: CommandContext, text: str = "") -> CommandResult:

    idea = (text or "").strip()
    if not idea:
        return CommandResult.ok(
            "Usage: /feature <اوصف الفيتشر اللي بدك تبنيها> — "
            "describe the feature you want to build."
        )

    # Slack slash commands must respond within 3s — keep everything slow
    # (phone resolution, project lookup, session create) in the background.
    channel = ctx.channel
    chat_id = ctx.channel_chat_id or ctx.channel_user_id

    async def _run() -> None:
        try:
            from commands.handlers.analysis import _proj_list_for, _resolve_phone
            from shared import wa_send
            from v2 import command_reply as _cr
            from v2.feature_design import feature_kickoff

            # only the session this /feature creates may carry its messages.
            from v2.feature_design_state import reply_language as _rl
            _cr.begin("feature", channel, chat_id, _rl(idea))   # = feature_kickoff's own language
            phone = _resolve_phone(ctx)
            proj_list = _proj_list_for(phone, ctx.tenant_id)
            if not proj_list:
                await wa_send(
                    phone or chat_id,
                    "⚠️ ما في مشاريع لحسابك — تواصل مع الأدمن. "
                    "— No projects assigned; contact your admin.",
                    channel, chat_id,
                )
                return
            workspace_id = (proj_list[0].get("workspace_id") or "")
            await feature_kickoff(
                phone=phone, tenant_id=ctx.tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id, idea=idea, wa_send=wa_send,
            )
        except Exception as e:  # never crash the dispatcher on a bg failure
            print(f"[feature] background kickoff failed: {e}", flush=True)

    asyncio.create_task(_run())
    # Language-aware ack. ctx.locale is hard-wired "en" by the channel adapters
    # (whatsapp/slack), so decide from the request text itself: an all-English
    # request gets an English-only ack instead of the AR/EN bilingual mix.
    # reply_language uses the >=80% script-proportion rule.
    try:
        from v2.feature_design_state import reply_language
        _ack_lang = reply_language(idea)
    except Exception:
        _ack_lang = "en"
    if _ack_lang == "ar":
        _ack = "✅ تمام — عم جهّز جلسة تصميم الفيتشر، رح تجيك هون."
    else:
        _ack = "✅ Starting your feature-design session…"
    return CommandResult.ok(_ack)
