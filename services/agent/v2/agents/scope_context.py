"""v2/agents/scope_context.py — scope-context-phrases (default on; migfix2, owner
2026-11-10 13:02 UTC).

Forensic S-3T1YSE (Example, 2026-11-10): the request's own instruction was «المطلوب منك الان
مايلي: اريد جداول جديدة لهذا الموضوع» (new tables), and a parenthetical explained the purpose
— «يعني سيتم اظهاره في لوحة العميل والادارة» ("i.e. it will be shown in the client and admin
dashboards"). The spec generator turned that purpose clause into two extra todos in two other
projects (Student Portal #246, Admin Panel #77) plus an API.

This adds ONE block to the spec generator's prompt: display / purpose / context phrases are
context, not work items; work in a project the user did not explicitly ask to change is either
ONE clarifying question (genuine ambiguity only) or a suggested follow-up in the 'reasoning'
field — never a todo. The phrases found in the request are quoted back so the model can't miss
them. Pure; never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.scope_context")
_OFF = {"off", "0", "false", "no"}

_PATTERNS = (
    # English: "(i.e. / meaning / so that … shown …)", "it will be shown/displayed/used in …"
    re.compile(r"\((?:\s*(?:i\.?e\.?|ie|meaning|so that|which will|it will|that will|to be)\b)[^)]{3,200}\)", re.I),
    re.compile(r"\b(?:it|this|they|these|which|that)\s+(?:will|would|is going to|are going to)\s+be\s+"
               r"(?:shown|displayed|visible|used|consumed|presented|rendered)\s+(?:in|on|by|at)\s+[^.;()\n]{2,120}", re.I),
    re.compile(r"\bso\s+(?:that\s+)?(?:it|they|the \w+)\s+(?:can|could|will)\s+be\s+(?:shown|displayed|seen|used)"
               r"[^.;()\n]{0,120}", re.I),
    # Arabic: «يعني سيتم اظهاره في …», «سيتم عرضه في …», «رح ينعرض بـ …», parenthetical «(يعني …)»
    re.compile(r"\(\s*يعني[^)]{3,200}\)"),
    re.compile(r"(?:يعني\s+)?(?:سيتم|سوف\s+يتم|رح\s+يتم|راح\s+يتم|حيتم|بيتم)\s+"
               r"(?:اظهار|إظهار|عرض|استخدام|استعمال)(?:ه|ها|هم)?\s+(?:في|على|ب|داخل)\s*[^.)،\n]{2,120}"),
    re.compile(r"(?:رح|راح|سوف)\s+(?:ي|ت)(?:نعرض|ظهر|بين|ستخدم)\w*\s+(?:في|على|ب)\s*[^.)،\n]{2,120}"),
)

RULE = (
    "## Scope — context phrases are not work items\n"
    "- The deliverables are what the user explicitly asks for (\"I want…\", \"please add…\", "
    "\"المطلوب منك…\", \"اريد…\"). Phrases that only explain WHY, or WHERE / HOW the result will "
    "later be shown or used (\"it will be shown in the X dashboard\", \"so it can be displayed in…\", "
    "«يعني سيتم اظهاره في …») are CONTEXT: they shape the design (fields, naming, an assumption) but "
    "are NOT todos.\n"
    "- Work in a project / app / service the user did NOT explicitly ask to change (e.g. a dashboard or "
    "portal mentioned only as where the data will appear) is out of scope for this request. Do not "
    "plan todos for it. If it is genuinely unclear whether they want it now, ask ONE clarifying "
    "question; otherwise list it at the end of the 'reasoning' field as \"Suggested follow-up: …\".\n"
    "- An explicit imperative to change that other project (\"also show it in the admin panel\") IS "
    "in scope — this rule is only about context / purpose phrases."
)


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unavailable → env / default
        _log.debug("scope_context.flag_failed", error=type(e).__name__)
        return True


def context_phrases(message: str) -> list:
    """PURE. The display / purpose / context phrases of a request (≤ 6, de-duplicated)."""
    out: list = []
    text = str(message or "")
    for rx in _PATTERNS:
        for m in rx.finditer(text):
            s = " ".join(m.group(0).split())
            if s and not any(s in o or o in s for o in out):
                out.append(s[:200])
    return out[:6]


def block(message: str) -> str:
    """PURE. The prompt block (rule + the phrases found), '' when off."""
    if not enabled():
        return ""
    found = context_phrases(message)
    tail = ("\nIn THIS request these phrases are context only, not work items: "
            + "; ".join(f"«{p}»" for p in found)) if found else ""
    return RULE + tail


def apply(user_prompt: str, message: str, _projects=None) -> str:
    """The spec generator's user prompt + the block. Never raises."""
    try:
        b = block(message)
        if not b:
            return user_prompt
        _log.info("scope_context.block", phrases=len(context_phrases(message)))
        return (user_prompt or "") + "\n\n" + b
    except Exception as e:  # noqa: BLE001
        _log.debug("scope_context.apply_failed", error=type(e).__name__)
        return user_prompt


__all__ = ["apply", "block", "context_phrases", "enabled", "RULE"]
