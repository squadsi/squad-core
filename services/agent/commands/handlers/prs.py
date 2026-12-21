"""commands/handlers/prs.py — /prs: Squad's stale-PR triage card on demand (2026-11-01).

  /prs                  the card with your stale Squad PRs (initiatives/pr_triage.py;
                        the workspace owner sees every one of the workspace)
  /prs close 3          close PR 3 of your open card (comment from Squad, branch kept)
  /prs keep 3           don't ask about PR 3 for 30 days
  /prs new 3            start a new request from PR 3

Also in plain words: «نضّف الـPRs» / "clean up the stale PRs" (chat/router.py) and
"/project change <project> نضّف" (only that project's PRs). Nothing is ever closed
without the person's own choice.
"""
from __future__ import annotations

from commands.context import CommandContext
from commands.errors import UnknownCommand
from commands.registry import register_handler
from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)


async def triage_result(ctx: CommandContext, user: dict, lang: str, *,
                        initiative_id: str = "") -> CommandResult:
    from chat import ui  # noqa: PLC0415
    from commands.handlers.project import _ui_result  # noqa: PLC0415
    from initiatives import pr_triage  # noqa: PLC0415
    origin = ui.origin_from_ctx(ctx, lang)
    p = await pr_triage.on_demand_card(origin, user, initiative_id=initiative_id)
    return _ui_result(p) if p else CommandResult.ok(pr_triage.nothing_text(lang))


@register_handler(
    name="prs",
    description="Old / stray Squad PRs — close, keep or redo them",
    scope="tenant_member",
    freetext=True,
)
async def cmd_prs(ctx: CommandContext, text: str = "") -> CommandResult:
    from commands.handlers.project import _cmd_lang, _lang, _visible  # noqa: PLC0415
    from initiatives import pr_triage, store  # noqa: PLC0415
    if not _visible(ctx):
        raise UnknownCommand("prs")
    user = store.get_user(ctx.user_id, ctx.tenant_id)
    if not user:
        raise UnknownCommand("prs")
    lang = _cmd_lang(user, text, _lang(text))
    if (text or "").strip():
        from chat import ui  # noqa: PLC0415
        reply = await pr_triage.maybe_typed(ui.origin_from_ctx(ctx, lang), user, text)
        if reply is not None:
            return CommandResult.ok(reply)
    return await triage_result(ctx, user, lang)


def _precheck(ctx) -> bool:
    from commands.handlers.project import _precheck as pc  # noqa: PLC0415
    return pc(ctx)


cmd_prs.sq_precheck = _precheck
