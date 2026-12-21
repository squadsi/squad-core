"""commands/handlers/project_clarify.py — a QUESTION sent where a decision
was expected is answered, never recorded (owner bug 2026-10-26).

The same typed handlers serve every channel (Slack / Telegram / WhatsApp
buttons + "Change"/"Answer" text via chat/actions.decide, typed /project
commands, the portal via api/initiatives): /project answer and /project change
first ask initiatives/clarify.classify. A clarifying question / challenge ("why
…", "ليش …", "?") gets Squad's grounded reasoning and the SAME decision again —
it stays proposed (its card buttons keep working: chat/actions.decide does not
close a card whose handler returned payload.clarify).

/project reopen <project> [question] — the kickoff sheet was drafted from a
clarifying question (before this fix): withdraw the UNAPPROVED sheet (recorded
as system), answer the question, ask the open kickoff question again
(initiatives/kickoff.reopen). Who: as /project redraft.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


async def maybe_clarify(ctx, user: dict, ini: dict, dec: Optional[dict], text: str, lang: str,
                        where: str) -> Optional[CommandResult]:
    """CommandResult (reasoning + the same decision again) when the text is a
    question / unrelated, else None (the caller records it as usual)."""
    from initiatives import clarify  # noqa: PLC0415
    out = await clarify.clarify_decision_reply(tenant_id=ctx.tenant_id, ini=ini, dec=dec,
                                               text=text, user_id=user.get("id") or "",
                                               lang=lang, where=where)
    if out is None:
        return None
    return CommandResult.ok(out["message"], payload=clarify.as_payload(out["reason"], dec))


def gate_decision(tenant_id: str, iid: str) -> Optional[dict]:
    """The decision a /project change applies to: the waiting sheet, else the
    waiting plan / check-in / done gate."""
    from initiatives import store  # noqa: PLC0415
    pending = store.pending_charter(tenant_id, iid)
    if pending:
        return pending
    try:
        from initiatives import gates  # noqa: PLC0415
        return gates.pending_gate(tenant_id, iid)
    except Exception as e:
        log.warning("project_clarify_gate_lookup_failed", initiative_id=iid, error=str(e)[:200])
        return None


async def _run_reopen(ctx, user: dict, iid: str, lang: str, question: str) -> None:
    from commands.handlers.project import _phone_and_ws, _sweep_cards  # noqa: PLC0415
    from initiatives import kickoff  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    phone, ws = _phone_and_ws(ctx)
    chat_id = ctx.channel_chat_id or ctx.channel_user_id
    msg = await kickoff.reopen(tenant_id=ctx.tenant_id, initiative_id=iid, user=user, lang=lang,
                               phone=phone, workspace_id=ws, channel=ctx.channel,
                               chat_id=chat_id, wa_send=wa_send, question=question)
    if msg:
        await wa_send(phone, msg, ctx.channel, chat_id)
    else:
        _sweep_cards(ctx.tenant_id, iid)   # the withdrawn sheet's buttons close


async def reopen_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _bg, _ini_or_404  # noqa: PLC0415
    from commands.handlers.project_redraft import may_redraft  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    if not may_redraft(ctx.tenant_id, ini, user):
        return CommandResult.ok(_t(
            "Only the person who approves this project sheet (or the project owner) can reopen "
            "the kickoff.", "بس اللي بيعتمد ورقة المشروع (أو صاحب المشروع) بقدر يرجع يفتح "
            "النقاش.", lang))
    if (ini.get("status") or "") not in ("kickoff", "draft"):
        return CommandResult.ok(_t(
            "This project sheet is already approved — use /project change for a new version.",
            "ورقة المشروع هاي انعتمدت — استعمل /project change لنسخة جديدة.", lang))
    question = rest.split(" ", 1)[1].strip() if " " in (rest or "").strip() else ""
    asyncio.create_task(_bg(_run_reopen(ctx, user, ini["id"], lang, question), "reopen"))
    return CommandResult.ok(_t(
        "↩️ Reopening the kickoff: I'll answer your question first and ask the open question "
        "again. Nothing is approved or rejected.",
        "↩️ عم ارجع افتح نقاش البداية: بجاوب سؤالك أول وبرجع بسأل السؤال المفتوح. ما في شي "
        "بينعتمد أو بينرفض.", lang))


HANDLERS = {"reopen": reopen_cmd}
