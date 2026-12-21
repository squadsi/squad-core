"""v2/plan_verifiability.py — is the PLAN falsifiable? (SHADOW slice 1)

Root cause (2026-10-07, Example outage): Squad plans → executes → and only at the END
says "couldn't verify", because acceptance criteria are customer PROSE never bound to a
falsifiable check, and verification is a post-hoc probe. So `completed_unverified` is the
DEFAULT outcome for any change whose proof needs more than a compile. The founder's
question — "based on WHAT did it build the plan?" — has a sharp answer: on nothing
falsifiable.

This is the FIRST, SHADOW slice of the fix: a PURE classifier that grades a spec's
acceptance criteria by how falsifiably each can be verified, plus a PURE admission verdict
(would this plan be REJECTED for being unverifiable?). It is SHADOW-only + dark behind
`plan-verifiability` (off | shadow | apply, default off): it MEASURES the gap (what %
of specs ship prose-only criteria) and lays the classifier the later admission gate will
enforce. It changes NO behaviour — ``record_shadow`` only logs, never blocks, never raises.
The ``apply`` enforcement (reject an unverifiable plan into PLAN_REPAIR, run the RED
baseline at plan time) is a LATER slice; this module must be proven on shadow logs first.

Tiers (built on the existing pure ``feature_acceptance.classify_criterion``):
  FALSIFIABLE (test)       — names a concrete test / status code / assertion → runnable.
  WEAK        (code_shape) — names a code artifact → only a deterministic grep (structural,
                             not behavioural) — better than prose, not a behaviour proof.
  NONE        (semantic)   — customer prose → no machine check at all (the trap).
"""
from __future__ import annotations

import logging

_log = logging.getLogger("squadcode.plan_verifiability")

FALSIFIABLE = "falsifiable"
WEAK = "weak"
NONE = "none"

# feature_acceptance.classify_criterion → our verifiability tier.
_TIER_MAP = {"test": FALSIFIABLE, "code_shape": WEAK, "semantic": NONE}
_ORDER = {NONE: 0, WEAK: 1, FALSIFIABLE: 2}

# risk → the minimum tier EVERY criterion must meet to admit the plan. High-blast-radius
# work must carry a runnable check; low-risk work may lean on a structural (shape) check.
_RISK_FLOOR = {"critical": FALSIFIABLE, "high": FALSIFIABLE, "medium": WEAK, "low": WEAK}


def _criterion_text(entry) -> str:
    """PURE. The criterion string from a legacy string OR a {criterion: ...} dict. Total:
    a pathological value whose __str__/__bool__ raises yields '' (never propagates)."""
    try:
        if isinstance(entry, str):
            return entry.strip()
        if isinstance(entry, dict):
            return str(entry.get("criterion") or "").strip()
    except Exception as e:  # noqa: BLE001 — unreadable criterion → empty (→ NONE), never raise
        _log.debug("plan_verifiability: unreadable criterion: %r", e)
        return ""
    return ""


def classify(entry) -> str:
    """PURE. The verifiability tier of ONE acceptance criterion (str or dict). Empty /
    unparseable → NONE (fail-safe: a criterion we can't read is unverifiable). Never raises."""
    txt = _criterion_text(entry)
    if not txt:
        return NONE
    try:
        from v2.feature_acceptance import classify_criterion  # noqa: PLC0415 (lazy, pure)
        # hardened=True: the gate's OWN tighter+Arabic-aware tiering, isolated
        # from the live acceptance gate (which reads the legacy default).
        return _TIER_MAP.get(classify_criterion(txt, hardened=True), NONE)
    except Exception as e:  # noqa: BLE001 — unknown → NONE (safe direction), never raise
        _log.debug("plan_verifiability: classify failed: %r", e)
        return NONE


def verifiability_report(acceptance_criteria) -> dict:
    """PURE. Grade a spec's criteria → ``{total, falsifiable, weak, none, tiers[],
    has_prose_only, all_falsifiable, has_no_criteria}``. Never raises."""
    crits = acceptance_criteria if isinstance(acceptance_criteria, list) else []
    tiers = [classify(c) for c in crits if _criterion_text(c)]
    total = len(tiers)
    return {
        "total": total,
        "falsifiable": tiers.count(FALSIFIABLE),
        "weak": tiers.count(WEAK),
        "none": tiers.count(NONE),
        "tiers": tiers,
        "has_prose_only": tiers.count(NONE) > 0,   # ≥1 criterion has NO machine check
        "all_falsifiable": total > 0 and tiers.count(FALSIFIABLE) == total,
        "has_no_criteria": total == 0,
    }


def admission_verdict(report: dict, *, risk: str = "high") -> dict:
    """PURE. Would this plan be ADMITTED under the (future) verifiability gate, or REJECTED
    for being unverifiable? → ``{admit, reason, floor}``. A spec with NO criteria, or ANY
    criterion below the risk floor, is rejected. SHADOW computes this; it does NOT enforce.
    Never raises."""
    r = report if isinstance(report, dict) else {}
    floor = _RISK_FLOOR.get(str(risk or "high").strip().lower(), FALSIFIABLE)
    if r.get("has_no_criteria"):
        return {"admit": False, "reason": "no acceptance criteria", "floor": floor}
    worst = min((_ORDER.get(t, 0) for t in (r.get("tiers") or [])), default=0)
    if worst < _ORDER[floor]:
        return {"admit": False,
                "reason": f"a criterion is below the '{floor}' floor (prose-only / weak)",
                "floor": floor}
    return {"admit": True, "reason": f"every criterion meets the '{floor}' floor",
            "floor": floor}


