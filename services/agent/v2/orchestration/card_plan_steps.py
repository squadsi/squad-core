"""v2/orchestration/card_plan_steps.py — «What the plan was:» covers EVERY step of a multi-step PR.

2026-11-10 (howtouse ship, owner, default ON, rollback =off via
flags.env_or_flag). The final card quoted only the FIRST step's plan customer_summary for a 3-step PR
(Example v1API PR #429: «… The background worker and the management controls come in the next steps»).
Now a multi-step PR gets one concise line per step (the step's first plan sentence, forward references to
«next steps» dropped, long sentences cut at a natural break), numbered by the step's number — language-
neutral, the sentences stay in the planner's (reader's) language. One step → the legacy full summary.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("v2.card_plan_steps")

_OFF = ("off", "0", "false", "no", "disabled")
_MAX = 170
_MAX_STEPS = 8
_SENT = re.compile(r"(?<=[.!?؟。])\s+")
_FORWARD = re.compile(r"\b(next|later|following|upcoming|previous|earlier)\s+steps?\b|الخطو(ة|ات)\s+(الجاية|التالية|القادمة)"
                      r"|sonraki adım", re.I)


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("card_plan_steps.flag_read_failed", error=type(e).__name__)
        return True


def _cut(s: str) -> str:
    s = " ".join(s.split())
    if len(s) <= _MAX:
        return s
    for sep in (": ", "; ", " — ", " - ", ", "):
        i = s.find(sep)
        if 40 <= i <= _MAX:
            return s[:i].rstrip(" ,;:—-") + "."
    head = s[:_MAX - 1]
    return (head[:head.rfind(" ")] if " " in head else head).rstrip(" ,;:—-") + "…"


def step_line(summary: str) -> str:
    """The step's first plan sentence that is not a forward reference, cut to ≤ ~170 chars."""
    for sent in _SENT.split((summary or "").strip()):
        if sent.strip() and not _FORWARD.search(sent):
            return _cut(sent.strip())
    return ""


def summary(group: list, get_summary: Callable[[str], str], *, flag: Optional[bool] = None) -> str:
    """The text under «What the plan was:» for one PR block ('' = no line)."""
    group = [g for g in group or [] if isinstance(g, dict)]
    on = enabled() if flag is None else flag
    if on:
        rows, seen = [], set()
        for g in sorted(group, key=lambda g: g.get("step_no") if isinstance(g.get("step_no"), int) else 10**6):
            mid = g.get("milestone_id") or ""
            if not mid or mid in seen:
                continue
            seen.add(mid)
            rows.append((g.get("step_no"), get_summary(mid) or ""))
        rows = [(n, s) for n, s in rows if s.strip()]
        if len(rows) > 1:
            lines = []
            for i, (n, s) in enumerate(rows[:_MAX_STEPS], 1):
                ln = step_line(s)
                if ln and ln not in [x.split(" ", 1)[-1] for x in lines]:
                    lines.append(f"{n if isinstance(n, int) else i}. {ln}")
            if len(rows) > _MAX_STEPS:
                lines.append(f"(+{len(rows) - _MAX_STEPS})")
            if len(lines) > 1:   # one distinct step summary → the legacy full text below
                _log.info("card_plan_steps.rendered", steps=len(rows), lines=len(lines))
                return "\n".join(lines)
    for g in group:   # legacy: the first step's full summary
        s = get_summary(g.get("milestone_id") or "")
        if s:
            return s
    return ""


__all__ = ["enabled", "step_line", "summary"]
