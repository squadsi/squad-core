"""Research findings schema + authority policy (pure, no DB, no network).

The research agent returns a `ResearchResult`; the validator (`validator.py`)
turns it into a `ValidatedResearch` by enforcing — in CODE, not model preference —
that every external claim is **true, sourced, authoritative, fresh, and entailed**,
and that the *recommendation itself* is entailed by surviving facts (not just that
the facts are individually true). See EXTERNAL_RESEARCH_PLAN.md §4.

Nothing here touches the network or the DB — it is the deterministic policy layer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

# ── taxonomy ───────────────────────────────────────────────────────────
KINDS = ("limit", "best_practice", "api_contract", "constraint", "cost")
CONFIDENCE = ("high", "med", "low")

# kinds whose source MUST be an official-docs domain (authority gate)
AUTHORITY_REQUIRED_KINDS = frozenset({"limit", "constraint", "api_contract"})
# kinds that go stale fast ⇒ require a recent, dated source (freshness gate)
FRESHNESS_KINDS = frozenset({"limit", "constraint"})
# kinds that must be corroborated by ≥2 independent sources (cross-check gate)
CROSSCHECK_KINDS = frozenset({"limit", "constraint", "best_practice"})

# Official-docs allowlist (eTLD+1). For AUTHORITY_REQUIRED_KINDS, only sources
# whose eTLD+1 is in here count — a stale StackOverflow/SEO-spam page cannot
# ground a quota/limit/contract. Curated + ops-configurable
OFFICIAL_DOCS_ALLOWLIST = frozenset({
    "amazon.com",        # docs.aws.amazon.com
    "aws.amazon.com",
    "microsoft.com",     # learn.microsoft.com / azure
    "azure.com",
    "google.com",        # cloud.google.com
    "googleapis.com",
    "cloud.google.com",
    "stripe.com",
    "cloudflare.com",
    "auth0.com",
    "okta.com",
    "twilio.com",
    "sendgrid.com",
    "github.com",        # docs.github.com
    "kubernetes.io",
    "postgresql.org",
    "mysql.com",
    "redis.io",
    "mongodb.com",
    "datatracker.ietf.org",
    "ietf.org",
    "w3.org",
    "python.org",
    "nodejs.org",
    "developer.mozilla.org",
    "mozilla.org",
})

# Known third-party SaaS vendors — soft layer for new-vendor detection on prose
# recommendations (§7/G2). Not NER-complete; tuned in shadow.
KNOWN_VENDORS = frozenset({
    "cloudflare", "stripe", "auth0", "okta", "twilio", "sendgrid", "mailgun",
    "datadog", "sentry", "segment", "snowflake", "fastly", "akamai", "vercel",
    "netlify", "heroku", "algolia", "elastic", "pusher", "ably", "launchdarkly",
    "plaid", "braintree", "paypal", "razorpay", "approximated", "ngrok",
})

# Multi-label public suffixes we care about, so foo.co.uk → eTLD+1 = foo.co.uk.
_MULTI_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "co.jp", "co.in", "com.br",
})


def etld1(url_or_host: str) -> str:
    """Best-effort eTLD+1 of a URL or bare host. Deterministic, no network.

    `https://docs.aws.amazon.com/x` → `amazon.com`; `foo.co.uk` → `foo.co.uk`.
    """
    if not url_or_host:
        return ""
    host = url_or_host.strip().lower()
    if "://" in host or host.startswith("//"):
        host = urlsplit(host if "://" in host else "http:" + host).hostname or ""
    else:
        host = host.split("/")[0]
    host = (host or "").rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    labels = [p for p in host.split(".") if p]
    if len(labels) <= 2:
        return ".".join(labels)
    last2 = ".".join(labels[-2:])
    if last2 in _MULTI_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last2


@dataclass(slots=True)
class Finding:
    id: str
    claim: str
    source_url: str
    quote: str
    kind: str
    recommendation: str = ""
    source_title: str = ""
    source_date: Optional[str] = None   # ISO-8601 (YYYY-MM-DD…) or None
    confidence: str = "med"


@dataclass(slots=True)
class ResearchResult:
    """Raw output of the research agent (pre-validation)."""
    recommended_approach: str = ""
    why: str = ""
    recommended_from_finding_ids: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    alternatives: list[dict] = field(default_factory=list)
    business_choices: list[dict] = field(default_factory=list)
    crosses_threshold: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ValidatedResearch:
    """Validator output. `recommendation_valid=False` ⇒ fail-closed → ASK."""
    findings: list[Finding] = field(default_factory=list)        # survivors only
    recommended_approach: Optional[str] = None                   # None if invalid
    recommendation_valid: bool = False
    must_ask: bool = False                                       # surface a question
    crosses_threshold: list[str] = field(default_factory=list)   # code-derived ∪ model
    dropped: list[tuple] = field(default_factory=list)           # (finding_id, reason)


__all__ = [
    "KINDS", "CONFIDENCE", "AUTHORITY_REQUIRED_KINDS", "FRESHNESS_KINDS",
    "CROSSCHECK_KINDS", "OFFICIAL_DOCS_ALLOWLIST", "KNOWN_VENDORS", "etld1",
    "Finding", "ResearchResult", "ValidatedResearch",
]
