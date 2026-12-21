"""commands/handlers/project_timeline.py — /project subcommands of Projects
Phase 4.

  /project timeline <project>      progress + blockers + Squad vs human time +
                                   date range (card with buttons where decision
                                   cards are on: 🚧 Blockers · 📊 Status ·
                                   ✅ Approve when a gate waits for you)
  /project handoff <project>       the handoff brief for yourself (R8.8)
  /project assign <project> <role> <person>   (commands/handlers/project.py →
                                   initiatives.handoff.assign: RACI swap +
                                   decision row + the brief to the new person)

With the flag off both sub-commands answer exactly like an unknown
sub-command (the /project usage). Language follows the user; tech_support
(plain audience) gets plain language (no spec ids / PR links / code map).
"""
from __future__ import annotations

import os

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def portal_url(iid: str = "") -> str:
    base = __import__("branding").admin_url()
    return f"{base}/projects/{iid}" if iid else f"{base}/projects"


def _off(ctx, lang: str):
    from commands.handlers.project import USAGE_AR, USAGE_EN  # noqa: PLC0415
    return CommandResult.ok(_t(USAGE_EN, USAGE_AR, lang))


def _live(ctx) -> bool:
    from initiatives import flag  # noqa: PLC0415
    return flag.timeline_live(ctx.tenant_id, ctx.user_id)


def _ui_on(tenant_id: str) -> bool:
    try:
        from chat import cards  # noqa: PLC0415
        return cards.cards_enabled(tenant_id)
    except Exception as e:
        log.debug("project_timeline_ui_flag_failed", error=str(e)[:160])
        return False


def my_gate(tenant_id: str, iid: str, user: dict):
    """The waiting gate this user may decide (sheet → plan → check-in →
    done), or None. Same checks as the chat card (store.may_decide + R8.9)."""
    from initiatives import gates, raci, store  # noqa: PLC0415
    dec = store.pending_charter(tenant_id, iid) or gates.pending_gate(tenant_id, iid)
    if not dec or not store.may_decide(dec, user["id"]):
        return None
    if not raci.role_allows(user.get("role") or "", "A", dec.get("decision_type") or ""):
        return None
    return dec


def timeline_text(tenant_id: str, ini: dict, user: dict, lang: str) -> tuple[str, dict]:
    from initiatives import (
        costs,  # noqa: PLC0415
        timeline,  # noqa: PLC0415
    )
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    tl = timeline.build(tenant_id, ini["id"]) or {}
    text = timeline.render(tl, lang, technical=not is_plain_audience(user),
                           show_cost=costs.sees_billing(user))
    text += "\n" + _t(f"🌐 {portal_url(ini['id'])}", f"🌐 {portal_url(ini['id'])}", lang)
    return text, tl


def timeline_card(origin, ini: dict, user: dict, text: str) -> dict:
    from chat import ui  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    btns = [Button("blockers", "🚧 Blockers"), Button("status", "📊 Status")]
    gate = my_gate(origin.tenant_id, ini["id"], user)
    if gate:
        btns.insert(0, Button("approve", approve_label(_gate_kind(gate), origin.lang),
                              "primary"))
    return ui.make(origin, "timeline", text, btns, {"iid": ini["id"],
                                                   "gate": (gate or {}).get("id")})


def approve_label(kind: str, lang: str) -> str:
    """'✅ Approve the plan' / '✅ اعتمد الخطة' — the gate's name in the user's language."""
    from chat import ui  # noqa: PLC0415
    from chat.cards import t  # noqa: PLC0415
    return t("✅ Approve " + ui.gate_label(kind, "en"), "✅ اعتمد " + ui.gate_label(kind, "ar"),
             lang)


def _gate_kind(dec: dict) -> str:
    from chat import cards  # noqa: PLC0415
    return cards.decision_kind(dec, "A") or "question"


async def timeline_cmd(ctx, user, rest, lang) -> CommandResult:
    if not _live(ctx):
        return _off(ctx, lang)
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    text, _tl = timeline_text(ctx.tenant_id, ini, user, lang)
    if not _ui_on(ctx.tenant_id):
        return CommandResult.ok(text)
    from chat import ui  # noqa: PLC0415
    card = timeline_card(ui.origin_from_ctx(ctx, lang), ini, user, text)
    return CommandResult.ok(ui.plain_text(card, numbered=False), payload={"ui": card, "lead": ""})


def blockers_text(tenant_id: str, ini: dict, user: dict, lang: str) -> str:
    from initiatives import timeline  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    tl = timeline.build(tenant_id, ini["id"]) or {}
    bl = tl.get("blockers") or []
    if not bl:
        return _t(f"✅ '{ini.get('name')}': nothing is blocked.",
                  f"✅ «{ini.get('name')}»: ما في شي واقف.", lang)
    tech = not is_plain_audience(user)
    lines = [_t(f"🚧 What '{ini.get('name')}' is waiting for:",
                f"🚧 شو ناطر «{ini.get('name')}»:", lang)]
    lines += [timeline.blocker_line(b, lang, tech) for b in bl[:12]]
    return "\n".join(lines)


async def handoff_cmd(ctx, user, rest, lang) -> CommandResult:
    if not _live(ctx):
        return _off(ctx, lang)
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    from initiatives import handoff  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    return CommandResult.ok(handoff.brief_text(ctx.tenant_id, ini, user, lang))


HANDLERS = {"timeline": timeline_cmd, "handoff": handoff_cmd}
