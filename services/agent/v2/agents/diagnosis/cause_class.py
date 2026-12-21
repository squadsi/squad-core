"""v2/agents/diagnosis/cause_class.py — map a symptom to a deployment/runtime
CAUSE CLASS (S3.1). This is Tier-1 of the topology signal: a small, deliberately
high-precision table of console/error fingerprints → class, plus a prior-spec
sweep (a class recurring across the tenant's PRIOR specs is exactly how the human
found SCORM — the "unable to find the LMS API" line lived in earlier specs, not
the current message).

PURE + I/O-free → unit-tested. The LLM "candidate classes" tier (S3.1b) and the
lens that CONSUMES the class (S3.2) are separate; this module only classifies and
is wired SHADOW (log-only) . Kept small on
purpose — the map is evolving, grown from `diagnosis.cause_class` shadow misses.
"""
from __future__ import annotations

import re

CROSS_ORIGIN_API = "cross_origin_api_discovery"
CORS = "cors"
FRAME_DENIED = "frame_denied"
MIXED_CONTENT = "mixed_content"
CROSS_ORIGIN_FRAME = "cross_origin_frame_access"
AUTH_REDIRECT_LOOP = "auth_redirect_loop"

# The deployment/runtime classes the topology lens (S3.2) reasons about.
TOPOLOGY_CLASSES = frozenset({
    CROSS_ORIGIN_API, CORS, FRAME_DENIED, MIXED_CONTENT,
    CROSS_ORIGIN_FRAME, AUTH_REDIRECT_LOOP,
})

# High-precision fingerprints (specific enough to rarely hit prose). Order =
# priority. Each entry: (compiled regex, class).
_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"unable to find the (lms )?api|API_1484_11|window\.parent\.API|"
                r"course was unable to find", re.I), CROSS_ORIGIN_API),
    (re.compile(r"blocked by CORS policy|no 'access-control-allow-origin'|"
                r"access-control-allow-origin.*(missing|present)", re.I), CORS),
    (re.compile(r"refused to display.*x-frame-options|frame-ancestors|"
                r"in a frame because it set 'x-frame-options'", re.I), FRAME_DENIED),
    (re.compile(r"mixed content:.*(loaded over https|requested an insecure)", re.I),
     MIXED_CONTENT),
    (re.compile(r"blocked a frame with origin .* from accessing a cross-origin frame|"
                r"securityerror:.*(parent|frame)|permission denied to access property",
                re.I), CROSS_ORIGIN_FRAME),
    (re.compile(r"err_too_many_redirects|too many redirects|redirected you too many",
                re.I), AUTH_REDIRECT_LOOP),
]

_EMBED_RE = re.compile(
    r"\b(iframe|scorm|embed(ded)?|widget|api_1484|lms api|player|postmessage)\b", re.I)


def classify_cause(text: str) -> str:
    """Tier-1 deterministic class for a symptom string, or '' when none matches.
    High precision: the patterns are specific console/error fingerprints."""
    t = str(text or "")
    if not t:
        return ""
    for rx, cls in _PATTERNS:
        if rx.search(t):
            return cls
    return ""


def involves_embed(text: str) -> bool:
    """True when the symptom mentions an embed/iframe/SCORM/widget surface — a
    weak topology hint even without a console fingerprint."""
    return bool(_EMBED_RE.search(str(text or "")))


def sweep_prior_specs(messages: list[str], *, min_recur: int = 2) -> str:
    """A class recurring across the tenant's PRIOR spec messages is a strong
    topology signal even when the CURRENT message omits the console text (the
    SCORM shape). Return the most-recurring class that hits `min_recur`, else ''."""
    counts: dict[str, int] = {}
    for m in messages or []:
        c = classify_cause(m)
        if c:
            counts[c] = counts.get(c, 0) + 1
    if not counts:
        return ""
    cls, n = max(counts.items(), key=lambda kv: kv[1])
    return cls if n >= min_recur else ""


def analyze(message: str, prior_messages: list[str] | None = None) -> dict:
    """Combine the current-message class + embed hint + prior-spec sweep into a
    single shadow record. Pure. The current message wins; the sweep is the
    fallback anchor."""
    cur = classify_cause(message)
    swept = sweep_prior_specs(prior_messages or [])
    return {
        "cause_class": cur or swept,
        "from_current": bool(cur),
        "from_prior_sweep": (not cur) and bool(swept),
        "involves_embed": involves_embed(message),
        "is_topology": (cur or swept) in TOPOLOGY_CLASSES,
    }
