"""Plan-completeness (P1.4) — the live PER-SPEC randomized A/B (measure seam).

The plan-completeness block (v2/agents/unified.py) tells the PLANNING stage to
enumerate every edit site in one pass — the lever against the re-plan half of the
planning-round waste (a missing file discovered mid-execution forces a fresh
planning agentic run). A per-tenant flag flip + before/after is a weak
quasi-experiment (task-difficulty drift, tiny N); it can move the re-plan rate
and still hide a completion drop.

This module is the defensible measurement seam — a direct mirror of
convergence_measure:
  * RANDOMIZATION: per-SPEC deterministic arm (sha256 parity on the stable
    session_id, SALTED so this split is INDEPENDENT of the convergence arm —
    otherwise a spec's convergence and completeness arms would be correlated and
    confound each other). The whole spec is consistently ON or OFF.
  * OUTCOME: one `plan_completeness_measure` stage_outcome spine event per
    planning call carries {arm, stage}. Split the re-plan / planning-retry rate
    (from /api/admin/specs/{id}/rounds, joined by session_id) AND completion
    (from the spec state) by arm — so a "fewer re-plans" that is really "hard
    specs failed faster" is visible.
  * TWO MODES:
      - EXPERIMENT: per-spec randomized arm.
        The ONLY mode whose numbers are promotion evidence.
      - ROLLOUT (flag `plan_completeness` on, per-tenant): blanket ON, used after
        the experiment clears the kill-gate. A first safety smoke only.

Every function is best-effort and never raises into the pipeline.
"""
from __future__ import annotations

import hashlib

_TRUTHY = {"1", "true", "on", "yes", "enabled"}

# Salt so P1.4's arm split is independent of convergence_measure's (which keys on
# the raw session_id). Same spec → uncorrelated convergence vs completeness arms.
_ARM_SALT = "|plan_completeness"


def measure_enabled() -> bool:
    """Is the per-spec randomized experiment running? The runtime flag
    `plan_completeness_measure` WINS when set (instant ops start/stop + kill
    switch, no redeploy — /api/ops/flags/set); otherwise falls back to the
    plan-completeness-measure env default. Never raises → treated as off."""
    try:
        from flags import get as _flag_get  # noqa: PLC0415
        raw = _flag_get("plan_completeness_measure", default=None)
        if raw is not None:
            return str(raw).strip().lower() in _TRUTHY
    except Exception:
        pass
    return False


def arm_for_key(key: str) -> str:
    """Deterministic arm: 'on' or 'off'. Stable across a spec's planning
    stages/retries (keyed on the spec's session_id + salt). 'off' for everything
    when the experiment flag is off or the key is empty."""
    if not (measure_enabled() and key):
        return "off"
    h = hashlib.sha256((key + _ARM_SALT).encode("utf-8")).digest()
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
            stage="plan_completeness_measure",
            detail={"arm": arm, "reasoning_stage": stage},
        )
    except Exception as _e:  # noqa: BLE001
        try:
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.plan_completeness_measure").debug(
                "measure event emit failed: %s", _e)
        except Exception:
            pass


def completeness_active(
    *, session_id: str = "", spec_id: str = "", tenant_id: str = "", stage: str = "planning",
) -> bool:
    """Whether the plan-completeness block should be injected for THIS planning
    call.

    EXPERIMENT mode takes precedence: the arm
    is a deterministic per-spec split and one spine event is emitted so the
    re-plan rate AND completion can be compared by arm. Otherwise ROLLOUT mode
    falls back to the per-tenant `plan_completeness` flag. Never raises →
    treated as OFF."""
    if measure_enabled():
        arm = arm_for_key(session_id)
        _emit(arm, session_id=session_id, spec_id=spec_id, tenant_id=tenant_id, stage=stage)
        return arm == "on"
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("plan_completeness", tenant_id=tenant_id or None, default=True)
    except Exception:
        return False
