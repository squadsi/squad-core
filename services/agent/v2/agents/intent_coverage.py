"""v2/agents/intent_coverage.py — spec-vs-request INTENT judge.

QUALITY_PLAN v3 · axis 1 (understand the intent correctly). A second, stronger
model reads the customer's ORIGINAL request + the generated spec's todos and
answers: does the spec actually COVER every distinct ask, or did it drop/miss
one? A miss (above the confidence floor) becomes repair feedback → the existing
spec-repair funnel regenerates (block → internal re-do), at the earliest/cheapest
stage. Never returns an error to the customer.

Mirrors the duplicate-detection judge's shape and reuses po_audit's
confidence-floor doctrine: a confident-sounding verdict with weak evidence is
DEGRADED to "no action" — we never trust a model's self-reported confidence, we
gate on it. Pure functions here (prompt build + verdict parse + floor); the LLM
call + funnel wiring live at the call site.
"""
from __future__ import annotations

import json
import re
from typing import Any

# A miss is only actioned at/above this confidence — below it we do NOT
# regenerate (avoid a false re-do storm on the judge's own uncertainty).
COVERAGE_FLOOR = 0.7

_JSON_RE = re.compile(r"\{.*\}", re.S)


def build_coverage_prompt(request: str, todos: list[dict]) -> tuple[str, str]:
    """Return (system, user) for the intent-coverage judge."""
    system = (
        "You are a strict requirements-coverage judge. You receive:\n"
        "1. REQUEST — the customer's original message (their intent).\n"
        "2. TODOS — the development tasks a planner produced for it.\n\n"
        "Decide: does the set of TODOS cover EVERY distinct thing the "
        "REQUEST asks for? List only asks that are GENUINELY MISSING — an "
        "ask with no todo addressing it. Do NOT invent scope the customer "
        "did not request. A design/UX constraint the customer stated (e.g. "
        "'respect the design', 'add the country code') counts as an ask.\n\n"
        "When unsure whether an ask is covered, treat it as COVERED (do not "
        "flag) — a false 'missing' triggers a wasteful re-do. Reserve "
        "'missing' for asks you are confident were dropped.\n\n"
        "ALSO decide: is the REQUEST itself AMBIGUOUS — could a reasonable "
        "person read it two GENUINELY DIFFERENT ways (not just vague wording)? "
        "Only flag ambiguous=true when the two readings would lead to "
        "DIFFERENT work; give the two short readings. When in doubt, "
        "ambiguous=false (a false clarify annoys the customer).\n\n"
        "Output JSON ONLY. First character `{`, last `}`. No preamble. "
        "Schema: {\"covered\": true|false, \"missing\": [\"<ask>\", ...], "
        "\"ambiguous\": true|false, \"readings\": [\"<reading A>\", "
        "\"<reading B>\"], \"confidence\": 0.0-1.0}"
    )
    _lines = []
    for i, t in enumerate(todos or []):
        if isinstance(t, dict):
            d = (t.get("description") or t.get("title") or "").strip()
            if d:
                _lines.append(f"  {i}. {d[:300]}")
    user = (
        "REQUEST:\n" + (request or "").strip()[:2000]
        + "\n\nTODOS:\n" + ("\n".join(_lines) if _lines else "  (none)")
        + "\n\nReturn the JSON verdict."
    )
    return system, user


def parse_coverage_verdict(raw: str) -> dict[str, Any]:
    """Parse the judge's JSON. Returns {covered, missing[], confidence}.
    Fail-soft: unparseable → covered=True (never regenerate on a parse miss)."""
    out = {"covered": True, "missing": [], "ambiguous": False,
           "readings": [], "confidence": 0.0}
    try:
        m = _JSON_RE.search(raw or "")
        if not m:
            return out
        j = json.loads(m.group(0))
        if not isinstance(j, dict):
            return out
        out["confidence"] = float(j.get("confidence") or 0.0)
        missing = [str(x).strip() for x in (j.get("missing") or []) if str(x).strip()]
        out["missing"] = missing[:8]
        out["covered"] = bool(j.get("covered", not missing)) and not missing
        out["ambiguous"] = bool(j.get("ambiguous"))
        out["readings"] = [str(x).strip() for x in (j.get("readings") or []) if str(x).strip()][:3]
    except Exception:
        return {"covered": True, "missing": [], "ambiguous": False,
                "readings": [], "confidence": 0.0}
    return out


def missed_asks(verdict: dict[str, Any]) -> list[str]:
    """Apply the floor: return the missing asks ONLY if the judge is
    confident (>= COVERAGE_FLOOR). Below the floor → [] (no re-do). This is
    the po_audit doctrine — never act on a low-evidence verdict."""
    try:
        if verdict.get("covered"):
            return []
        if float(verdict.get("confidence") or 0.0) < COVERAGE_FLOOR:
            return []
        return list(verdict.get("missing") or [])
    except Exception:
        return []


def is_ambiguous(verdict: dict[str, Any]) -> bool:
    """The request is genuinely ambiguous → clarify. Floored on confidence (same
    po_audit doctrine): a low-confidence 'ambiguous' is ignored (never a false
    clarify-storm). Requires two distinct readings to be actionable."""
    try:
        if not verdict.get("ambiguous"):
            return False
        if float(verdict.get("confidence") or 0.0) < COVERAGE_FLOOR:
            return False
        return len(verdict.get("readings") or []) >= 2
    except Exception:
        return False


def ambiguity_question(verdict: dict[str, Any]) -> str:
    """A short, customer-facing clarify prompt naming the two readings."""
    try:
        r = verdict.get("readings") or []
        if len(r) >= 2 and r[0] != r[1]:
            return (f"Quick check so I build the right thing — did you mean "
                    f"“{r[0]}”, or “{r[1]}”?")
    except Exception:
        pass
    return ("Could you clarify what you'd like exactly? I read it a couple of "
            "ways and want to build the right one.")
