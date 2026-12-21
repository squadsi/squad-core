"""Z-Cost-Now — judge-routing SHADOW experiment (guardian pattern, 2026-07-21).

Hypothesis (from the guardian-cli harvest): a CHEAP judge model can decide,
at retry time, whether the failure actually warrants climbing the model
ladder — "big model thinks, small model judges". If the judge is right
often enough, escalation becomes a routed decision instead of a blind
attempt counter, cutting the priciest-model share of retries.

SHADOW ONLY (house rule: measure → wire → flip). When the flag is on, each
todo retry fires a fire-and-forget judge call whose verdict is persisted to
`pipeline_events` (kind `judge_routing_shadow`) and to `llm_decisions` (via
brain.classify) — routing behaviour does NOT change. Accuracy is then
measurable offline: join verdicts against the retry's actual outcome
(same-rung success ⇒ "no" was right; success only after escalation ⇒ "yes"
was right) before any wiring decision.

Flag `judge_routing_shadow`, default OFF. Judge runs on the cheap
validation ladder (brain.classify default). Never raises; never blocks.
"""
from __future__ import annotations

import asyncio

from observability.logging import get_logger

_log = get_logger("squadcode.judge_routing")

_SYSTEM_PROMPT = """You are an escalation judge inside an automated coding pipeline.
A work item failed and is about to be retried. Retries normally escalate to a
stronger (more expensive) model. Judge whether escalation is actually needed.

Escalation IS warranted when the failure looks like a capability problem:
wrong/incoherent plan, repeated identical mistake, misunderstood requirement,
hallucinated files or APIs.
Escalation is NOT warranted when the failure looks transient or mechanical:
timeout, rate limit, network/tool error, merge/push conflict, flaky test,
sandbox or infrastructure error — a same-model retry would likely succeed.

Return ONLY a JSON object:
{"escalate": "yes" | "no", "confidence": 0.0-1.0, "reason": "<one short sentence>"}"""


def enabled() -> bool:
    """Live flag; default OFF. Never raises."""
    try:
        from flags import is_on
        return is_on("judge_routing_shadow", default=False)
    except Exception as e:
        _log.warning("judge_routing_flag_read_failed", error=str(e))
        return False


def _failure_context(spec_id: str, idx: int) -> tuple[str, str]:
    """(todo_title, failure_snippet) for the judge prompt — best-effort DB
    read; empty strings when unavailable. Never raises."""
    title, failure = "", ""
    try:
        from v2 import spec as _spec
        todos = _spec.list_todos_for_spec(spec_id) or []
        todo = next((t for t in todos if int(t.get("idx", -1)) == int(idx)), None)
        if todo is None and 0 <= int(idx) < len(todos):
            todo = todos[int(idx)]
        if todo:
            title = ((todo.get("data") or {}).get("title") or "").strip()
            for ms in reversed(_spec.list_milestones_for_todo(todo.get("id") or "") or []):
                err = (
                    ((ms.get("data") or {}).get("error") or "")
                    or (ms.get("error") or "")
                ).strip()
                if err and (ms.get("status") or "") in ("failed", "cancelled"):
                    failure = err
                    break
    except Exception as e:
        _log.warning("judge_routing_context_failed", spec_id=spec_id[:12], error=str(e))
    return title, failure


def _run_shadow_judge(
    *, spec_id: str, session_id: str, tenant_id: str, idx: int, attempt_no: int,
) -> None:
    """The blocking judge call + verdict persist. Runs inside a worker
    thread via `fire()`. Never raises."""
    try:
        title, failure = _failure_context(spec_id, idx)
        from v2.brain import classify
        verdict = classify(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=(
                f"Work item: {title or '(title unavailable)'}\n"
                f"Retry attempt: {attempt_no}\n"
                f"Failure from the previous attempt:\n"
                f"{failure or '(no failure detail recorded)'}"
            ),
            kind="judge_routing_shadow",
            task_type="validation",
            escalate_on_fail=False,
            max_tokens=200,
            session_id=session_id,
            phone="",
            tenant_id=tenant_id,
        ) or {}
        from observability import pipeline_events
        pipeline_events.record(
            "judge_routing_shadow",
            ok=None,
            tenant_id=tenant_id or None,
            spec_id=spec_id or None,
            session_id=session_id or None,
            stage="retry-escalation",
            detail={
                "todo_idx": int(idx),
                "attempt_no": int(attempt_no),
                "judge_escalate": str(verdict.get("escalate", "")).lower(),
                "judge_confidence": verdict.get("confidence"),
                "judge_reason": str(verdict.get("reason", ""))[:300],
                "had_failure_context": bool(failure),
            },
        )
        _log.info(
            "judge_routing_shadow_verdict",
            spec_id=spec_id[:12], todo_idx=idx, attempt_no=attempt_no,
            escalate=str(verdict.get("escalate", "?")),
        )
    except Exception as e:
        _log.warning("judge_routing_shadow_failed", spec_id=spec_id[:12], error=str(e))


def fire(
    *, spec_id: str, session_id: str, tenant_id: str, idx: int, attempt_no: int,
) -> None:
    """Fire-and-forget shadow judgement for a todo retry. No-op unless the
    flag is on AND this is a real retry (attempt 2+). Adds zero latency to
    the kickoff path (thread offload). Never raises."""
    try:
        if int(attempt_no or 1) < 2 or not enabled():
            return
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, lambda: _run_shadow_judge(
            spec_id=spec_id, session_id=session_id, tenant_id=tenant_id,
            idx=idx, attempt_no=attempt_no,
        ))
    except Exception as e:
        _log.warning("judge_routing_fire_failed", error=str(e))
