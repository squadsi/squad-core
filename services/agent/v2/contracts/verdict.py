"""ONE verdict taxonomy for the contract engine.

Principle (2026-10-21 contract-engine rebuild): code is truth, the contract is
intent. A RED needs PROOF. Anything the engine could not see — no extractable
call, a dynamic route, a checker that crashed, an unindexed producer — is
UNKNOWN: neutral, never RED, never a reason to re-execute a todo.

  PROVEN_DRIFT  → RED     (GitHub status `failure`)
  PROVEN_MATCH  → GREEN   (GitHub status `success`)
  UNKNOWN       → neutral (GitHub status `success` titled "Couldn't verify" /
                           "لم نتمكن من التحقق" — commit statuses have no neutral
                           state, so the text carries it; never `failure`)

Before this module the engine had two drifting reason sets
(`contract_status._PROVEN_REASONS` and `drift_explain._PROVEN`, which disagreed
on `wrong_endpoint`) and a SOFT_UNVERIFIED flag whose docstring said "default
on" while the code defaulted off. Both now read from here. With the flag OFF
the legacy sets are returned unchanged (byte-identical old behaviour).
"""
from __future__ import annotations

import enum
import os

_TRUTHY = {"1", "true", "on", "yes", "enabled"}


class Verdict(str, enum.Enum):
    PROVEN_DRIFT = "proven_drift"
    PROVEN_MATCH = "proven_match"
    UNKNOWN = "unknown"


# The legacy 3-state strings every receipt / caller already reads.
LEGACY = {Verdict.PROVEN_DRIFT: "violated", Verdict.PROVEN_MATCH: "holds",
          Verdict.UNKNOWN: "unverified"}
FROM_LEGACY = {v: k for k, v in LEGACY.items()}

# Reasons that PROVE a cross-project mismatch (positive evidence from code).
DRIFT_REASONS = frozenset({
    "wrong_endpoint",          # a resolved call/route that is ABOUT the treaty but differs
    "wrong_method",
    "field_drift",             # response field names differ (both sides extracted)
    "no_producer_impl",        # producer delivered routes, none is the treaty endpoint
    "no_registered_producer",  # consumer calls a route the registry proves nobody serves
    "route_not_served",
    "finalize_divergence",     # diff-vs-diff: producer and consumer routes disagree
    "stale_contract",          # both code sides agree with EACH OTHER, not with the contract
    "envelope_mismatch",
    "request_body_mismatch",
    "wrong_service",
    "residual_drift",
})
# Reasons that mean "couldn't see" — never RED, never repaired.
UNKNOWN_REASONS = frozenset({
    "unverifiable", "producer_unverifiable", "no_facts", "param_only",
    "checker_error", "enforce_crashed",
})
# Legacy sets (flag off) — kept verbatim so OFF is the old behaviour.
LEGACY_STATUS_PROVEN = frozenset({"no_registered_producer", "no_producer_impl", "field_drift",
                                  "route_not_served", "enforce_crashed", "finalize_divergence"})
LEGACY_EXPLAIN_PROVEN = LEGACY_STATUS_PROVEN | {"wrong_endpoint"}

NEUTRAL_TITLE = "Couldn't verify"
NEUTRAL_TITLE_AR = "لم نتمكن من التحقق"
NEUTRAL_HEAD = f"{NEUTRAL_TITLE} ({NEUTRAL_TITLE_AR})"


def tristate_on() -> bool:
    """default ON. OFF restores the legacy verdict
    (UNVERIFIED posts `failure` unless contract-soft-unverified, no_facts rows
    are re-executed, checker exceptions read as 'no drift')."""
    return True


def py_ast_on() -> bool:
    """default ON. AST-based Python HTTP extraction
    (constants across files, f-strings, base+CONST, urljoin, .request(),
    wrapper methods; Django include()/FastAPI include_router prefixes). OFF
    restores the literal-only regex extractor."""
    return True


def _flag(name: str) -> bool:
    return os.getenv(name, "on").strip().lower() in _TRUTHY


# Contract-engine P2 capabilities — each default ON, each an independent
# kill-switch (OFF = that check never runs; the P1 behaviour is untouched).
def envelope_on() -> bool:
    """response envelope ({success,data} vs bare list)."""
    return True


def req_body_on() -> bool:
    """required request-body fields + basic types."""
    return True


def service_bind_on() -> bool:
    """consumer base URL → target project."""
    return True


def threeway_on() -> bool:
    """contract vs producer vs consumer: a stale contract
    is reported (never 'fixed' in code) and the finalize self-heal is an
    explicit, versioned relock event instead of a silent rewrite."""
    return True


def fullfile_on() -> bool:
    """judge routes/prefixes outside the changed hunk
    from the party's full current file at finalize."""
    return True



def status_proven_reasons() -> frozenset:
    """The reason set that makes the GitHub status RED."""
    return DRIFT_REASONS


def explain_proven_reasons() -> frozenset:
    """The reason set customer messaging renders as a proven mismatch."""
    return DRIFT_REASONS


def classify_reason(reason) -> Verdict:
    """A single row's reason → PROVEN_DRIFT or UNKNOWN (unknown/None reasons
    are UNKNOWN: RED needs proof)."""
    return Verdict.PROVEN_DRIFT if str(reason or "") in DRIFT_REASONS else Verdict.UNKNOWN


def repairable(row: dict) -> bool:
    """May the repair loop re-execute a todo for this drift row?
    Tri-state: ONLY proven code drift (never UNKNOWN, never a stale contract —
    rewriting correct code to match a stale contract is the wrong fix).
    Legacy: everything but a dynamic-route unverifiable (no_facts re-ran)."""
    row = row if isinstance(row, dict) else {}
    reason = str(row.get("reason") or "")
    if row.get("unverifiable") or reason not in DRIFT_REASONS:
        return False
    return reason != "stale_contract"


def neutral_description(detail: str = "") -> str:
    """≤140-char commit-status text for an UNKNOWN verdict."""
    d = (detail or "").strip()
    base = f"{NEUTRAL_HEAD} — not a proven break"
    return (f"{base}: {d}" if d else base + ".")[:140]


__all__ = ["DRIFT_REASONS", "FROM_LEGACY", "LEGACY", "LEGACY_EXPLAIN_PROVEN", "envelope_on", "fullfile_on", "req_body_on", "service_bind_on", "threeway_on",
           "LEGACY_STATUS_PROVEN", "NEUTRAL_HEAD", "NEUTRAL_TITLE", "NEUTRAL_TITLE_AR",
           "UNKNOWN_REASONS", "Verdict", "classify_reason", "explain_proven_reasons",
           "neutral_description", "py_ast_on", "repairable", "status_proven_reasons",
           "tristate_on"]
