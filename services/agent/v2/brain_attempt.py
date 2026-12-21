"""Per-attempt machinery for `v2.brain._llm_structured_call`.

`v2.brain._llm_structured_call` walks the priority chain via
`v2.chain_walker.walk_chain`. The walker handles model resolution +
fallback + gate evaluation. This module owns everything that happens
INSIDE one attempt against one (model, provider):

  build_brain_kwargs(...)         → kwargs for litellm.completion
  brain_one_attempt(...)          → executes one attempt, returns
                                     BrainAttemptResult with every
                                     per-attempt side-effect run

By keeping these as pure functions called once per attempt, the
walker can iterate without knowing brain's internals, and brain's
per-iteration behavior (cost charging, tool extraction, parse-failure
logging) is preserved bit-for-bit from the pre-2026-06-03 inline loop.

The brain-specific gates live in `v2.brain`'s call-site closure so
they have access to the caller's `tool_call_capture` dict — see
`_llm_structured_call` for the wiring.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

# ── Fatal-fragment patterns moved here so both call-sites + tests can
# import them without pulling brain (avoids circular import in tests).
_FATAL_MODEL_FRAGMENTS = (
    # Hard model-identity / auth — model config issue, fall back
    # because next model in chain has a different id.
    "provided model identifier is invalid",
    "could not be found",
    "is not supported",
    "accessdeniedexception",
    "you don't have access to the model",
    # Transient upstream service errors — Bedrock or its underlying
    # model provider is briefly unhappy. Different models in the
    # chain often serve from different infra, so a fallback may
    # succeed even when the primary 503s.
    "serviceunavailable",
    "service unavailable",
    " 503 ",
    "unable to process your request",
    "bedrockexception",
    "throttlingexception",
    "internalservererror",
    "internal server error",
    " 502 ",
    " 504 ",
    "gateway timeout",
    "modelerrorexception",
    # Provider-specific 400-class rejections from DIRECT providers
    # (Zhipu / DeepSeek / Moonshot / OpenAI-compatible).
    "badrequesterror",
    " 400 ",
    "invalid_request_error",
    # Zhipu's Chinese-language param-error string.
    "调用参数有误",
)


# Errors that look like a programmer mistake (auth header missing,
# malformed URL) — siblings would fail identically, so the walker
# must NOT walk. Marked non-recoverable in the brain gate.
_CLEAR_PROGRAMMER_BUG_FRAGMENTS = (
    "missing api key", "no api key", "authentication required",
    "invalid url", "malformed url",
)


@dataclass
class BrainAttemptResult:
    """Everything one (model, provider) attempt produces. Brain's
    closure stuffs this into `CallAttempt.payload` so the walker's
    gate can inspect it; the unwrap function picks the best across
    attempts to assemble the public-API dict."""
    # Outcome
    raw: str = ""
    parsed: dict = field(default_factory=dict)
    err: str = ""                   # exception string OR parse-failure tag
    exception: Optional[BaseException] = None
    finish_reason: str = "stop"

    # Token / latency
    in_tokens: int = 0
    out_tokens: int = 0
    latency_ms: int = 0

    # Tool-call extraction (the caller's tool_call_capture dict was
    # populated by this attempt if tool_captured is True).
    tool_args_raw: str = ""
    tool_name: str = ""
    tool_captured: bool = False

    # Model identity (echoed back so the unwrap function knows which
    # attempt won, without needing to rescan the walker's `tried`).
    model: str = ""
    provider: str = ""


def build_brain_kwargs(
    *,
    model: str,
    provider: str,
    system_prompt: str,
    user_prompt: str,
    task_type: str,
    max_tokens: int,
    num_retries: int,
    tools: Optional[list] = None,
) -> dict:
    """Build the per-attempt kwargs dict that brain passes to
    litellm.completion. Called once per chain attempt — provider-
    specific keys (api_base, api_key, response_format) are re-derived
    every time so cross-provider state never leaks (incident
    2026-05-31: stale deepseek api_base broke a Bedrock follow-up).
    """
    from claude_runner import _glm_kwargs, _safe_temperature  # noqa: PLC0415

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    kwargs = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": _safe_temperature(model, 0.0),
        # NO request_timeout. Founder rule (feedback_no_pipeline_timeouts):
        # users must never see "Execution timed out".
        "num_retries": num_retries,
    }
    kwargs.update(_glm_kwargs(model, provider, task_type))

    if tools:
        kwargs["tools"] = list(tools)
        kwargs["tool_choice"] = "auto"
    else:
        # 2026-06-01: enforce provider-level JSON mode for short-decision
        # stages where the model otherwise emits prose essays.
        _json_stages = {
            "routing", "validation", "classification", "escalation",
            "metadata", "dialogue_classification", "preview_classify",
            "revise_routing", "url_routing_change", "gate_validation",
        }
        if task_type in _json_stages:
            try:
                from v2.provider_adapter import (  # noqa: PLC0415
                    adapter_for_provider_id,
                )
                _prow, _adapter = adapter_for_provider_id(provider)
                if _adapter is not None:
                    _json_kw = _adapter.json_mode_kwargs()
                    if _json_kw:
                        kwargs.update(_json_kw)
            except Exception:
                # Best-effort — prompt-engineered JSON is the fallback.
                pass

    return kwargs


def brain_one_attempt(
    *,
    kwargs: dict,
    task_type: str,
    kind: str,
    model: str,
    provider: str,
    tools: Optional[list],
    tool_call_capture: Optional[dict],
    parse_decision: Any,        # callable: (raw_text) → parsed dict
    extract_response: Any,      # callable: (resp) → raw_text
    verbose: bool = False,
) -> BrainAttemptResult:
    """Execute ONE litellm call against the given (model, provider) and
    run all per-attempt side-effects (cost charge, tool extract, parse,
    parse-failure capture). Returns a BrainAttemptResult — never raises.

    Side-effects preserved bit-for-bit from the pre-migration inline
    loop:
      1. mark_skip_hook_charge before the call (cost row deduplication)
      2. litellm.completion(**kwargs)
      3. charge_completion after (explicit-charge migration)
      4. Tool-call extraction into caller's tool_call_capture dict
      5. Parse-failure capture to llm_decisions
      6. Cost-context stage attribution via _cost_ctx_brain.scope
    """
    import litellm  # noqa: PLC0415

    from cost import context as _cost_ctx_brain  # noqa: PLC0415

    out = BrainAttemptResult(model=model, provider=provider)

    # Cost stage tag — prefer caller's `kind` for finer granularity.
    _stage_tag = str(kind or task_type or "brain")

    with _cost_ctx_brain.scope(stage=_stage_tag):
        try:
            from cost.explicit_charge import (  # noqa: PLC0415
                charge_completion,
                mark_skip_hook_charge,
            )
            mark_skip_hook_charge(kwargs)
            _t0 = time.perf_counter()
            resp = litellm.completion(**kwargs)
            out.latency_ms = int((time.perf_counter() - _t0) * 1000)
            charge_completion(
                kwargs=kwargs, resp=resp, latency_ms=out.latency_ms,
            )

            out.raw = extract_response(resp) or ""

            # Finish reason — informs parse-failure debugging.
            try:
                out.finish_reason = (
                    getattr(resp.choices[0], "finish_reason", None) or "stop"
                )
            except Exception:
                pass

            # Tool-call extraction — caller passed a capture dict.
            if tools and tool_call_capture is not None:
                try:
                    _msg = resp.choices[0].message
                    _tcs = getattr(_msg, "tool_calls", None) or []
                    _wanted = {
                        (t.get("function") or {}).get("name")
                        for t in tools
                        if isinstance(t, dict)
                    }
                    for _tc in _tcs:
                        _fn = getattr(_tc, "function", None)
                        _name = getattr(_fn, "name", "") if _fn else ""
                        if _name and _name in _wanted:
                            _args_raw = getattr(_fn, "arguments", "") or "{}"
                            out.tool_args_raw = _args_raw
                            out.tool_name = _name
                            _parsed_args = json.loads(_args_raw)
                            tool_call_capture.clear()
                            tool_call_capture.update(_parsed_args)
                            out.tool_captured = True
                            break
                    if not out.tool_captured and out.raw:
                        # The model WROTE the tool call as text / JSON (prod clar_224fce25,
                        # '<invoke name="submit_spec">…') → accept it.
                        from v2.agents.spec_recovery import (  # noqa: PLC0415
                            TEXTUAL_TOOL_NAMES,
                            parse_textual_tool_call,
                        )
                        _txt = parse_textual_tool_call(out.raw, frozenset(_wanted) & TEXTUAL_TOOL_NAMES)
                        if _txt:
                            tool_call_capture.clear()
                            tool_call_capture.update(_txt)
                            out.tool_name, out.tool_captured = "submit_spec", True
                except Exception as _tc_err:  # noqa: BLE001
                    print(
                        f"[brain] tool_call extraction failed (non-fatal): "
                        f"tool={out.tool_name!r} "
                        f"{type(_tc_err).__name__}: {str(_tc_err)[:240]} "
                        f"args_len={len(out.tool_args_raw)} "
                        f"args_tail={out.tool_args_raw[-160:]!r}",
                        flush=True,
                    )

            if verbose:
                try:
                    from v2.pipeline_log import llm_response as _br  # noqa: PLC0415
                    _br(
                        task_type=task_type, ok=True,
                        raw_chars=len(out.raw), latency_ms=out.latency_ms,
                        preview=out.raw[:400],
                    )
                except Exception:
                    pass

            usage = getattr(resp, "usage", None)
            if usage is not None:
                if hasattr(usage, "prompt_tokens"):
                    out.in_tokens = usage.prompt_tokens or 0
                    out.out_tokens = usage.completion_tokens or 0
                elif isinstance(usage, dict):
                    out.in_tokens = usage.get("prompt_tokens", 0)
                    out.out_tokens = usage.get("completion_tokens", 0)
        except BaseException as e:  # noqa: BLE001
            out.err = f"{type(e).__name__}: {str(e)[:300]}"
            out.exception = e

    # Parse the raw response.
    out.parsed = parse_decision(out.raw) if out.raw else {}

    # Parse-failure capture → llm_decisions row. Fires whenever the
    # attempt produced nothing usable (no parsed dict AND no captured
    # tool args). Best-effort: never raise.
    _success = bool(out.parsed) or out.tool_captured
    if not _success:
        try:
            _decision_kind = (
                "parse_failure_tool" if out.tool_args_raw and not out.tool_captured
                else "parse_failure_prose" if out.raw and not out.parsed
                else "call_failure" if out.err
                else "parse_failure_empty"
            )
            _err_detail = (
                f"finish_reason={out.finish_reason} | "
                f"tool={out.tool_name or '-'} | "
                f"tool_args_len={len(out.tool_args_raw)} | "
                f"raw_len={len(out.raw)} | "
                f"call_err={(out.err or '')[:200]}"
            )
            _payload = out.tool_args_raw or out.raw or ""
            import db as _brain_db  # noqa: PLC0415
            _ctx_spec = ""
            _ctx_tenant = ""
            try:
                _bc = _cost_ctx_brain.get()
                _ctx_spec = getattr(_bc, "spec_id", "") or ""
                _ctx_tenant = getattr(_bc, "tenant_id", "") or ""
            except Exception:
                pass
            _brain_db.log_llm_decision(
                kind=_decision_kind,
                task_type=task_type,
                model=model,
                provider=provider or "",
                response_raw=_payload,
                input_tokens=out.in_tokens,
                output_tokens=out.out_tokens,
                session_id=_ctx_spec,
                phone="",
                tenant_id=_ctx_tenant,
                error=_err_detail[:500],
            )
        except Exception as _log_err:  # noqa: BLE001
            print(f"[brain] parse-failure capture failed: {_log_err}", flush=True)

    return out


def get_brain_max_attempts() -> int:
    """Brain's chain-walk cap. Default 4 covers the current
    claude → haiku → glm → kimi planning chain. Env-overridable via
    BRAIN_FALLBACK_MAX_ATTEMPTS (legacy name preserved)."""
    try:
        v = int((os.getenv("BRAIN_FALLBACK_MAX_ATTEMPTS") or "").strip())
        return max(1, v)
    except (TypeError, ValueError):
        return 4


def err_is_clear_programmer_bug(err_text: str) -> bool:
    """True when the error matches a clear programmer mistake (auth
    missing, bad URL). The brain gate marks these non-recoverable so
    the walker doesn't waste budget trying siblings that would fail
    identically."""
    low = (err_text or "").lower()
    return any(s in low for s in _CLEAR_PROGRAMMER_BUG_FRAGMENTS)


def err_is_fatal_model_error(err_text: str) -> bool:
    """True when the error matches the known fatal/transient patterns
    that DO benefit from a sibling. Pre-2026-06-03 brain only walked
    on these. Now we walk on EVERY error that isn't a clear programmer
    bug — this helper is kept only for log-line classification
    ('model rejected' vs 'transient error') in the chain-walk log."""
    low = (err_text or "").lower()
    return any(f in low for f in _FATAL_MODEL_FRAGMENTS)


__all__ = [
    "BrainAttemptResult",
    "build_brain_kwargs",
    "brain_one_attempt",
    "get_brain_max_attempts",
    "err_is_clear_programmer_bug",
    "err_is_fatal_model_error",
]
