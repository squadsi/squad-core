"""v2/orchestration/siel_hooks.py — SIEL Week-1 passive telemetry hooks.

Observation-only capture of pipeline events the Self-Improving Escalation Loop
learns from (SELF_IMPROVING_LOOP_PLAN §5 Week-1). Kept OUT of the
spec_pipeline_v2 god-module so the hot orchestrator carries only a one-line call
site, and so the swallow-path logs (satisfying the silent-except ratchet).

Contract:
  * observation-ONLY — changes no control flow;
  * flag-gated + write-only via observability.contrastive_oracle
;
  * NEVER raises into the pipeline — the one broad guard LOGS the swallowed
    error at debug (never a bare pass).
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.siel_hooks")


def record_escalation(
    session: dict,
    spec: dict,
    todo: dict,
    idx: int,
    attempt: int,
    prev_result: Optional[dict],
    success_result: dict,
) -> None:
    """A cheaper Model A attempt FAILED and the cross-model escalation to a
    stronger Model B (a higher retry rung) then SUCCEEDED — capture the
    {A, fail_reason, B} contrastive pair into the P0 substrate.

    The ladder is N-model (4 per stage), not a binary A→B: model ids are derived
    from the execution stage chain by retry rung (attempt N ran at rung N-1; see
    spec_pipeline_v2's _retry_priority_var wiring). ``a_model``/``b_model`` hold
    the immediate failed→passed pair; ``provenance.failed_models`` holds EVERY
    cheaper model that failed the shape first. Only genuine escalations
    (attempt > 1) with the flag on record anything.
    """
    try:
        from observability import contrastive_oracle as co  # noqa: PLC0415

        if attempt <= 1 or not co.enabled():
            return

        from v2.stage_models import get_stage_models  # noqa: PLC0415

        chain = get_stage_models("execution") or []

        def _model_at(rung: int) -> Optional[str]:
            if not chain:
                return None
            return chain[rung][0] if 0 <= rung < len(chain) else chain[-1][0]

        def _clip(v) -> Optional[str]:
            return str(v)[:2000] if v else None

        # The ladder is N-model, not binary: attempt N ran at rung N-1, so
        # every cheaper rung 0..N-2 was tried and FAILED first. Capture the
        # whole failed set (not just the immediate predecessor) — with 4 models
        # per stage a spec can walk 3 failures before a pass.
        rung_b = attempt - 1                          # the successful attempt's rung
        failed_rungs = list(range(rung_b))            # every cheaper rung that failed
        failed_models = [_model_at(r) for r in failed_rungs]
        rung_a = failed_rungs[-1] if failed_rungs else 0  # immediate predecessor
        prev = prev_result or {}

        co.record_case(
            step="execution",
            case_type=co.CASE_CONTRASTIVE,
            a_model=_model_at(rung_a),
            a_output=_clip(prev.get("summary") or prev.get("error")),
            a_fail_reason=_clip(prev.get("error") or "attempt_failed"),
            b_model=_model_at(rung_b),
            b_output=_clip(success_result.get("summary") or "ok"),
            tier_delta=max(1, rung_b - rung_a),
            input_text=str(
                todo.get("description") or todo.get("title") or todo.get("id") or ""
            ),
            tenant_id=session.get("tenant_id") or None,
            spec_id=spec.get("id") or None,
            session_id=session.get("id") or None,
            provenance={
                "todo_id": todo.get("id"),
                "todo_idx": idx,
                "a_attempt": attempt - 1,
                "b_attempt": attempt,
                "escalation": "cross_model_retry",
                # full N-model ladder, not just the immediate A→B pair:
                "failed_models": failed_models,   # every cheaper model that failed this shape
                "failed_rungs": failed_rungs,
                "passed_rung": rung_b,
                "chain_len": len(chain),          # models available for this stage (e.g. 4)
            },
        )
    except Exception as exc:  # telemetry must never break the pipeline
        _log.debug(
            "siel.escalation_log_failed",
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
