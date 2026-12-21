"""Dual trigger — should this request get external research? (pure, no LLM/DB).

PRIMARY = request-DOMAIN classifier: does the request name an external
*vendor / standard / quota / algorithm* whose correct handling needs knowledge a
general model may not hold reliably or currently? Fires REGARDLESS of the draft's
confidence — the fix for the *confident, no-footprint hallucination* (SAML SSO on
an email-only app; OFFSET-vs-keyset pagination) that draft-uncertainty alone misses.

SECONDARY = draft-uncertainty: the model already punted an architecture question
or is low-confidence on an external-touching request.

Keyed on NAMED external entities (not generic words like "scale"/"limit") to keep
false-positives low. The optional LLM refinement (precise research questions) lives
in the prod wiring; this module is the cheap deterministic gate + a question seed.
See EXTERNAL_RESEARCH_PLAN §2. Never raises.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from v2.research.schema import etld1

# Named external entities — matching these (not generic verbs) keeps FP low.
_VENDORS = {
    "aws", "amazon web services", "cloudflare", "cloudfront", "stripe", "twilio",
    "sendgrid", "mailgun", "auth0", "okta", "plaid", "paypal", "braintree",
    "datadog", "sentry", "segment", "snowflake", "fastly", "akamai", "azure",
    "gcp", "google cloud", "firebase", "cognito", "dynamodb", "lambda", "acm",
    "alb", "elb", "route53", "ses", "sns", "sqs", "s3", "cloudfront",
}
_STANDARDS = {
    "saml", "sso", "oauth", "oauth2", "openid", "oidc", "jwt", "gdpr", "ccpa",
    "pci", "pci-dss", "hipaa", "soc2", "webhook", "webhooks", "ldap", "scim",
    "smtp", "dkim", "spf", "dmarc", "ics", "icalendar", "rrule", "tax",
}
_ALGORITHMS = {
    "pagination", "keyset", "cursor pagination", "idempotency", "idempotent",
    "rate limiting", "rate limit", "backoff", "deduplication", "sharding",
    "consistent hashing", "spaced repetition", "full-text search", "fuzzy search",
}
# vendor-stack detection → "current vendor" label for current-vendor-first research
_VENDOR_HOSTS = {
    "amazon.com": "aws", "aws.amazon.com": "aws", "stripe.com": "stripe",
    "cloudflare.com": "cloudflare", "twilio.com": "twilio", "auth0.com": "auth0",
    "azure.com": "azure", "microsoft.com": "azure", "googleapis.com": "gcp",
}
_VENDOR_WORDS = {
    "aws": "aws", "amazon": "aws", "cloudfront": "aws", "lambda": "aws",
    "dynamodb": "aws", "cognito": "aws", "elastic beanstalk": "aws",
    "stripe": "stripe", "cloudflare": "cloudflare", "twilio": "twilio",
    "auth0": "auth0", "azure": "azure", "gcp": "gcp", "firebase": "gcp",
}

_ARCH_Q_RE = re.compile(
    r"which (architecture|approach|option|service|provider)"
    r"|how should (we|i)\b"
    r"|should we use\b"
    r"|what.{0,20}\b(architecture|approach)\b"
    r"|\bprefer\b.{0,40}\?", re.I)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _hits(text: str, terms: set) -> list:
    out = []
    for t in terms:
        pat = rf"\b{re.escape(t)}\b" if " " not in t else re.escape(t)
        if re.search(pat, text):
            out.append(t)
    return sorted(set(out))


@dataclass(slots=True)
class TriggerDecision:
    knowledge_bound: bool = False
    source: str = "none"                    # domain | draft | both | none
    domains: dict = field(default_factory=dict)   # {"vendor":[...], "standard":[...]}
    seed_questions: list = field(default_factory=list)
    current_vendor: str | None = None


def classify_request(text: str) -> dict:
    """Pure domain match. Returns {vendor:[], standard:[], algorithm:[]}."""
    t = _norm(text)
    return {
        "vendor": _hits(t, _VENDORS),
        "standard": _hits(t, _STANDARDS),
        "algorithm": _hits(t, _ALGORITHMS),
    }


def draft_is_uncertain(draft: dict, *, confidence_floor: float = 0.75) -> bool:
    if not draft:
        return False
    reasoning = str(draft.get("reasoning") or "")
    if _ARCH_Q_RE.search(reasoning):
        return True
    try:
        conf = float(draft.get("confidence"))
    except (TypeError, ValueError):
        conf = 1.0
    if conf < confidence_floor:
        blob = _norm(" ".join(str(draft.get(k) or "") for k in ("intent", "reasoning")))
        if any(classify_request(blob).values()):
            return True
    return False


def detect_current_vendor(text: str = "", repo_hosts=()) -> str | None:
    for h in repo_hosts or ():
        v = _VENDOR_HOSTS.get(etld1(h))
        if v:
            return v
    t = _norm(text)
    for word, vendor in _VENDOR_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", t):
            return vendor
    return None


def decide(request_text: str, draft: dict | None = None, *, repo_hosts=()) -> TriggerDecision:
    """Combine domain (primary) + draft-uncertainty (secondary). Never raises."""
    try:
        domains = {k: v for k, v in classify_request(request_text).items() if v}
        domain_hit = bool(domains)
        draft_hit = draft_is_uncertain(draft) if draft else False
        kb = domain_hit or draft_hit
        source = ("both" if domain_hit and draft_hit
                  else "domain" if domain_hit else "draft" if draft_hit else "none")
        seeds: list = []
        for terms in domains.values():
            for term in terms:
                seeds.append(f"{term} limits and best practices")
        return TriggerDecision(
            knowledge_bound=kb, source=source, domains=domains,
            seed_questions=seeds[:3],
            current_vendor=detect_current_vendor(request_text, repo_hosts))
    except Exception:
        return TriggerDecision()


__all__ = ["TriggerDecision", "classify_request", "draft_is_uncertain",
           "detect_current_vendor", "decide"]
