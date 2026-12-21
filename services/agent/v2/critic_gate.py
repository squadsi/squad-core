"""v2/critic_gate.py — the INDEPENDENT CRITIC (plan↔verify closure). S1: shadow.

Today a spec is `completed` when the executor SAYS so; the red→green probe that
should PROVE the fix usually runs inconclusive (no RED baseline / green→green /
couldn't run) — so `completed` routinely means `completed_unverified` in disguise.
The critic is an INDEPENDENT reader of the proof: it demands a real RED→GREEN
(the focused test FAILED before the change and PASSES after) before it will call a
spec PROVEN. A weak positive (the new test passes but no RED baseline was ever
established) is NOT proof to the critic.

S1 (this) is a PURE, deterministic reader over the proof evidence the pipeline
already captured (`spec.analysis.redgreen`) + a shadow MEASUREMENT of how often a
`completed` spec carries no proof. No LLM, no blocking, zero cost. It reuses the
one trust model (`behavioral_redgreen.classify_redgreen` / `proof_tier`) so the
critic and the probe can never drift. (S2 adds the adversarial LLM panel that
re-judges with fresh eyes; S3 binds — downgrade an unproven `completed` to
`completed_unverified`; S4 proposes the missing discriminating test.)

off | shadow (default) | on.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger
from v2.behavioral_redgreen import (
    CONTRADICTORY,
    PROVEN,
    UNVERIFIED,
    classify_redgreen,
    proof_tier,
)

_log = get_logger("squadcode.critic_gate")

CONFIRMED_V = "confirmed"
REFUTED_V = "refuted"
UNVERIFIED_V = "unverified"
_CLEAN_COMPLETED = "completed"


# ── Pure proof reading (unit-tested) ──────────────────────────────────────
def _todo_tier(row: Any) -> str:
    """The proof tier for ONE todo's stored redgreen row. Recomputes from the
    ground-truth old/new_passed via the shared trust model; falls back to the
    stored tier only when there was no run on either side. Pure."""
    if not isinstance(row, dict):
        return UNVERIFIED
    old, new = row.get("old_passed"), row.get("new_passed")
    if old is None and new is None:
        # no run data — trust the stored tier if present, else unverified
        return str(row.get("proof_tier") or UNVERIFIED)
    return proof_tier(classify_redgreen(old, new), old, new)


def critic_verdict(redgreen: Optional[Any]) -> dict:
    """PURE. Read the per-todo proof evidence → a spec-level critic verdict.
      confirmed  — ≥1 todo PROVEN by a real RED→GREEN,
      refuted    — any todo CONTRADICTORY (a change BROKE asserted behaviour),
      unverified — no proof (inconclusive / weak-positive / skipped).
    A `refuted` beats a `confirmed` (a broken behaviour is the louder signal)."""
    if isinstance(redgreen, dict):
        rows = list(redgreen.values())
    elif isinstance(redgreen, (list, tuple)):
        rows = list(redgreen)
    else:
        rows = []
    tiers = [_todo_tier(r) for r in rows]
    proven = sum(1 for t in tiers if t == PROVEN)
    contradictory = sum(1 for t in tiers if t == CONTRADICTORY)
    if contradictory:
        verdict = REFUTED_V
    elif proven:
        verdict = CONFIRMED_V
    else:
        verdict = UNVERIFIED_V
    return {
        "verdict": verdict,
        "n_todos": len(tiers),
        "proven": proven,
        "contradictory": contradictory,
        "unproven": sum(1 for t in tiers if t != PROVEN),
    }


def divergence(state: Optional[str], critic: Optional[dict]) -> str:
    """PURE. How the critic's verdict relates to the pipeline's terminal state —
    the S1 shadow signal. `completed_unproven` is THE gap we're measuring."""
    v = (critic or {}).get("verdict")
    st = (state or "").strip().lower()
    if v == REFUTED_V:
        return "refuted"
    if st == _CLEAN_COMPLETED:
        return "completed_proven" if v == CONFIRMED_V else "completed_unproven"
    if st == "completed_unverified":
        return "already_flagged_unverified"
    return "not_clean"


