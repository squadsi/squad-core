"""Convergence discipline — the live PER-SPEC randomized A/B (Phase 1 measure).

The convergence block (v2/agents/unified.py) tells analysis/planning to stop
once the change is verified and to never repeat identical work — the lever
against the measured ~63.5% wasted reasoning rounds. But a per-tenant flag flip
+ before/after waste% is a weak quasi-experiment (task-difficulty drift, tiny N,
different populations) — it can move waste% and still hide a completion-rate
drop, which is the HARD kill-gate.

This module is the defensible measurement seam (mirrors siel_measure):
  * RANDOMIZATION: per-SPEC deterministic arm (sha256 parity on the stable
    session_id) so a spec's analysis AND planning calls are consistently ON or
    OFF and the two arms are comparable within the SAME tenant population.
  * OUTCOME: one `convergence_measure` stage_outcome spine event per reasoning
    call carries {arm, stage}. Split waste% (from /api/admin/specs/{id}/rounds,
    joined by session_id) AND completion (from the spec state) by arm — so a
    "waste dropped" that is really "hard specs failed faster" is visible.
  * TWO MODES:
      - EXPERIMENT: per-spec randomized arm. This is
        the ONLY mode whose numbers are promotion evidence.
      - ROLLOUT (flag `convergence_discipline` on, per-tenant): blanket ON, used
        after the experiment clears the kill-gate. A first safety smoke only.

Every function is best-effort and never raises into the pipeline.
"""
from __future__ import annotations

import hashlib

_TRUTHY = {"1", "true", "on", "yes", "enabled"}


def measure_enabled() -> bool:
    """Is the per-spec randomized experiment running? The runtime flag
    `convergence_measure` WINS when set (instant ops start/stop + kill switch,
    no redeploy — /api/ops/flags/set); otherwise falls back to the
    convergence-measure env default. Never raises → treated as off."""
    try:
        from flags import get as _flag_get  # noqa: PLC0415
        raw = _flag_get("convergence_measure", default=None)
        if raw is not None:
            return str(raw).strip().lower() in _TRUTHY
    except Exception:
        pass
    return False


def arm_for_key(key: str) -> str:
    """Deterministic arm: 'on' or 'off'. Stable across a spec's stages/retries
    (keyed on the spec's session_id). 'off' for everything when the experiment
    flag is off or the key is empty."""
    if not (measure_enabled() and key):
        return "off"
    h = hashlib.sha256(key.encode("utf-8")).digest()
    return "on" if (h[0] & 1) else "off"


def _emit(arm: str, *, session_id: str, spec_id: str, tenant_id: str, stage: str) -> None:
    """Best-effort arm-tagged spine event so the A/B is joinable. Never raises."""
    try:
        from observability import pipeline_events as _pe  # noqa: PLC0415
        _pe.record(
            _pe.KIND_STAGE_OUTCOME, ok=True,
            tenant_id=tenant_id or None,
            spec_id=spec_id or None,
            session_id=session_id or None,
            stage="convergence_measure",
            detail={"arm": arm, "reasoning_stage": stage},
        )
    except Exception as _e:  # noqa: BLE001
        try:
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.convergence_measure").debug(
                "measure event emit failed: %s", _e)
        except Exception:
            pass


def convergence_active(
    *, session_id: str = "", spec_id: str = "", tenant_id: str = "", stage: str = "",
) -> bool:
    """Whether the convergence block should be injected for THIS reasoning call.

    EXPERIMENT mode takes precedence: the arm is a
    deterministic per-spec split and one spine event is emitted so waste% AND
    completion can be compared by arm. Otherwise ROLLOUT mode falls back to the
    per-tenant `convergence_discipline` flag. Never raises → treated as OFF."""
    if measure_enabled():
        arm = arm_for_key(session_id)
        _emit(arm, session_id=session_id, spec_id=spec_id, tenant_id=tenant_id, stage=stage)
        return arm == "on"
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("convergence_discipline", tenant_id=tenant_id or None, default=True)
    except Exception:
        return False
