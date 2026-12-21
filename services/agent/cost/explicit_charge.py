"""Explicit-charge path for litellm callers — replaces hook auto-charge.

═══════════════════════════════════════════════════════════════════════
2026-05-25 — Option B of the duplicate-cost-row fix.
═══════════════════════════════════════════════════════════════════════

The cost.litellm_hook `success_callback` was firing N+1 times per
streaming completion (once per chunk + once for the post-stream
summary). The skip_hook_charge marker we set in kwargs.metadata didn't
propagate consistently to every callback fire — litellm strips or
mutates kwargs.metadata in some streaming-callback paths. Result:
  - 2× rows per streaming completion (duplicate)
  - Both rows tagged stage=NULL (the billing snapshot was lost too)

Investigation 2026-05-25: hook fires 11 times for a 10-chunk DeepSeek
stream. The "missing metadata" fire(s) bypass skip_hook_charge.

The fix is structural: stop relying on the hook for charging. Every
caller of litellm.completion / acompletion explicitly:
  1. Calls `mark_skip_hook_charge(kwargs)` BEFORE the completion
  2. Calls `charge_completion(kwargs, resp, latency_ms)` AFTER

The hook's _log_success path can then be disabled (Phase 3). The
hook's _log_failure path STAYS — it's still the only place that
captures failed-call telemetry, and failures don't have the duplicate
problem (litellm only fires failure_callback once).

Caller migration order (from highest leverage):
  1. v2/brain.py::_llm_structured_call       (routing/classification/validation/metadata/escalation)
  2. v2/agents/unified.py::_force_answer
  3. v2/agents/unified.py engine round       (already migrated — sets skip flag)
  4. claude_runner.py::quick_llm + executor + summary
  5. v2/api_client.py
  6. v2/agents/dialogue_classifier.py
  7. v2/agents/discovery/agent.py
  8. v2/enhancements.py
  9. agent/ci/ratchet.py

During the phased rollout, the hook STILL charges automatically for
un-migrated callers — no row gets lost. The hook charging path is
disabled only after all sites are migrated.
"""
from __future__ import annotations

from typing import Any, Optional

# Re-use the same metadata key the hook reads so callers don't need
# to know two different names.
_BILLING_META_KEY = "_squadcode_billing"


def mark_skip_hook_charge(kwargs: dict) -> None:
    """Mutate `kwargs` in place so the litellm `success_callback` hook
    will NOT auto-charge for this call. Must be called BEFORE
    `litellm.completion(**kwargs)`.

    Safe to call repeatedly — idempotent. Best-effort: if kwargs
    isn't a dict somehow, this is a no-op.
    """
    if not isinstance(kwargs, dict):
        return
    meta = kwargs.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
        kwargs["metadata"] = meta
    billing = meta.get(_BILLING_META_KEY)
    if not isinstance(billing, dict):
        billing = {}
        meta[_BILLING_META_KEY] = billing
    billing["skip_hook_charge"] = True