def _analysis_of(spec: dict) -> dict:
    a = spec.get("analysis") or {}
    if isinstance(a, str):
        import json
        try:
            a = json.loads(a)
        except (ValueError, TypeError) as e:
            _log.debug("critic_gate.analysis_parse_failed", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


def spec_critic(spec: dict) -> dict:
    """PURE. One spec ({state, analysis}) → {verdict, divergence, detail}."""
    c = critic_verdict(_analysis_of(spec).get("redgreen"))
    return {"spec_id": spec.get("id"), "state": spec.get("state"),
            "critic": c, "divergence": divergence(spec.get("state"), c)}


def shadow_scan(specs: Optional[list]) -> dict:
    """PURE over [{id, state, analysis}] → the shadow report: divergence tally +
    the headline — of the specs the pipeline called `completed`, how many are
    critic-PROVEN vs unproven."""
    tally: dict[str, int] = {}
    completed = proven = 0
    for s in (specs or []):
        if not isinstance(s, dict):
            continue
        r = spec_critic(s)
        tally[r["divergence"]] = tally.get(r["divergence"], 0) + 1
        if (s.get("state") or "").strip().lower() == _CLEAN_COMPLETED:
            completed += 1
            if r["critic"]["verdict"] == CONFIRMED_V:
                proven += 1
    return {
        "mode": "shadow",
        "n_specs": len([s for s in (specs or []) if isinstance(s, dict)]),
        "tally": tally,
        "completed": completed,
        "completed_proven": proven,
        "completed_unproven": completed - proven,
        "proven_rate": round(proven / completed, 3) if completed else None,
    }


# ── S3: the bind (downgrade an unproven clean `completed`) ────────────────
def critic_final_state(current_state: Optional[str], redgreen: Optional[Any],
                       mode: Optional[str] = None) -> dict:
    """PURE. The S3 decision. A still-clean `completed` the critic cannot PROVE
    (verdict != confirmed) is downgraded to `completed_unverified` — but ONLY in
    `on` mode; `shadow`/`off` leave the state byte-for-byte unchanged and merely
    flag `would_downgrade`. NEVER touches partial/failed/no_changes (a more-honest
    state is never laundered up), never upgrades. Mirrors every sibling honest-state
    downgrade in finalize."""
    m = (mode or "shadow" or "").strip().lower()
    c = critic_verdict(redgreen)
    would = (str(current_state or "").strip().lower() == _CLEAN_COMPLETED
             and c["verdict"] != CONFIRMED_V)
    applied = bool(would and m == "on")
    return {
        "new_state": "completed_unverified" if applied else current_state,
        "would_downgrade": would,
        "applied": applied,
        "critic_verdict": c["verdict"],
        "mode": m,
    }


def finalize_decision(*, spec_id: str, current_state: str,
                      get_spec: Optional[Any] = None) -> dict:
    """Load the spec's probe evidence + decide (S3). Best-effort — any failure
    resolves to 'no change' (would_downgrade False). Keeps the finalize call site
    a one-liner."""
    try:
        if get_spec is None:
            from v2.spec import get_spec as get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) if spec_id else None
        redgreen = _analysis_of(spec or {}).get("redgreen")
        return critic_final_state(current_state, redgreen)
    except Exception as e:  # noqa: BLE001
        _log.warning("critic_gate.finalize_decision_failed", error=type(e).__name__)
        return {"new_state": current_state, "would_downgrade": False,
                "applied": False, "critic_verdict": UNVERIFIED_V, "mode": "shadow"}


__all__ = ["critic_verdict", "divergence", "spec_critic",
           "shadow_scan", "critic_final_state", "finalize_decision"]
