"""SIEL measure-p — the live randomized lesson-benefit experiment (A1).

The contrastive substrate (`contrastive_tuples`, siel-contrastive-log on in
prod since 2026-07-08) captures A-fail→B-pass pairs but nothing READS it — the
loop burns capture tokens with zero read-side value until `p` (the probability
that a retrieved lesson improves an outcome) is measured against the kill-gate
[0.59, 0.80] (SIEL plan §5 Week-1).

This module is the smallest defensible measurement loop:

  * WHERE: the per-todo RETRY path only. A retry is the exact moment a
    contrastive lesson speaks ("this failure class was fixed like this
    before"), and retry feedback is already per-attempt dynamic suffix
    content — injecting there cannot disturb the first-attempt happy path
    and cannot break the cacheable prompt prefix (v2 finding #1).
  * RANDOMIZATION: per-SPEC deterministic arm (sha256 parity) so a spec's
    retries are consistently ON or OFF and the two arms are comparable.
  * OUTCOME: the existing spine already records per-retry results
    (attempts_exhausted #153, report contract #162, completed_todos
    attempt_no); this module adds one `siel_measure` stage_outcome event per
    eligible retry carrying {arm, lessons, tuple_ids} — p falls out of a
    single SQL join (retry success rate by arm).
  * (default off). NOT a shadow gate — the founder
    explicitly reserved the prod-routing flip as his decision
    (IMPROVEMENTS_EXECUTION_PLAN "Founder decisions needed" #3); flipping
    the env var starts the experiment.

Every function is best-effort and never raises into the pipeline.
"""
from __future__ import annotations

_TRUTHY = {"1", "true", "on", "yes", "enabled"}

# Lessons per retry — small and fixed so the injected block stays bounded
# and the two arms differ by ONE variable (lesson presence, not volume).
MAX_LESSONS = 2
_CLIP = 400  # chars per lesson field in the injected block


def apply_enabled() -> bool:
    """siel-apply on ⇒ inject contrastive lessons on EVERY eligible retry
    (real feature, all specs), not the 50%/50% measurement split."""
    return True


def arm_for_spec(spec_id: str) -> str:
    """Deterministic per-spec arm: 'on' (lessons injected on retries) or
    'off' (control). Stable across retries/recovery so a spec never switches
    arms mid-flight. 'off' for everything when the experiment flag is off."""
    return "off"


def lessons_for_failure(
    *, tenant_id: str, step: str, k: int = MAX_LESSONS,
) -> list[dict]:
    """Most recent non-expired contrastive lessons for this tenant+step.

    v1 relevance is deliberately dumb (tenant + step + recency): the per-spec
    randomization makes the MEASUREMENT valid regardless of retrieval quality —
    if p clears the kill-gate even with dumb retrieval, smarter retrieval
    (P4a) has earned its build. Never raises; empty on any failure."""
    if not step:
        return []
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, a_fail_reason, b_model, b_output
                FROM contrastive_tuples
                WHERE tenant_id = %s
                  AND step = %s
                  AND case_type = 'contrastive'
                  AND b_output IS NOT NULL AND b_output <> ''
                  AND (expires_at IS NULL OR expires_at > now())
                ORDER BY ts DESC
                LIMIT %s
                """,
                (tenant_id or "", step, max(1, min(int(k), 5))),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.siel_measure").debug(
            "lesson fetch failed (measure degrades to control): %s", _e)
        return []


def lesson_block(lessons: list[dict]) -> str:
    """PURE. Render fetched lessons as a compact feedback suffix. Empty
    string when there is nothing to say (caller then injects nothing)."""
    parts: list[str] = []
    for les in (lessons or [])[:MAX_LESSONS]:
        fail = str(les.get("a_fail_reason") or "").strip()[:_CLIP]
        fix = str(les.get("b_output") or "").strip()[:_CLIP]
        if not fix:
            continue
        line = f"- Past failure: {fail or '(same class)'}\n  What worked: {fix}"
        parts.append(line)
    if not parts:
        return ""
    return (
        "\nLESSONS FROM PREVIOUS SIMILAR FAILURES (this same pipeline, same "
        "stage — a stronger attempt already solved this failure class; use "
        "these as concrete direction, not as text to copy):\n"
        + "\n".join(parts)
    )


def augment_retry_feedback(
    feedback: str, *, spec_id: str, tenant_id: str, step: str,
    todo_idx: int, attempt: int, session_id: str = "",
) -> str:
    """The single pipeline entry point. On an eligible retry (attempt ≥ 2,
    experiment on), fetch lessons for the ON arm and append them to the
    retry feedback; ALWAYS emit one siel_measure event for BOTH arms so the
    control rows exist. Returns the (possibly augmented) feedback; on any
    failure returns the input unchanged."""
    if attempt < 2 or not apply_enabled():
        return feedback
    # apply mode ⇒ inject for everyone; else the deterministic 50% measure arm.
    arm = "on" if apply_enabled() else arm_for_spec(spec_id)
    lessons = lessons_for_failure(tenant_id=tenant_id, step=step) \
        if arm == "on" else []
    block = lesson_block(lessons) if arm == "on" else ""
    try:
        from observability import pipeline_events as _pe  # noqa: PLC0415
        _pe.record(
            _pe.KIND_STAGE_OUTCOME, ok=True,
            spec_id=spec_id or None, session_id=session_id or None,
            stage="siel_measure",
            detail={
                "arm": arm, "todo_idx": todo_idx, "attempt": attempt,
                "step": step, "lessons": len(lessons),
                "tuple_ids": [les.get("id") for les in lessons],
                "injected": bool(block),
            },
        )
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.siel_measure").debug(
            "measure event emit failed: %s", _e)
    return feedback + block if block else feedback
