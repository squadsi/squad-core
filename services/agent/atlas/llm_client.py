"""atlas/llm_client.py — stage-driven text invocation for Atlas helpers.

Replaces the hardcoded Bedrock `invoke_model("us.anthropic.claude-haiku-...")`
calls scattered across atlas/summaries.py, atlas/clustering.py, and
atlas/glossary.py.

Two wins:
  1. Model selection moves to `stage_model_config` (single source of truth
     for "what model does X use" — per memory `feedback_db_is_only_model_source`).
     Operator can flip Atlas summaries to Nova Lite, fall back to Haiku,
     etc. from the admin Models panel without a deploy.

  2. Uses Bedrock Converse API (model-agnostic) so the same code path
     handles both Anthropic invoke_model semantics AND Amazon Nova
     (which uses a different request body shape with invoke_model).
     Converse handles the dispatch internally.

Cost is metered via `cost.meter.charge` with stage tag so admin views
finally show Atlas spend separately from the `unknown` bucket.
"""
from __future__ import annotations

import logging
from typing import Optional

_log = logging.getLogger(__name__)


def _strip_bedrock_prefix(model: str) -> str:
    """`_get_litellm_model` returns 'bedrock/<id>'; the boto3 Bedrock
    client wants just the `<id>` part."""
    if model.startswith("bedrock/"):
        return model[len("bedrock/"):]
    return model


def _resolve_atlas_model(stage: str) -> tuple[str, str]:
    """Look up the model + provider for an Atlas stage from
    stage_model_config. Falls back to Haiku 4.5 on resolver error.

    Returns (model_id_for_boto3, provider). Always bedrock provider.
    """
    from claude_runner import _get_litellm_model  # raises ModelNotConfigured — no hidden fallback
    model, provider = _get_litellm_model(stage)
    return _strip_bedrock_prefix(model), provider or "bedrock"


def _resolve_atlas_chain(stage: str) -> list[tuple[str, str]]:
    """Return the FULL priority-ordered model chain for `stage` from
    stage_model_config (or a single-entry fallback chain on resolver
    error). Used by invoke_text to walk priorities 1..N on transient
    Bedrock failures.

    Returns list of (model_id_for_boto3, provider) tuples. Empty list
    means resolver hard-failed AND fallback also failed — invoke_text
    bails to ("", {}).
    """
    try:
        from v2.stage_models import get_stage_models
        chain = list(get_stage_models(stage)) or []
        out = [(_strip_bedrock_prefix(m), p or "bedrock") for m, p in chain]
        if out:
            return out
    except Exception as e:
        _log.warning(
            "atlas.llm_client: stage=%s chain resolver failed (%s)", stage, e,
        )
    # Single-entry fallback via `_resolve_atlas_model` — uses the
    # legacy claude_runner._get_litellm_model code path. Keeps tests
    # that mock `_get_litellm_model` (and any deploy where stage_models
    # isn't seeded yet) working.
    single_model, single_provider = _resolve_atlas_model(stage)
    return [(single_model, single_provider)] if single_model else []


def _is_transient_bedrock_error(exc: BaseException) -> bool:
    """Same transient-detection logic as `claude_runner._is_transient_llm_error`
    but local to avoid the cross-module import on hot paths.

    Returns True for Bedrock 503 / Throttling / Overloaded / ModelError /
    Timeout — errors where the next priority in the chain might succeed.
    Permanent errors (validation, schema, auth, AccessDenied) return
    False so the walk stops immediately."""
    err_name = type(exc).__name__
    err_str = str(exc).lower()
    if "Timeout" in err_name or "RateLimit" in err_name:
        return True
    for frag in (
        "serviceunavailable", "service unavailable",
        "throttlingexception", "throttling",
        "overloaded", "modelerrorexception",
        "internalservererror", "internal server error",
        "bedrockexception", "unable to process your request",
        "503", "502", "504",
    ):
        if frag in err_str:
            return True
    return False


def _is_nova(model_id: str) -> bool:
    return "nova" in model_id.lower()


