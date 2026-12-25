"""v2/orchestration/weighted_acceptance_scorer.py — a weighted, FALSIFIABLE acceptance score.

The `completed_unverified` root: acceptance criteria are prose that never bind to a
number — a spec reads "done" on vibes. This is the `replica-skill` features.csv→parity.py
pattern ported to Squad: turn the per-criterion signals the pipeline ALREADY has
into one weighted score + an honest verdict.

PURE combiner — zero I/O, zero LLM, stdlib only (unit-tested on py3.9). It does NOT
re-derive anything; the finalize wiring feeds it, per criterion:
  - verdict       — delivery status from v2/coverage_honesty (delivered | partial |
                    dropped | not_planned | unverified)
  - weight        — must | should | could (inferred from the criterion text; a future
                    slice can let spec-gen emit it explicitly)
  - verifiability — falsifiable | weak | none from v2/plan_verifiability.classify
                    (so "delivered" can be split into provably-done vs can't-prove)

It emits a weighted score (Σ weight·delivery_fraction / Σ weight), the must-criteria
tally, how many delivered criteria are actually PROVABLE, a tier, and a CONSERVATIVE,
threshold-free recommendation: `downgrade_partial` ONLY when a MUST criterion is
`dropped` (mapped todos existed but none completed — the gap honest_completion misses)
— a hard honesty rule (a must not delivered is not a clean completion), never a tuned
cutoff, so it is safe to act on without calibration and composes with the existing
honest_completion + critic gates. Never raises.
"""
from __future__ import annotations

import re

WEIGHTS = {"must": 3, "should": 2, "could": 1}

# delivery verdict → fraction of the criterion considered met. `unverified` (a pre-Z1
# spec with no structured map) and any unknown verdict are UNSCORABLE → excluded from
# both numerator and denominator (we never invent a score we can't ground).
_DELIVERY_FRAC = {"delivered": 1.0, "partial": 0.5, "dropped": 0.0, "not_planned": 0.0}
# Only `dropped` (covering todos existed but none completed) triggers the scorer's
# downgrade — it's the gap honest_completion MISSES. `not_planned` (no todo ever
# covered it) is honest_completion's own domain (it sets `failed`, and deliberately
# SUPPRESSES the fabricated-all-empty-map #585 class); the scorer must NOT re-act on
# not_planned or it re-downgrades fully-shipped specs. not_planned still lowers the
# score (frac 0.0), it just never forces the partial downgrade.
_MUST_UNDELIVERED = {"dropped"}

# weight inference from the criterion text (EN + AR). Default `must`: most acceptance
# criteria are load-bearing, and defaulting high is the conservative choice (it makes
# the score HARDER to pass, never laundering a gap).
_COULD = re.compile(r"\b(optional(?:ly)?|could|nice[- ]to[- ]have|if time|stretch)\b|اختيار|لو في وقت", re.I)
_SHOULD = re.compile(r"\b(should|preferably|ideally|recommended)\b|يُفضّل|يفضل|ينبغي|الأفضل", re.I)


def infer_weight(text) -> str:
    """must | should | could from the criterion phrasing. Pure. Default `must`."""
    t = str(text or "")
    if _COULD.search(t):
        return "could"
    if _SHOULD.search(t):
        return "should"
    return "must"


def _frac(verdict) -> float:
    return _DELIVERY_FRAC.get(str(verdict or "").strip().lower(), -1.0)


