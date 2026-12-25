"""v2/intake_qrouter.py — cheap status-question gate ahead of spec generation.

Incident 2026-07-02: a user typed "where is the pr" while his spec was
building. The message went into SPEC GENERATION, confidence never reached
the floor, and the chain walked FOUR providers plus retries (~10 full LLM
calls over 6 minutes) to conclude… a clarification. A status question is
not a build task; it deserves a status answer, not a model cascade.

This module is the PURE classifier: deterministic, conservative, no LLM,
no I/O. It only flags messages that are OBVIOUSLY status questions —
short, question-shaped, status-vocabulary, with NO task/imperative signal.
Anything with a hint of work in it stays a task (false negatives are cheap:
the pipeline handles them today; a false positive would eat a real task,
so every rule errs toward "task").

Flag: SQ_INTAKE_QROUTER = off | shadow | apply (default off).
  shadow → callers log the would-divert decision, behaviour unchanged.
  apply  → callers answer with status instead of enqueueing generation.
"""
from __future__ import annotations

import os
import re

# Status vocabulary — the message must contain at least one (EN + AR).
_STATUS_WORDS = re.compile(
    r"(\bpr\b|pull request|status|ready|done|finished|progress|update\b|"
    r"وين|أين|شو صار|شو الوضع|خلص|جاهز|وصل)",
    re.IGNORECASE,
)

# Question shape — starts with a question word or ends with a question mark.
_QUESTION_SHAPE = re.compile(
    r"^(where|when|what|is|are|did|has|have|how long|any)\b|[?؟]\s*$"
    r"|^(وين|أين|إيمتى|امتى|هل|شو)\b",
    re.IGNORECASE,
)

# Task signal — ANY of these keeps the message a task. Imperative verbs,
# code/url/backtick content, bug vocabulary, length.
_TASK_SIGNALS = re.compile(
    r"(\bfix\b|\badd\b|\bbuild\b|\bcreate\b|\bimplement\b|\bchange\b|"
    r"\bupdate the\b|\bremove\b|\bdelete\b|\brefactor\b|\bdeploy\b|"
    r"\berror\b|\bbug\b|\bfail|\b500\b|\b401\b|\b404\b|"
    r"https?://|<http|`|\.py\b|\.ts\b|\.cs\b|/v\d|/api|"
    r"صلح|أضف|ضيف|اعمل|ابني|غيّر|احذف|شيل|عدل|خطأ|مشكلة|عطل)",
    re.IGNORECASE,
)

_MAX_LEN = 60  # a real task description is longer than a status ping


def qrouter_mode() -> str:
    """'off' (default) | 'shadow' | 'apply'."""
    raw = (os.getenv("SQ_INTAKE_QROUTER", "off") or "off").strip().lower()
    return raw if raw in ("shadow", "apply") else "off"


def is_status_question(text: str) -> bool:
    """True ONLY for an obvious status ping. Conservative by design."""
    t = (text or "").strip()
    if not t or len(t) > _MAX_LEN:
        return False
    if _TASK_SIGNALS.search(t):
        return False
    if not _STATUS_WORDS.search(t):
        return False
    return bool(_QUESTION_SHAPE.search(t))


def status_reply(latest_state: str = "", ref: str = "") -> str:
    """The apply-mode answer. Plain language, bilingual-friendly, and always
    ends by inviting a real task so a misfire costs one extra message."""
    state_line = {
        "executing": "Your task is being built right now 🔨",
        "pending_approval": "Your plan is ready and waiting for approval ✋",
        "completed": "Your last task is done ✅",
        "failed": "Your last task hit a problem inside Squad — nothing was changed",
    }.get((latest_state or "").strip().lower(),
          "I'm on your request — it's in progress")
    ref_line = f" ({ref})" if ref else ""
    return (
        f"{state_line}{ref_line}. I'll update you the moment there's news. "
        f"إذا قصدك مهمة جديدة، اوصفها وبباشر فيها فوراً."
    )


__all__ = ["qrouter_mode", "is_status_question", "status_reply"]
