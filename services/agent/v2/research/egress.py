"""Egress filter — what may leave the building in a research query (pure).

Research questions/search queries go to a third-party search vendor (Brave) and to
arbitrary fetched domains. They must be **abstracted**: a question is "ALB
certs-per-listener limit", never "acme-corp-prod-alb cert limit". This module
strips/blocks anything customer-specific BEFORE it is sent (EXTERNAL_RESEARCH_PLAN
§5/R15). Pure + deterministic; shadow logs every (raw → clean, blocked?) decision.
"""
from __future__ import annotations

import math
import re
from collections import Counter

# repo-path-ish tokens: a/b/c.py, src/foo/bar, x\y\z, dotted code paths
_PATH_RE = re.compile(r"""
    (?:[\w.-]+[\\/])+[\w.-]+      |   # foo/bar/baz, src\a\b
    \b\w+(?:\.\w+){2,}\b              # a.b.c dotted namespace / file.ext.ext
""", re.X)
_HOST_RE = re.compile(r"\b(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}\b", re.I)
# secret-shaped: long base64-ish / hex runs, common key prefixes
_SECRET_RE = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|xox[baprs]|AKIA|ASIA|AIza)[\w-]{8,}\b"
    r"|\b[A-Fa-f0-9]{32,}\b"
    r"|\b[A-Za-z0-9+/]{40,}={0,2}\b")
_ID_RE = re.compile(r"\b(?:proj|spec|tenant|usr|user|org|acct|account)[_-][\w-]{4,}\b", re.I)
_WS_RE = re.compile(r"\s+")

# Generic infra/vendor/standard words that are SAFE to keep (so we don't over-strip
# a host like "amazon.com" when it's actually the abstract subject of research).
_SAFE_HOSTS = frozenset({
    "aws.amazon.com", "amazon.com", "docs.aws.amazon.com", "stripe.com",
    "cloudflare.com", "azure.com", "microsoft.com", "google.com",
})


def _shannon(tok: str) -> float:
    if not tok:
        return 0.0
    c = Counter(tok)
    n = len(tok)
    return -sum((v / n) * math.log2(v / n) for v in c.values())


def _high_entropy(tok: str) -> bool:
    # opaque identifier-looking token: long, mixed, high entropy, not a real word
    return len(tok) >= 16 and _shannon(tok) >= 3.5 and bool(re.search(r"\d", tok)) \
        and bool(re.search(r"[A-Za-z]", tok))


def sanitize_query(raw: str) -> tuple[str, list[str]]:
    """Return (clean_query, reasons[]). reasons is non-empty when something was
    stripped — surfaced in shadow logs for review. Never raises."""
    reasons: list[str] = []
    q = raw or ""

    if _SECRET_RE.search(q):
        q = _SECRET_RE.sub(" ", q)
        reasons.append("stripped secret-shaped token")
    if _ID_RE.search(q):
        q = _ID_RE.sub(" ", q)
        reasons.append("stripped customer identifier")

    def _host_sub(m):
        h = re.sub(r"^https?://", "", m.group(0).lower())
        if h in _SAFE_HOSTS:
            return m.group(0)
        reasons.append("stripped hostname")
        return " "
    q = _HOST_RE.sub(_host_sub, q)

    def _path_sub(m):
        t = m.group(0)
        if re.sub(r"^https?://", "", t.lower()) in _SAFE_HOSTS:
            return t   # a safe vendor host kept above, not a repo path
        reasons.append("stripped repo path")
        return " "
    q = _PATH_RE.sub(_path_sub, q)

    # any remaining opaque high-entropy token
    kept = []
    for tok in q.split():
        if _high_entropy(tok):
            reasons.append("stripped high-entropy token")
            continue
        kept.append(tok)
    q = _WS_RE.sub(" ", " ".join(kept)).strip()

    # de-dup reasons, keep order
    seen, uniq = set(), []
    for r in reasons:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return q, uniq


def is_safe_to_send(raw: str) -> bool:
    """Block outright if, after sanitizing, the query is empty or still looks
    like it leaks (defense in depth — caller should ASK instead of researching)."""
    clean, _ = sanitize_query(raw)
    if len(clean) < 3:
        return False
    return not (_SECRET_RE.search(clean) or _ID_RE.search(clean))


__all__ = ["sanitize_query", "is_safe_to_send"]
