"""v2/dnt_terms.py — card-dnt-terms (default on; migfix2, owner 2026-11-10 13:02 UTC).

Do-not-translate terms for every card / message the language layer renders: the product name
"Squad" (the M4 card said «فريق», "a team"), "pull request" / "PR" (the card said
«طلب السحب (pull request)» and «لا تقم بالدمج (دمج)»), branch names and file paths (paths were
already protected). The language layer swaps them for placeholders before the model sees the
text and restores them verbatim afterwards (language_layer._protect_code). Pure; never raises.
"""
from __future__ import annotations

import re
from typing import Callable

from observability.logging import get_logger

_log = get_logger("squadcode.dnt_terms")
_OFF = {"off", "0", "false", "no"}

# outer constructs first: a branch name contains '/' and would otherwise be split by the path rule
BRANCH_RE = re.compile(r"(?<![\w/])(?:squadcode|feature|feat|fix|bugfix|hotfix|release|chore|user|"
                       r"refactor|docs)/[A-Za-z0-9][\w.\-]*(?:/[\w.\-]+)*")
TERM_RE = re.compile(r"\bpull requests?\b|\bPRs?\b(?:\s*#\d+)?|\bSquad(?:Code|code)?\b", re.I)
_CASE_SENSITIVE_SQUAD = re.compile(r"\bSquad(?:Code|code)?\b")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unavailable → env / default
        _log.debug("dnt_terms.flag_failed", error=type(e).__name__)
        return True


def _term(m: re.Match) -> bool:
    t = m.group(0)
    if t.lower().startswith("squad"):
        return bool(_CASE_SENSITIVE_SQUAD.fullmatch(t))   # "squad" the common noun stays translatable
    if t.lower().startswith("pr"):
        return t[:2] == "PR"   # "PR" / "PRs" / "PR #431" only in capitals ("pr" is not the term)
    return True


def protect(text: str, replace: Callable) -> str:
    """Swap branch names, then 'Squad' / 'pull request' / 'PR' for placeholders via replace(m)."""
    if not text or not enabled():
        return text
    text = BRANCH_RE.sub(replace, text)
    return TERM_RE.sub(lambda m: replace(m) if _term(m) else m.group(0), text)


__all__ = ["protect", "enabled", "BRANCH_RE", "TERM_RE"]
