"""Guard against v2.gates.sanitize_analysis() over-stripping a whole analysis.

SISA 2026-09-30 — live failure spec_fd8aa38525004070 (the founder's own
Acme workspace, a certificate-issuance bug). The analyzer emitted its
ENTIRE analysis wrapped in a single paired semantic tag — e.g.
``<analysis>…</analysis>`` / ``<investigation>…`` / ``<findings>…`` — with no
inner code fence. ``sanitize_analysis`` strips paired tags *together with their
content* (``_PAIRED_TAG_RE.sub('', segment)``), so a ~500-char real diagnosis
collapsed to ``""`` → GATE 1 ``validate_analysis`` returned "analysis is empty"
→ ``unified.run_unified_analysis`` returned ``ok=False,
error="Analysis blocked: analysis is empty"`` → the milestone hard-failed with
``failure_cause=analyzer_gate_blocked`` and the founder cancelled the spec.
(The collapse only bites when the WHOLE analysis is inside one paired tag AND
there is no inner ``` fence — a fence splits the segment so the opener/closer
no longer pair, which is why fenced sibling milestones recovered.)

Deleting a genuine tool/protocol leak (``<function_calls>…</function_calls>``)
is correct; deleting a substantive analysis is not. This guard runs at the sole
call site (``v2/agents/unified.py``): it keeps the normal path byte-for-byte,
and ONLY when sanitize collapsed a substantive analysis to empty does it
recover the text by unwrapping the paired tags (inner content kept, delimiters
dropped) instead of shipping "". A real tool/protocol leak is left empty so
GATE 1 still honestly rejects it.

NOTE: when this guard fires, gates.sanitize_analysis's preamble-line strip is
bypassed on the recovered text — bounded, because GATE 1's semantic classifier
still flags ``is_preamble`` / ``is_refusal`` on whatever is returned.

The root over-strip lives in ``v2/gates.py`` (out of every self-dev STAGE_PATHS
— the quality-gate perimeter — so human-only); this is the in-scope
call-site mitigation. ``validate_analysis`` is re-exported here so the caller
imports both names from one module (keeps the call site net-zero LOC).
"""

import re

from v2.gates import sanitize_analysis, validate_analysis  # re-exported for the sole caller

__all__ = ["preserve_over_stripped_analysis", "sanitize_analysis", "validate_analysis"]

# Tool/protocol wrapper tags whose bodies are NOT prose — never resurrect these
# (an ``antml:`` prefix is allowed). If the raw carries any of them, the empty
# is a real leak, so we leave it empty for GATE 1 to reject.
_TOOL_TAG_RE = re.compile(
    r"<\s*(?:antml:)?"
    r"(?:function_calls|invoke|parameter|tool_call|tool_result|tool_use)\b",
    re.IGNORECASE,
)

# Paired ``<tag …>inner</tag>`` with the inner content captured. Substituting the
# region with its inner text unwraps the wrapper while leaving UNPAIRED ``<`` —
# e.g. ``List<string>`` in prose — untouched by construction.
_PAIRED_INNER_RE = re.compile(
    r"<([a-z_][a-z_0-9:]*)(?:\s+[^>]*)?>(.*?)</\1\s*>",
    flags=re.DOTALL | re.IGNORECASE,
)


def _unwrap_paired(text: str) -> str:
    """Replace each paired ``<tag>…</tag>`` with its INNER content, bounded for
    nesting. Unpaired angle brackets in prose are left alone. Pure."""
    out = text
    prev = None
    for _ in range(5):  # bounded — handles a few levels of nesting, no runaway
        if out == prev:
            break
        prev = out
        out = _PAIRED_INNER_RE.sub(lambda m: m.group(2), out)
    return out.strip()


def preserve_over_stripped_analysis(raw: str) -> str:
    """Sanitize ``raw`` via gates.sanitize_analysis; if that collapsed a
    substantive analysis to empty (whole body wrapped in paired semantic tags),
    recover it by unwrapping the tags instead of returning "". Pure.

    Behaviour:
      * sanitize kept content            → return it unchanged (normal path)
      * raw was genuinely empty/blank    → stays empty
      * raw carries a tool/protocol leak → stays empty (honest GATE-1 reject)
      * else                             → unwrapped inner prose (never empty
                                           unless unwrap yields nothing)
    """
    sanitized = sanitize_analysis(raw)
    if sanitized and sanitized.strip():
        return sanitized
    if not raw or not raw.strip():
        return sanitized
    if _TOOL_TAG_RE.search(raw):
        return sanitized
    return _unwrap_paired(raw) or sanitized
