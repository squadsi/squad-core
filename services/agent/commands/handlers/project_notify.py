"""commands/handlers/project_notify.py — /project notify <project> [all|prs|gates|digest|off]
(project progress updates, initiatives/progress.py).

Per project and per person (charter_json.progress_notify; default all):
  all     every update: steps started (batched), PRs ready (with CI), merges +
          goal progress, skipped / stopped steps, waits
  prs     PRs, CI results, merges and anything that needs you — no "started" lines
  gates   only what needs you (stopped steps, waits); decision cards as always
  digest  one daily summary instead of live updates
  off     no progress updates for this project

Decision cards (sheet / plan / check-in / goal done / questions) are never
muted here — a project would stall without them. Anyone who can see the
project can set their OWN setting; nobody can change another person's.
"""
from __future__ import annotations

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)

_ALIASES = {"on": "all", "everything": "all", "pr": "prs", "decisions": "gates", "daily": "digest",
            "mute": "off", "none": "off", "كل": "all", "الكل": "all", "يومي": "digest",
            "ملخص": "digest", "اسكت": "off", "وقف": "off"}

_DESC_EN = {"all": "every update (steps started, PRs ready with CI, merges, anything that needs "
                   "you)",
            "prs": "PRs, CI results, merges and anything that needs you",
            "gates": "only what needs you (decision cards always come)",
            "digest": "one daily summary instead of live updates",
            "off": "no progress updates (decision cards still come)"}
_DESC_AR = {"all": "كل التحديثات (بداية الخطوات، الـPR الجاهزة مع الفحوصات، الدمج، وأي شي بدّه "
                   "ياك)",
            "prs": "الـPR ونتائج الفحوصات والدمج وأي شي بدّه ياك",
            "gates": "بس الشي اللي بدّه ياك (بطاقات القرار دايماً بتوصل)",
            "digest": "ملخص واحد كل يوم بدل التحديثات المباشرة",
            "off": "بدون تحديثات تقدّم (بطاقات القرار بتضل توصل)"}


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def parse_mode(word: str) -> str:
    from initiatives.progress import MODES  # noqa: PLC0415
    w = (word or "").strip().lower()
    w = _ALIASES.get(w, w)
    return w if w in MODES else ""


async def notify_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    from initiatives import progress  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    parts = (rest or "").split()
    word = parts[-1] if len(parts) > 1 else ""
    name = ini.get("name") or ini["id"]
    desc = _DESC_AR if (lang or "en").startswith("ar") else _DESC_EN
    if not word:
        cur = progress.mode_for(ini, user["id"])
        return CommandResult.ok(_t(
            f"🔔 Updates for '{name}': {cur} — {desc[cur]}.\n"
            f"Change: /project notify {ini['id']} all|prs|gates|digest|off",
            f"🔔 تحديثات «{name}»: {cur} — {desc[cur]}.\n"
            f"للتغيير: /project notify {ini['id']} all|prs|gates|digest|off", lang))
    mode = parse_mode(word)
    if not mode:
        return CommandResult.ok(_t(
            "Choose one: all · prs · gates · digest · off — e.g. "
            f"/project notify {ini['id']} prs",
            f"اختار وحدة: all · prs · gates · digest · off — مثلاً /project notify {ini['id']} prs",
            lang))
    progress.set_mode(ctx.tenant_id, ini, user["id"], mode)
    log.info("project_notify_mode_set", tenant_id=ctx.tenant_id, initiative_id=ini["id"],
             user_id=user["id"], mode=mode)
    return CommandResult.ok(_t(f"🔔 OK — '{name}': {mode} — {desc[mode]}.",
                               f"🔔 تمام — «{name}»: {mode} — {desc[mode]}.", lang))


HANDLERS = {"notify": notify_cmd}
