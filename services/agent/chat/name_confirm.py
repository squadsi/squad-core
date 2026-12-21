"""chat/name_confirm.py — ending a project needs its NAME typed (owner
2026-10-26: a project was terminated with one confirm). 🛑 Terminate… on the
confirm card (and ✅ Yes, replace it for a RUNNING project) asks for the name as
the next message; only the exact name (case / quotes / spaces ignored —
project_control.name_matches) ends it, anything else changes nothing and the
card stays open. The portal checks the same rule server-side.
"""
from __future__ import annotations

from typing import Optional

from chat import ui
from chat.cards import t
from observability.logging import get_logger

log = get_logger(__name__)


def target(tenant_id: str, data: dict) -> Optional[dict]:
    from initiatives import store  # noqa: PLC0415
    iid = data.get("iid") or data.get("old") or ""
    return store.get(tenant_id, iid) if iid else None


def prompt(tenant_id: str, data: dict, lang: str) -> str:
    from commands.handlers import project_control as PC  # noqa: PLC0415
    ini = target(tenant_id, data)
    return PC.terminate_name_prompt(ini, lang) if ini else ""


async def consume(tenant_id: str, user: dict, a: dict, p: dict, text: str, phone: str,
                  channel: str, chat_id: str, lang: str) -> str:
    """🛑 Terminate… (and ♻️ Replace of a running project) → the typed project
    name. Only the exact name ends it; anything else changes nothing and the
    card stays open (2026-10-26: a project was terminated with one tap)."""
    from commands.handlers import project_control as PC  # noqa: PLC0415
    subj = a.get("subject_json") or {}
    data = subj.get("ui") or {}
    lang = subj.get("lang") or lang
    here = ui.Origin(tenant_id, user["id"], channel, ui.session_key(channel, user["id"], phone),
                     chat_id, lang)
    if a.get("state") != "open" or a.get("is_expired"):
        return t("This menu was already used — type /project for a fresh one.",
                 "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang)
    ini = target(tenant_id, data)
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    if not PC.name_matches(text, ini.get("name") or ""):
        log.info("chat_ui_terminate_name_mismatch", tenant_id=tenant_id, action_id=a["id"],
                 kind=a.get("kind"))
        return PC.name_mismatch_text(ini, lang)
    key = p.get("key") or ""
    if not ui.repo.claim(a["id"], user_id=user["id"], option=key, channel=channel):
        return t("This menu was already used — type /project for a fresh one.",
                 "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang)
    opt = ui.cards.option(a.get("options_json") or [], key) or {}
    await ui._close_copy(tenant_id, a, opt.get("label") or key, user.get("name") or "")
    log.info("chat_ui_terminate_confirmed", tenant_id=tenant_id, action_id=a["id"],
             kind=a.get("kind"))
    if a.get("kind") == "clash_confirm":
        from chat import guide_cards  # noqa: PLC0415
        return await guide_cards._replace(here, user, data)
    from commands.handlers import project as P  # noqa: PLC0415
    tail = f"confirm {ini.get('name')} {data.get('reason') or ''}".strip()
    res = await P.cmd_project(ui._ctx(here), f"terminate {ini['id']} {tail}")
    return res.text
