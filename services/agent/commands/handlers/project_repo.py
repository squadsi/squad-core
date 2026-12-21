"""commands/handlers/project_repo.py — /project repo <project> [owner/name | check]
(Projects Phase 5, R1.5).

A NEW build needs its own repo. The customer creates it (Squad never
creates repositories in a customer's account); Squad connects it through the
same path as the dashboard's add-project (initiatives/greenfield.connect):

  /project repo <project>              → the "📦 create an empty repo on GitHub"
                                         card (deep link, App access link,
                                         🔄 I created it — check again) and the
                                         background look-out (poll + webhook)
  /project repo <project> owner/name   → connect that repo (it must belong to a
                                         GitHub account this workspace installed
                                         the Squad App on)
  /project repo <project> check        → look once, now

Who connects: a workspace owner / admin or the project's A. Anyone in the
project may see the card.
"""
from __future__ import annotations

import re

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)

_CHECK = {"check", "again", "now", "تحقق", "شوف", "دوّر", "دور"}
_FULL = re.compile(r"^(?:https?://)?(?:www\.)?(?:github\.com/)?([\w.-]+/[\w.-]+?)(?:\.git)?/?$",
                   re.I)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def parse_arg(arg: str) -> tuple:
    """'' → ('card', ''); 'check' → ('check', ''); 'Org/app' or a github URL →
    ('connect', 'Org/app'); anything else → ('bad', arg). Pure."""
    s = (arg or "").strip()
    if not s:
        return "card", ""
    if s.lower() in _CHECK:
        return "check", ""
    m = _FULL.match(s.split()[0])
    if m:
        return "connect", m.group(1)
    return "bad", s


async def repo_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from chat import ui  # noqa: PLC0415
    from commands.errors import UnknownCommand  # noqa: PLC0415
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    from initiatives import greenfield, store  # noqa: PLC0415
    if not greenfield.live(ctx.tenant_id, ctx.user_id):
        raise UnknownCommand("project")
    ini = _ini_or_404(ctx, rest)
    arg = rest.split(" ", 1)[1] if " " in (rest or "").strip() else ""
    mode, value = parse_arg(arg)
    targets = store.initiative_repos(ctx.tenant_id, ini["id"])
    origin = ui.origin_from_ctx(ctx, lang)
    if mode == "bad":
        return CommandResult.ok(_t(
            f"Send the repo as owner/name (e.g. MyOrg/my-app): /project repo {ini['id']} "
            "owner/name — or just /project repo for the steps to create one.",
            f"ابعت الريبو بصيغة owner/name (مثلاً MyOrg/my-app): /project repo {ini['id']} "
            "owner/name — أو بس /project repo لخطوات إنشاء واحد.", lang))
    if mode in ("connect", "check") and not greenfield.may_connect(ctx.tenant_id, ini, user):
        return CommandResult.ok(_t(
            "Only the project's decision-maker or a workspace admin can connect its repo.",
            "بس صاحب قرار المشروع أو أدمن المساحة بيقدر يربط الريبو.", lang))
    if mode == "connect":
        res = await greenfield.connect(ctx.tenant_id, ini, value, by=user["id"], source="command")
        return CommandResult.ok(greenfield.connected_text(ini, res, lang))
    if targets:
        names = ", ".join(r.get("repo_name") or r["project_id"] for r in targets)
        return CommandResult.ok(_t(
            f"📦 '{ini.get('name')}' already works on: {names}. To add another repo: "
            f"/project repo {ini['id']} owner/name",
            f"📦 مشروع «{ini.get('name')}» شغّال على: {names}. لتضيف ريبو تاني: "
            f"/project repo {ini['id']} owner/name", lang))
    if (ini.get("kind") or "") != "new":
        return CommandResult.ok(_t(
            "This project continues existing code — pick its repos with /project new … "
            "repos=… or switch it: /project kind <project> new",
            "هالمشروع بيكمّل على كود موجود — اختار ريبوهاته بـ /project new … repos=… أو "
            "غيّر نوعه: /project kind <المشروع> new", lang))
    if mode == "check":
        chk = await greenfield.check(ctx.tenant_id, ini, by=user["id"], source="command")
        if chk["found"]:
            return CommandResult.ok(greenfield.connected_text(ini, chk["result"], lang))
        out = await greenfield.present_card(origin, ini,
                                            prefix=greenfield.not_found_text(ini, chk, lang))
        return CommandResult.ok(out, payload={"presented": True})
    out = await greenfield.present_card(origin, ini)
    log.info("project_repo_card", tenant_id=ctx.tenant_id, initiative_id=ini["id"],
             channel=ctx.channel)
    return CommandResult.ok(out, payload={"presented": True})


HANDLERS = {"repo": repo_cmd}