def charge_completion(
    *,
    kwargs: dict,
    resp: Any,
    latency_ms: Optional[int] = None,
    extra_metadata: Optional[dict[str, Any]] = None,
) -> None:
    """Explicit-charge replacement for the hook's auto-charge path.

    Call this AFTER `litellm.completion(**kwargs)` returns successfully.
    Reads:
      - cost.context for spec_id/todo_id/project_id/tenant_id/stage
      - resp.usage for token counts (via _extract_usage which handles
        all provider shapes — Anthropic cache fields, OpenAI standard,
        Bedrock-Mantle quirks)

    Never raises — best-effort. If anything fails, prints to stderr
    and returns. The LLM response itself is unaffected.

    `extra_metadata` is merged into the row's metadata column AFTER
    the stage tag (caller-supplied keys win on conflict, but the
    `stage` key is preserved when present).
    """
    try:
        from cost import context as _cc
        from cost.litellm_hook import _extract_usage
        from cost.meter import charge
    except Exception as imp_err:
        print(
            f"[explicit_charge] import failed (no row written): "
            f"{type(imp_err).__name__}: {imp_err}",
            flush=True,
        )
        return

    try:
        usage = _extract_usage(kwargs or {}, resp)
        # Skip zero-token responses — they're streaming partials that
        # shouldn't produce a row. (Engine charges separately for the
        # accumulated stream total.)
        if usage["input_tokens"] + usage["output_tokens"] == 0:
            return
        ctx = _cc.get()
        meta: dict[str, Any] = {}
        if ctx.stage:
            meta["stage"] = ctx.stage
        if extra_metadata:
            for k, v in extra_metadata.items():
                # Don't let caller-supplied stage override the
                # context-resolved one — context is authoritative.
                if k == "stage" and "stage" in meta:
                    continue
                meta[k] = v
        charge(
            spec_id=ctx.spec_id,
            session_id=getattr(ctx, "session_id", None),
            todo_id=ctx.todo_id,
            project_id=ctx.project_id,
            tenant_id=ctx.tenant_id,
            kind="tokens",
            model=usage["model"],
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cache_read_tokens=usage["cache_read_tokens"],
            cache_write_tokens=usage["cache_write_tokens"],
            stage=ctx.stage or None,
            latency_ms=latency_ms,
            metadata=meta or None,
        )
        # QUALITY_PLAN P0.4 — the symmetric success side of the W0 stage_outcome
        # event (litellm_hook._log_failure emits ok=False). One ok=True per REAL
        # completion (zero-token stream chunks are skipped above), so the routing
        # signal (F1) has per-(stage, model) success, not just failures.
        # Flag-, never raises.
        try:
            from observability import pipeline_events as _pe  # noqa: PLC0415
            _pe.record(
                kind="stage_outcome", ok=True,
                spec_id=ctx.spec_id, tenant_id=ctx.tenant_id,
                stage=ctx.stage or None, model=usage["model"],
                detail={"outcome": "ok"},
            )
        except Exception:
            pass
    except Exception as e:
        print(
            f"[explicit_charge] non-fatal: {type(e).__name__}: "
            f"{str(e)[:200]}",
            flush=True,
        )


def charge_completion_with_overrides(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    latency_ms: Optional[int] = None,
    extra_metadata: Optional[dict[str, Any]] = None,
    stage_override: Optional[str] = None,
) -> None:
    """Variant when the caller has already extracted token counts
    (e.g. the streaming engine accumulates counts across chunks rather
    than reading them from resp.usage at the end).

    Same context-snapshot pattern as `charge_completion`; just bypasses
    the resp.usage extraction.

    `stage_override` lets the engine tag a row with a specific stage
    (e.g. 'force_answer' vs the inherited 'analysis') without mutating
    cost.context.
    """
    try:
        from cost import context as _cc
        from cost.meter import charge
    except Exception as imp_err:
        print(
            f"[explicit_charge] import failed (no row written): "
            f"{type(imp_err).__name__}: {imp_err}",
            flush=True,
        )
        return

    try:
        if input_tokens + output_tokens == 0:
            return
        ctx = _cc.get()
        eff_stage = stage_override or ctx.stage or None
        meta: dict[str, Any] = {}
        if eff_stage:
            meta["stage"] = eff_stage
        if extra_metadata:
            for k, v in extra_metadata.items():
                if k == "stage" and "stage" in meta:
                    continue
                meta[k] = v
        charge(
            spec_id=ctx.spec_id,
            session_id=getattr(ctx, "session_id", None),
            todo_id=ctx.todo_id,
            project_id=ctx.project_id,
            tenant_id=ctx.tenant_id,
            kind="tokens",
            model=model,
            input_tokens=int(input_tokens),
            output_tokens=int(output_tokens),
            cache_read_tokens=int(cache_read_tokens),
            cache_write_tokens=int(cache_write_tokens),
            stage=eff_stage,
            latency_ms=latency_ms,
            metadata=meta or None,
        )
    except Exception as e:
        print(
            f"[explicit_charge] non-fatal: {type(e).__name__}: "
            f"{str(e)[:200]}",
            flush=True,
        )
