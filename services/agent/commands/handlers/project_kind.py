"""commands/handlers/project_kind.py — /project kind <project> <continuation|new>
(owner request 2026-10-26): change a project's kind after creation.

  /project kind <name|id>                  — show the kind (+ the switch button)
  /project kind <name|id> continuation     — it continues code that already exists
  /project kind <name|id> new              — it is a brand-new build
  (also: existing / existing code / new build / switch; Arabic استكمال / جديد)

Rules live in initiatives/kind_switch.py (A or owner/super_admin, until
execution starts, decision_log row, status moves + jobs). The same switch is a
button on the A's project-sheet card (chat/actions: key "kind"), on the sheet
shown in the kickoff chat and on /project status (chat/ui kind "kind_switch").
"""
from __future__ import annotations

import asyncio

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _ui_on(tenant_id: str) -> bool:
    try:
        from chat import cards  # noqa: PLC0415
        return cards.cards_enabled(tenant_id)
    except Exception as e:
        log.debug("project_kind_ui_flag_failed", error=str(e)[:160])
        return False


def switch_card(origin, ini: dict, body: str = "", redraft: bool = False) -> dict:
    """A one-button UI card: switch this project's kind (actor-bound).
    redraft=True (under the sheet in the kickoff chat): + "🔄 Redraft sheet"."""
    from chat import ui  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    cur = ini.get("kind") or "new"
    lang = origin.lang
    text = body or _t(f"📁 {ini.get('name')} — kind: {ksw.label(cur, 'en')}.",
                      f"📁 {ini.get('name')} — النوع: {ksw.label(cur, 'ar')}.", lang)
    buttons = [Button("switch", ksw.button_label(cur))]
    if redraft:
        from chat.cards import REDRAFT_LABEL  # noqa: PLC0415
        buttons.append(Button("redraft", REDRAFT_LABEL))
    return ui.make(origin, "kind_switch", text, buttons, {"iid": ini["id"], "to": ksw.other(cur)})


async def offer(origin, user: dict, ini: dict, prefix: str = "", redraft: bool = False) -> str:
    """Present the switch card in origin's chat when the user may switch and
    cards are on. Returns text the caller must still send ('' = posted / none)."""
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    if not _ui_on(origin.tenant_id) or not ksw.can_offer(origin.tenant_id, ini, user):
        return prefix
    try:
        from chat import ui  # noqa: PLC0415
        return await ui.present(origin, switch_card(origin, ini, redraft=redraft), prefix=prefix)
    except Exception as e:
        log.warning("project_kind_offer_failed", initiative_id=ini.get("id"), error=str(e)[:200])
        return prefix


def with_switch(ctx, user: dict, ini: dict, text: str, lang: str) -> CommandResult:
    """/project status: the status text + the switch button (when allowed)."""
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    if not ksw.can_offer(ctx.tenant_id, ini, user):
        return CommandResult.ok(text)
    hint = _t(f"Kind: {ksw.label(ini.get('kind') or '', 'en')} — to change it: /project kind "
              f"{ini['id']} {ksw.other(ini.get('kind') or '')}",
              f"النوع: {ksw.label(ini.get('kind') or '', 'ar')} — لتغيّره: /project kind "
              f"{ini['id']} {ksw.other(ini.get('kind') or '')}", lang)
    if not _ui_on(ctx.tenant_id):
        return CommandResult.ok(f"{text}\n{hint}")
    from chat import ui  # noqa: PLC0415
    card = switch_card(ui.origin_from_ctx(ctx, lang), ini)
    return CommandResult.ok(f"{text}\n\n" + ui.plain_text(card, numbered=False),
                            payload={"ui": card, "lead": text})