def invoke_text(
    *,
    stage: str,
    system: str,
    user: str,
    max_tokens: int = 320,
    temperature: float = 0.1,
    spec_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
) -> tuple[str, dict]:
    """Run a single text-out LLM call for an Atlas helper.

    Returns (text, usage_dict). On failure: ("", {}).

    `stage` is the stage_model_config key — e.g. "atlas_summary",
    "atlas_clustering", "atlas_glossary". Operators can override the
    model per-stage from the admin Models panel.

    Uses Bedrock Converse API which is model-agnostic — same call shape
    for Anthropic (Haiku/Sonnet) and Amazon (Nova Lite/Micro/Pro).

    Cost is metered via `cost.meter.charge` with `stage` set so the
    admin per-stage cost breakdown shows Atlas activity separately
    from the `unknown` bucket.
    """
    # squad-core: non-Bedrock stage models go through the normal litellm
    # resolver (any provider). The Bedrock Converse path below is kept for
    # stages explicitly routed to a Bedrock provider.
    try:
        _chain0 = _resolve_atlas_chain(stage)
    except Exception as e:  # noqa: BLE001 - quick_llm below raises the clear error
        _log.info("atlas.llm_client: resolver for %s: %s", stage, type(e).__name__)
        _chain0 = []
    _p0 = str(_chain0[0][1] or "") if _chain0 else ""
    if not _p0.startswith("bedrock"):
        from claude_runner import quick_llm  # noqa: PLC0415
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
        return quick_llm(msgs, task_type=stage, max_tokens=max_tokens, temperature=temperature) or "", {}
    from atlas.embeddings import _get_client
    try:
        client = _get_client()
    except Exception as e:
        _log.warning("atlas.llm_client.invoke_text: client unavailable: %s", e)
        return "", {}
    if client is None:
        return "", {}

    # ── 2026-05-18 fix (Phase A: A1) ──
    # Pre-fix: invoke_text resolved ONE model and bailed on any error,
    # losing the entire Atlas write on a single Bedrock 503. Now walks
    # the full `stage_model_config` chain on transient failures —
    # matches the founder rule "we have 4 models, if one failed go
    # next". Permanent errors (auth, validation) still bail immediately.
    chain = _resolve_atlas_chain(stage)
    if not chain:
        return "", {}

    # Bedrock Converse API: model-agnostic system + messages + inferenceConfig.
    # Anthropic + Nova both accept this shape; Bedrock handles vendor
    # translation behind the scenes.
    system_blocks = [{"text": system}] if system else []

    import time as _time

    # Per-attempt model-aware cap. The caller's `max_tokens` is ignored
    # in favor of the resolved model's full output budget — keeps every
    # Atlas helper at the model's true ceiling so a reasoning model's
    # thinking trail can fit without truncating the answer. Tolerant
    # import: test fixtures stub `claude_runner` with only the resolver,
    # so fall back to the caller's max_tokens when the helper is absent.
    try:
        from claude_runner import model_out_limit as _atlas_mol
    except ImportError:
        _atlas_mol = lambda _m: max_tokens  # type: ignore[assignment]
    resp = None
    model_id = ""
    for attempt_idx, (cand_model, _provider) in enumerate(chain):
        model_id = cand_model
        _t0 = _time.time()
        try:
            resp = client.converse(
                modelId=model_id,
                system=system_blocks,
                messages=[{"role": "user", "content": [{"text": user}]}],
                inferenceConfig={
                    "maxTokens": _atlas_mol(model_id),
                    "temperature": temperature,
                },
            )
            break  # success
        except Exception as e:
            _latency_ms = int((_time.time() - _t0) * 1000)
            _is_last = attempt_idx == len(chain) - 1
            _is_transient = _is_transient_bedrock_error(e)
            _log.warning(
                "atlas.llm_client.invoke_text: stage=%s model=%s converse failed "
                "(%s) — %s",
                stage, model_id, type(e).__name__,
                "exhausted chain" if _is_last else (
                    "walking to next priority" if _is_transient else "permanent (no walk)"
                ),
            )
            # Log the failure to llm_decisions so admin observability shows
            # the burned cycle, even though no cost was charged.
            _safe_log_decision(
                stage=stage, model=model_id, tenant_id=tenant_id, spec_id=spec_id,
                project_id=project_id, ok=False, err=str(e)[:300],
                latency_ms=_latency_ms,
            )
            if _is_last or not _is_transient:
                return "", {}
            continue  # transient + chain remains — try next model

    if resp is None:
        return "", {}

    # Extract text from the standard Converse response shape:
    #   {"output": {"message": {"content": [{"text": "..."}]}}, "usage": {...}}
    text_parts: list[str] = []
    try:
        msg = (((resp or {}).get("output") or {}).get("message") or {})
        for block in msg.get("content") or []:
            if isinstance(block, dict) and "text" in block:
                t = block.get("text") or ""
                if isinstance(t, str):
                    text_parts.append(t)
    except Exception:
        pass
    text = "".join(text_parts).strip()

    usage = (resp or {}).get("usage") or {}
    # Converse usage keys: inputTokens, outputTokens, totalTokens.
    # 2026-05-18 fix (Phase A: A9): also extract Anthropic prompt-cache
    # token counts. Without these the admin "cache_pct" column reported
    # 0% on Atlas regardless of actual hit rate, and billing math
    # underestimated savings on cache-write rounds.
    tok_in = int(usage.get("inputTokens", 0) or 0)
    tok_out = int(usage.get("outputTokens", 0) or 0)
    tok_cache_read = int(usage.get("cacheReadInputTokens", 0) or 0)
    tok_cache_write = int(usage.get("cacheWriteInputTokens", 0) or 0)
    # Converse's inputTokens EXCLUDES cache reads/writes (totalTokens =
    # input + output + cacheRead + cacheWrite; litellm adds them back the same
    # way). The costs ledger stores input_tokens as the FULL prompt and the
    # meter subtracts the cache parts — so normalise here, or any cached
    # Atlas call would be under-priced (cache audit 2026-10-27).
    tok_in += tok_cache_read + tok_cache_write

    # 2026-05-18 fix (Phase A: A10): log every Atlas call to
    # `llm_decisions` so the admin Decisions view shows per-call detail
    # (founder rule `feedback_full_llm_logs`). Pre-fix Atlas spend was
    # visible in `costs` but individual calls were opaque.
    _safe_log_decision(
        stage=stage, model=model_id, tenant_id=tenant_id, spec_id=spec_id,
        project_id=project_id, ok=True, err="",
        input_tokens=tok_in, output_tokens=tok_out,
        cache_read=tok_cache_read, cache_write=tok_cache_write,
        response_len=len(text),
    )

    # Meter cost with stage tag (the key fix — admin views can now
    # break Atlas costs out instead of pooling them in `unknown`).
    if (tok_in or tok_out):
        try:
            from cost.meter import charge as _charge
            _charge(
                spec_id=spec_id,
                tenant_id=tenant_id,
                project_id=project_id,
                kind="tokens",
                model=model_id,
                input_tokens=tok_in,
                output_tokens=tok_out,
                cache_read_tokens=tok_cache_read,
                cache_write_tokens=tok_cache_write,
                stage=stage,
                metadata={"stage": stage},
            )
        except Exception as e:
            _log.warning("atlas.llm_client: cost.meter.charge failed: %s", e)

    return text, {
        "input_tokens":       tok_in,
        "output_tokens":      tok_out,
        "cache_read_tokens":  tok_cache_read,
        "cache_write_tokens": tok_cache_write,
        "model":              model_id,
    }