def gate_decision(acceptance_criteria, *, risk: str = "high",
                  mode_fn=lambda: "shadow") -> dict:
    """PURE. The ENFORCEMENT decision for the plan-verifiability gate (slice 2).

    Returns ``{block: bool, reason: str, mode: str}``. ``block`` is True ONLY when
    ALL of:
      1. ``mode_fn() == 'apply'`` — DARK by default: with the flag off/shadow
         (the default) this ALWAYS returns ``block=False`` → zero behaviour change.
      2. ``admission_verdict`` says NOT admit — i.e. a criterion is below the
         risk floor (prose-only / weak for high-risk), or there are zero criteria.

    FAIL-OPEN: any error while reading the mode or classifying → ``block=False``
    (never worse than today). The caller routes a blocked plan into the SAME
    PLAN_REPAIR path it already uses for a plan that cites non-existent files.

    ``mode_fn`` is injectable for tests; defaults to the live env-backed ``mode``."""
    try:
        m = mode_fn()
    except Exception as e:  # noqa: BLE001 — unreadable mode → fail-open (never block)
        _log.debug("plan_verifiability: gate mode read failed: %r", e)
        return {"block": False, "reason": "mode unreadable (fail-open)", "mode": "off"}
    if m != "apply":
        # DARK: off/shadow never block — the gate is inert until explicitly flipped.
        return {"block": False, "reason": f"gate not enforcing (mode={m})", "mode": m}
    try:
        report = verifiability_report(acceptance_criteria)
        verdict = admission_verdict(report, risk=risk)
        if verdict.get("admit"):
            return {"block": False, "reason": verdict.get("reason", "admitted"),
                    "mode": m}
        return {"block": True,
                "reason": "plan is unverifiable: " + str(verdict.get("reason", "")),
                "mode": m}
    except Exception as e:  # noqa: BLE001 — classification error → fail-open, NEVER block
        _log.debug("plan_verifiability: gate_decision failed, fail-open: %r", e)
        return {"block": False, "reason": "classification error (fail-open)", "mode": m}


def gate_plan_machine(plan_machine) -> dict | None:
    """PURE + fail-open. The PLAN-GATE seam helper: given the planner's
    ``machine_plan`` dict, decide whether to BLOCK this plan as unverifiable.

    Returns None to PROCEED (the DARK default — off/shadow, or an admitted
    plan), or ``{error_code, error, response, reason}`` when the plan is blocked
    (apply-mode only). The caller builds its runner result from these fields and
    routes the plan into the SAME PLAN_REPAIR path it uses for a plan that cites
    non-existent files. Any error → None (proceed) — never worse than today."""
    try:
        if not isinstance(plan_machine, dict):
            return None
        decision = gate_decision(
            plan_machine.get("acceptance_criteria"),
            risk=str(plan_machine.get("risk_level") or "high"),
        )
        if not decision.get("block"):
            return None
        reason = str(decision.get("reason") or "unverifiable plan")
        return {
            "error_code": "PLAN_VERIFIABILITY_FAILED",
            "error": f"PLAN_VERIFIABILITY_FAILED: {reason}",
            "reason": reason,
            "response": (
                "❌ Plan cannot be verified — its acceptance criteria are prose "
                "with no falsifiable check (status code / assertion / named code "
                "artifact), so shipping it would be 'completed but unproven'. This "
                "run is being failed so the plan can be regenerated with "
                f"verifiable acceptance criteria.\n\nReason: {reason}"
            ),
        }
    except Exception as e:  # noqa: BLE001 — gate bug must NEVER block execution
        _log.debug("plan_verifiability: gate_plan_machine failed, fail-open: %r", e)
        return None


def record_shadow(acceptance_criteria, *, spec_id: str = "", crit_key: str = "",
                  request_type: str = "", risk: str = "high") -> dict | None:
    """Impure, best-effort, DARK. Log the verifiability measurement for a spec's criteria,
    so we can MEASURE how many specs ship prose-only criteria before gating. No-op when the
    flag is off; NEVER raises; NEVER blocks. Returns the report (for a caller/test) or None.

    ``crit_key`` is a stable per-criteria-set key the caller supplies (the seam fires from
    retry/checkpoint sites with no spec id), so duplicate re-validations of the SAME spec
    collapse to one row and draft-vs-final rates stay computable."""
    try:
        report = verifiability_report(acceptance_criteria)
        verdict = admission_verdict(report, risk=risk)
        _log.info(
            "plan_verifiability_shadow spec=%s crit_key=%s request_type=%s total=%d "
            "falsifiable=%d weak=%d none=%d would_admit=%s reason=%s",
            str(spec_id)[:16], str(crit_key)[:16], str(request_type)[:40], report["total"],
            report["falsifiable"], report["weak"], report["none"],
            verdict["admit"], verdict["reason"])
        return report
    except Exception as e:  # noqa: BLE001 — shadow telemetry must never touch the pipeline
        _log.debug("plan_verifiability: shadow record failed: %r", e)
        return None