def _done_text(ini: dict, res: dict, lang: str) -> str:
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    name, to = ini.get("name"), res["to"]
    head = _t(f"🔁 '{name}' is now {ksw.label(to, 'en')} (was {ksw.label(res['from'], 'en')}).",
              f"🔁 «{name}» صار {ksw.label(to, 'ar')} (كان {ksw.label(res['from'], 'ar')}).",
              lang)
    if res.get("reissue"):
        nxt = _t("I'm re-writing the project sheet with the new kind — approve the new version "
                 "and " + ("I'll take stock of the existing code in the linked repos first."
                           if to == "continuation" else "it goes straight to planning."),
                 "عم أعيد كتابة ورقة المشروع بالنوع الجديد — اعتمد النسخة الجديدة و"
                 + ("رح أجرد الكود الموجود بالريبوهات المربوطة أول." if to == "continuation"
                    else "منروح دغري عالتخطيط."), lang)
    elif res.get("status_after") == "inventory":
        nxt = _t("Next: I'm taking stock of the existing code in the linked repos (the plan "
                 "waits for that).",
                 "الخطوة الجاية: عم أجرد الكود الموجود بالريبوهات المربوطة (الخطة بتستنى).", lang)
    elif res.get("status_after") == "planning" and res.get("status_before") != "planning":
        nxt = _t("Next: planning — the inventory step is skipped.",
                 "الخطوة الجاية: التخطيط — منتخطّى الجرد.", lang)
    elif to == "continuation":
        nxt = _t("When the project sheet is approved I'll take stock of the existing code first.",
                 "لما تنعتمد ورقة المشروع رح أجرد الكود الموجود أول.", lang)
    else:
        nxt = _t("When the project sheet is approved it goes straight to planning.",
                 "لما تنعتمد ورقة المشروع منروح دغري عالتخطيط.", lang)
    return f"{head}\n{nxt}"


async def _reissue(ctx, user: dict, iid: str, note: str, lang: str) -> None:
    from commands.handlers.project import _phone_and_ws  # noqa: PLC0415
    from initiatives import kickoff  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    phone, _ws = _phone_and_ws(ctx)
    await kickoff.reissue_sheet(tenant_id=ctx.tenant_id, initiative_id=iid, user=user,
                                note=note, lang=lang, phone=phone, channel=ctx.channel,
                                chat_id=ctx.channel_chat_id or ctx.channel_user_id,
                                wa_send=wa_send)


async def kind_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _bg, _ini_or_404, _sweep_cards  # noqa: PLC0415
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    tail = rest.split(" ", 1)[1] if " " in (rest or "").strip() else ""
    cur = ini.get("kind") or "new"
    to = ksw.parse_target(tail, cur)
    if not to:
        return with_switch(ctx, user, ini, _t(
            f"📁 {ini.get('name')} — kind: {ksw.label(cur, 'en')}. Change it with "
            f"/project kind {ini['id']} {ksw.other(cur)}",
            f"📁 {ini.get('name')} — النوع: {ksw.label(cur, 'ar')}. غيّره بـ "
            f"/project kind {ini['id']} {ksw.other(cur)}", lang), lang)
    if to == cur:
        return CommandResult.ok(_t(f"'{ini.get('name')}' is already {ksw.label(cur, 'en')}.",
                                   f"«{ini.get('name')}» أصلاً {ksw.label(cur, 'ar')}.", lang))
    if (ini.get("status") or "") not in ksw.PRE_EXECUTION:
        raise store.StoreError(_t("the kind can't change once work has started",
                                  "ما بينفع يتغيّر النوع بعد ما بلّش الشغل", lang))
    via = (getattr(ctx, "meta", None) or {}).get("via") or "command"
    res = ksw.switch(tenant_id=ctx.tenant_id, initiative_id=ini["id"], to=to, user=user,
                     source=via)
    _sweep_cards(ctx.tenant_id, ini["id"])
    if res.get("reissue"):
        note = _t(f"🔁 Project kind changed to: {ksw.label(to, 'en')}.",
                  f"🔁 تغيّر نوع المشروع لـ: {ksw.label(to, 'ar')}.", lang)
        asyncio.create_task(_bg(_reissue(ctx, user, ini["id"], note, lang), "kind_reissue"))
    return CommandResult.ok(_done_text(ini, res, lang))


HANDLERS = {"kind": kind_cmd}