def score_acceptance_matrix(items) -> dict:
    """Score a weighted acceptance matrix. `items`: list of dicts with keys `criterion`,
    `verdict`, and optional `weight` / `verifiability` (weight inferred from the text
    when absent). Pure; never raises on malformed input.

    Returns: {total, delivered, weighted_score, weighted_pct, must_total, must_delivered,
    must_missing, provable_delivered, unprovable_delivered, verified, unverifiable, tier,
    recommendation}. `unverifiable` = delivered criteria with NO machine check (e.g. CI/CD
    behaviour only provable by running the pipeline); `verified` = delivered minus those.
    They are NOT unmet — the customer line reports them separately."""
    rows = [r for r in (items or []) if isinstance(r, dict)]
    num = den = 0.0
    total = delivered = provable = unprovable = 0
    must_total = must_delivered = 0
    must_missing: list = []
    for r in rows:
        verdict = str(r.get("verdict") or "").strip().lower()
        frac = _frac(verdict)
        if frac < 0:                       # unverified / unknown → unscorable
            continue
        weight = str(r.get("weight") or "").strip().lower() or infer_weight(r.get("criterion"))
        w = WEIGHTS.get(weight, 3)
        verif = str(r.get("verifiability") or "").strip().lower()
        total += 1
        den += w
        if frac >= 1.0:
            delivered += 1
            if verif == "falsifiable":
                provable += 1
            elif verif == "none":
                unprovable += 1
        # Success gate (2026-10-29, spec_07cc82d8: 1/6 verified + 5 'unverifiable'
        # scored 100% → admit): a criterion nothing can check earns NO credit in
        # the weighted score — 'delivered but unverifiable' is not 'met'.
        if not (frac >= 1.0 and verif == "none"):
            num += w * frac
        if weight == "must":
            must_total += 1
            if frac >= 1.0:
                must_delivered += 1
            elif verdict in _MUST_UNDELIVERED:
                must_missing.append({"criterion": str(r.get("criterion") or "")[:200],
                                     "verdict": verdict})
    score = (num / den) if den > 0 else 0.0
    # CONSERVATIVE, threshold-free: a MUST criterion DROPPED (mapped todos existed, none
    # completed) means this is not a clean completion — recommend partial. Everything
    # else is `admit` (the score is informational; we never downgrade on a fuzzy cutoff,
    # and `not_planned` is left to honest_completion — see _MUST_UNDELIVERED).
    # Unverifiable criteria never count toward `admit` (success gate 2026-10-29):
    # with ≥1 delivered-but-unverifiable criterion the spec is at best
    # `completed_unverified` (recommendation "unverified").
    if must_missing:
        recommendation = "downgrade_partial"
    elif unprovable:
        recommendation = "unverified"
    else:
        recommendation = "admit"
    if not must_missing and score >= 0.95:
        tier = "complete"
    elif score >= 0.70:
        tier = "substantial"
    elif score >= 0.30:
        tier = "partial"
    else:
        tier = "minimal"
    return {
        "total": total, "delivered": delivered,
        "weighted_score": round(score, 4), "weighted_pct": int(round(score * 100)),
        "must_total": must_total, "must_delivered": must_delivered,
        "must_missing": must_missing[:5],
        "provable_delivered": provable, "unprovable_delivered": unprovable,
        "verified": delivered - unprovable, "unverifiable": unprovable,
        "tier": tier, "recommendation": recommendation,
    }


def customer_line(score: dict, language: str = "ar", proof=None) -> str:
    """One honest, quantified line for the customer — replaces the prose 'done'. Pure.
    Returns '' when there's nothing scorable (so the caller can skip it).

    `proof` (Slice 2): the spec-level red→green verdict from critic_gate.critic_verdict
    ({proven, contradictory, ...}) — surfaces ACTUAL proof (ran + passed), stronger than
    the criterion being merely machine-CHECKABLE. A `contradictory` (a change that BROKE
    an asserted behaviour) is a loud ⚠️ worth showing even on a 'completed' spec."""
    if not isinstance(score, dict) or not score.get("total"):
        return ""
    d, t = score.get("delivered", 0), score.get("total", 0)
    pct = score.get("weighted_pct", 0)
    miss = score.get("must_missing") or []
    proof = proof if isinstance(proof, dict) else {}
    proven, contra = proof.get("proven", 0), proof.get("contradictory", 0)
    # Delivered criteria with no machine check (CI/CD, deploy, "works in prod") can
    # only be proven by running it: say so instead of folding them into "met" or
    # "unmet". The weighted % is omitted then — it would read as proven.
    unv = int(score.get("unverifiable") or 0)
    if unv:
        ver = max(int(score.get("verified", d - unv) or 0), 0)
        if language == "ar":   # one register (was «تم التحقق من» next to «ما فينا»)
            done = "انتأكّد من" if __import__("v2.owner_gate", fromlist=["_"]).register_on() else "تم التحقق من"
            line = f"📋 معايير القبول: {done} {ver}/{t}، و{unv} ما بينفع يتحقّق منها إلا بعد التشغيل"
        else:
            line = f"📋 Acceptance criteria: {ver}/{t} verified; {unv} can only be verified once it runs"
        return _tail(line, language, proven, contra, miss)
    if language == "ar":
        return _tail(f"📋 معايير القبول: {d}/{t} مستوفاة (موزونة {pct}%)", language, proven, contra, miss)
    return _tail(f"📋 Acceptance criteria: {d}/{t} met (weighted {pct}%)", language, proven, contra, miss)


def _tail(line: str, language: str, proven, contra, miss) -> str:
    """Proof / contradiction / missing-must suffixes shared by customer_line."""
    if language == "ar":
        line += f"، {proven} مُثبَتة red→green." if proven else "."
        if contra:
            line += f"\n⚠️ {contra} سلوك مؤكَّد انكسر (green→red)."
        if miss:
            line += f"\n⚠️ معيار أساسي غير مكتمل: {miss[0].get('criterion', '')[:120]}"
        return line
    line += f", {proven} proven red→green." if proven else "."
    if contra:
        line += f"\n⚠️ {contra} asserted behaviour(s) broke (green→red)."
    if miss:
        line += f"\n⚠️ A must-have criterion is not complete: {miss[0].get('criterion', '')[:120]}"
    return line


__all__ = ["WEIGHTS", "infer_weight", "score_acceptance_matrix", "customer_line"]
