"""Entailment proxy (pure, sync) — does the support text back the claim?

The validator is sync and calls `entail_fn(support, claim)` inline, so the P1
SHADOW default is a deterministic token-overlap heuristic (no LLM cost). It is a
PROXY, deliberately conservative; the LLM entailment judge (§4.5) is a documented
follow-up that swaps in here once shadow shows where the heuristic is too weak.
Used for both quote⊢claim and findings⊢recommendation checks.
"""
from __future__ import annotations

import re

_STOP = frozenset({
    "the", "a", "an", "of", "to", "for", "and", "or", "is", "are", "be", "in",
    "on", "by", "with", "as", "at", "it", "this", "that", "we", "you", "your",
    "should", "use", "using", "can", "will", "may", "via", "per", "than", "then",
    "therefore", "so", "but", "if", "when", "from", "into", "their", "its",
})


def _content_words(s: str) -> set:
    toks = re.findall(r"[a-z0-9]+", (s or "").lower())
    return {t for t in toks if t not in _STOP and len(t) > 2}


def heuristic_entail(support: str, claim: str, *, floor: float = 0.5) -> bool:
    """True if a meaningful fraction of the claim's content words appear in the
    support text. Empty claim ⇒ True; empty support with a real claim ⇒ False."""
    cw = _content_words(claim)
    if not cw:
        return True
    sw = _content_words(support)
    if not sw:
        return False
    return (len(cw & sw) / len(cw)) >= floor


__all__ = ["heuristic_entail"]
