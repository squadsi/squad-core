"""v2/todo_delivery.py — the owner's final never says «done» while an approved step was not done (honesty,
spec_150349b6 2026-12-13: 2 of 4 approved todos skipped, the owner still got «✅ خلص»).

The single agent records the approved todos it did not deliver on the spec (analysis.undone_todos, written by
v2/single_agent/on_mode after todo_check verified every claim against the diff). Every final-type owner message —
the short final (owner_minimal.compose_final), the «⏳ still finishing» final, the «✅ … ready to merge» line, the
CI-gate final and the held line (all through owner_db_note.append) — goes through apply():
  * a done claim on the first line («✅ خلص», «✅ اكتمل», «✅ Done», «⚠️ خلص بس بدّه مراجعة», «✅ خلص — v2#49 جاهز
    للدمج» …) becomes the partial line «⚠️ انعمل جزء من الطلب بس …» (its PR refs kept as a bullet);
  * the steps that were not done follow, one plain bullet each (code identifiers already taken out);
  * any other final (the ⏳ line) gets the same list appended.
Fixed per-dialect templates (Levantine / MSA / English, like owner_minimal). (default
on; "off" = the text unchanged). PURE except the flag read; never raises.
"""
from __future__ import annotations

import re
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.todo_delivery")

KEY = "undone_todos"
_OFF = ("0", "off", "false", "no")
_T = {
    "en": {"head": "⚠️ Only part of the request was done", "list": "These approved steps were not done:",
           "manual": "Needs manual work (Squad has no access to the server / its logs / deployed settings):"},
    "levantine": {"head": "⚠️ انعمل جزء من الطلب بس", "list": "هالخطوات يلّي وافقت عليها ما انعملت:",
                  "manual": "يحتاج تنفيذ يدوي (Squad ما عنده وصول للسيرفر أو سجلّاته أو إعداداته المنشورة):"},
    "msa": {"head": "⚠️ نُفِّذ جزء من الطلب فقط", "list": "لم تُنفَّذ هذه الخطوات التي وافقت عليها:",
            "manual": "يحتاج تنفيذ يدوي (لا وصول لـSquad إلى الخادم أو سجلّاته أو إعداداته المنشورة):"},
}
_CLAIM = re.compile(r"^\s*(?:✅|⚠️|☑️)\s*(?:Done|خلص|اكتمل)\b[^\n]*$")
_SUFFIX = re.compile(r"\s+—\s+(.+)$")


def on(tenant_id: str = "") -> bool:
    try:
        pass  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_delivery.flag_read_failed", error=type(e).__name__)
    return "on" not in _OFF


def _table(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def undone(an: Any) -> list:
    rows = (an or {}).get(KEY) if isinstance(an, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and str(r.get("title") or "").strip()]


def block(rows: list, lang: str = "en", dialect: str = "") -> list:
    """The not-done steps, then (sa-fixes2) the steps only the owner can do under «يحتاج تنفيذ يدوي»."""
    t = _table(lang, dialect)
    nd = [r for r in rows if r.get("kind") != "manual"]
    man = [r for r in rows if r.get("kind") == "manual"]
    out = ([t["list"]] + [f"• {str(r['title']).strip()}" for r in nd]) if nd else []
    return out + (([t["manual"]] + [f"• {str(r['title']).strip()}" for r in man]) if man else [])


def apply(text: str, an: Any, lang: str = "en", dialect: str = "") -> str:
    """PURE (+flag). The final with every not-done approved step named and no done claim. Never raises."""
    try:
        rows = undone(an)
        if not text or not rows or not on():
            return text
        t = _table(lang, dialect)
        if t["list"] in text or t["manual"] in text:
            return text
        lines = text.split("\n")
        if _CLAIM.match(lines[0]):      # the done claim → the partial line; the PR refs stay on their own lines
            m = _SUFFIX.search(lines[0])
            lines = [t["head"]] + ([f"• {m.group(1).strip()}"] if m and "#" in m.group(1) else []) + lines[1:]
        return "\n".join(lines + block(rows, lang, dialect))
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_delivery.apply_failed", error=type(e).__name__)
        return text


__all__ = ["KEY", "apply", "block", "on", "undone"]
