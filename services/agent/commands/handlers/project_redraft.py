"""commands/handlers/project_redraft.py — /project redraft <project> (kickoff
quality fix 2026-10-26).

Regenerates the project sheet from the WHOLE saved kickoff conversation with
the synthesis extractor (initiatives/kickoff.redraft) and proposes it as a NEW
version for the A — never approved here, never on anyone's behalf. The same
action is the "🔄 Redraft sheet" button on the A's project-sheet card
(chat/actions key "redraft") and under the sheet in the kickoff chat
(chat/ui kind "kind_switch", key "redraft").

Who: the project's A for the sheet (charter_approval), its owner / lead, or a
workspace owner / super_admin.
"""
from __future__ import annotations

import asyncio

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)

_GLOBAL = ("owner", "super_admin")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def may_redraft(tenant_id: str, ini: dict, user: dict) -> bool:
    from initiatives import store  # noqa: PLC0415
    if not user or user.get("tenant_id") != tenant_id:
        return False
    if (user.get("role") or "") in _GLOBAL:
        return True
    try:
        cell = store.resolve_cell(tenant_id, "initiative", ini["id"], "charter_approval")
        if cell.get("A") == user["id"]:
            return True
        return store.can_edit(tenant_id, ini["id"], user)
    except Exception as e:
        log.warning("project_redraft_auth_failed", initiative_id=ini.get("id"), error=str(e)[:200])
        return False


async def _run(ctx, user: dict, iid: str, lang: str) -> None:
    from commands.handlers.project import _phone_and_ws, _sweep_cards  # noqa: PLC0415
    from initiatives import kickoff  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    phone, _ws = _phone_and_ws(ctx)
    chat_id = ctx.channel_chat_id or ctx.channel_user_id
    msg = await kickoff.redraft(tenant_id=ctx.tenant_id, initiative_id=iid, user=user, lang=lang,
                                phone=phone, channel=ctx.channel, chat_id=chat_id,
                                wa_send=wa_send)
    if msg:
        await wa_send(phone, msg, ctx.channel, chat_id)
    else:
        _sweep_cards(ctx.tenant_id, iid)   # the older sheet card is superseded


async def redraft_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _bg, _ini_or_404  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    if not may_redraft(ctx.tenant_id, ini, user):
        return CommandResult.ok(_t(
            "Only the person who approves this project sheet (or the project owner) can redraft "
            "it.", "بس اللي بيعتمد ورقة المشروع (أو صاحب المشروع) بقدر يعيد كتابتها.", lang))
    if (ini.get("status") or "") not in ("kickoff", "draft"):
        return CommandResult.ok(_t(
            "This project sheet is already approved — use /project change for a new version.",
            "ورقة المشروع هاي انعتمدت — استعمل /project change لنسخة جديدة.", lang))
    asyncio.create_task(_bg(_run(ctx, user, ini["id"], lang), "redraft"))
    return CommandResult.ok(_t(
        "🔄 Re-reading the whole conversation — the new version of the project sheet comes in a "
        "moment. It goes for approval as usual; nothing is approved automatically.",
        "🔄 عم أرجع أقرأ كل المحادثة — النسخة الجديدة من ورقة المشروع جاية بعد شوي. بتروح "
        "للاعتماد متل العادة؛ ما في شي بينعتمد لحاله.", lang))


HANDLERS = {"redraft": redraft_cmd}
