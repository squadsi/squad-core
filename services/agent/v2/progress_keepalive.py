"""v2/progress_keepalive.py — fewer, more concrete "still working" pings (2026-12-22).

Live pytest #14853 trial: while spec generation ran (5-min LLM calls, retries, a repair
pass) the customer got "⏳ Still on it…" every 30 s for 14-20 min — ~30 identical
pings that said nothing about where the work was. Now:

* the keepalive backs off: 30 s, 60 s, 120 s, then every 180 s
  (PROGRESS_KEEPALIVE_S = first gap, PROGRESS_KEEPALIVE_MAX_S = cap) — a 15-min wait
  gets ~7 pings instead of ~30;
* every ping says the stage and how long it has been ("⏳ Still drafting your plan —
  6 min so far."), plus a concrete progress line when the caller has one
  ("📚 Indexing pytest: 142/317 files.");
* a ping identical to the previous one is not sent again.

Pure helpers; the orchestrator's _progress_heartbeat owns the sending.
"""
from __future__ import annotations

import os
from typing import Iterator

from observability.logging import get_logger

_log = get_logger(__name__)

_ELAPSED = {
    "en": "⏳ Still drafting your plan — {mins} min so far.",
    "ar": "⏳ ما زلت أكتب خطتك — مضت {mins} دقيقة حتى الآن.",
    "tr": "⏳ Planını hâlâ hazırlıyorum — şimdiye kadar {mins} dk.",
    "es": "⏳ Sigo preparando tu plan — {mins} min hasta ahora.",
    "fr": "⏳ Je prépare toujours votre plan — {mins} min jusqu'ici.",
    "pt": "⏳ Ainda preparando seu plano — {mins} min até agora.",
    "de": "⏳ Ich arbeite noch an deinem Plan — bisher {mins} Min.",
    "fa": "⏳ هنوز برنامه‌تان را می‌نویسم — تا الان {mins} دقیقه.",
    "zh": "⏳ 仍在制定您的方案 — 已用 {mins} 分钟。",
}
_UNDER_A_MINUTE = {
    "en": "⏳ Still drafting your plan…",
    "ar": "⏳ ما زلت أكتب خطتك…",
}


def first_gap_s() -> float:
    try:
        return max(10.0, float(os.getenv("PROGRESS_KEEPALIVE_S", "30") or 30))
    except ValueError:
        _log.warning("progress_keepalive.first_gap_invalid")
        return 30.0


def max_gap_s() -> float:
    try:
        return max(first_gap_s(), float(os.getenv("PROGRESS_KEEPALIVE_MAX_S", "180") or 180))
    except ValueError:
        _log.warning("progress_keepalive.max_gap_invalid")
        return 180.0


def delays() -> Iterator[float]:
    """30, 60, 120, 180, 180, … (doubling from the first gap, capped)."""
    gap, cap = first_gap_s(), max_gap_s()
    while True:
        yield min(gap, cap)
        gap = min(gap * 2, cap)


def message(lang: str, elapsed_s: float, progress: str = "") -> str:
    """The keepalive line in the reader's language: stage + elapsed minutes (+ the
    caller's concrete progress line)."""
    lang = lang if lang in _ELAPSED else "en"
    mins = int(max(0.0, elapsed_s) // 60)
    base = (_ELAPSED[lang].format(mins=mins) if mins >= 1
            else _UNDER_A_MINUTE.get(lang, _UNDER_A_MINUTE["en"]))
    extra = str(progress or "").strip()
    return f"{base}\n{extra}" if extra else base


__all__ = ["delays", "first_gap_s", "max_gap_s", "message"]