def _safe_log_decision(
    *,
    stage: str,
    model: str,
    tenant_id: Optional[str],
    spec_id: Optional[str],
    project_id: Optional[str],
    ok: bool,
    err: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    response_len: int = 0,
    latency_ms: int = 0,
) -> None:
    """Best-effort `db.log_llm_decision` write. Atlas paths use boto3
    directly so the LiteLLM hook never fires for them; this gives
    admin observability a record of each call without going through
    the hook. Never raises — observability must not block the call."""
    try:
        import db  # noqa: PLC0415
        if not hasattr(db, "log_llm_decision"):
            return
        # log_llm_decision doesn't take spec_id/project_id/cache_*; cram
        # them into the `decision` JSONB so admin views can still surface
        # them. ok=True maps to error="".
        decision_blob: dict = {
            "spec_id":           spec_id or "",
            "project_id":        project_id or "",
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "response_size":     response_len,
        }
        db.log_llm_decision(
            kind="atlas",
            task_type=stage,
            model=model,
            tenant_id=tenant_id or "",
            decision=decision_blob,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            error=err if not ok else "",
        )
    except Exception:
        # Don't even log this — observability failures shouldn't add log
        # noise on every call; if log_llm_decision is broken structurally
        # admin will notice via empty Decisions view.
        pass


__all__ = ["invoke_text"]
