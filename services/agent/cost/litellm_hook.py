"""cost/litellm_hook.py — auto-meter every LiteLLM completion.

Registered once at agent boot. Every successful litellm.completion (sync
or async) fires our `_log_success` callback, which:
  1. Pulls token usage from the LiteLLM kwargs/response
  2. Reads the current billing context (set by pipeline code)
  3. Calls meter.charge(...)

Failures are logged but don't double-charge. Cache reads/writes are
extracted from Anthropic-specific response fields when present.

The hook NEVER raises into the LiteLLM call path — any exception inside
is caught and printed.
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

from cost import context as ctx
from cost.meter import CapBlocked, cap_status, charge

_HOOK_INSTALLED = False


# ─────────────────────────────────────────────────────────────────────
# Provider-credential injector (2026-05-24 incident)
#
# PR #18 (LLM provider registry, commits ec77c1e..70d11e8) added
# llm_providers + llm_models tables with `api_base` and `api_key_env`
# columns intended to drive credential routing for direct API providers
# (DeepSeek-direct, Anthropic-direct, etc.). The DB stored the config
# but every `litellm.acompletion(...)` call site (~20 of them) called
# litellm WITHOUT passing api_key or api_base — relying on litellm's
# stock env-var heuristic. For "openai/" prefixed models, litellm
# looks at OPENAI_API_KEY, NOT DEEPSEEK_API_KEY. Result: every
# DeepSeek-direct call has been failing AuthenticationError silently;
# previous specs only succeeded because the chain walker fell back to
# bedrock_mantle (which uses its own custom litellm provider that does
# read BEDROCK_MANTLE_API_KEY correctly).
#
# Fix: inject api_key + api_base into every litellm call via the
# existing completion wrapper, looking up by model_id in llm_providers.
# One change patches all ~20 call sites at once.
#
# Cache results to avoid hammering the DB on every LLM call. Cleared
# implicitly via TTL — operators can rotate keys via `eb setenv` and
# the new value picks up within _CREDS_TTL seconds.
# ─────────────────────────────────────────────────────────────────────


_CREDS_CACHE: dict[str, tuple[str, str, float]] = {}
_CREDS_TTL = 300.0


def _resolve_creds(model_param) -> tuple[str, str] | None:
    """For openai_compatible-routed models, return (api_key, api_base)
    from the llm_providers DB table. Returns None for non-openai/
    models OR if the lookup fails — caller leaves kwargs untouched so
    litellm's normal flow applies (Bedrock IAM, bedrock_mantle's
    custom provider, etc.).
    """
    if not isinstance(model_param, str) or not model_param.startswith("openai/"):
        return None
    model_id = model_param[len("openai/"):]
    if not model_id:
        return None
    now = time.time()
    cached = _CREDS_CACHE.get(model_id)
    if cached is not None and (now - cached[2]) < _CREDS_TTL:
        return cached[0], cached[1]
    # Resolve model → provider_id via stage_model_config (which holds the
    # canonical (model_id, provider_id) mapping). A model can appear in
    # multiple stages but always under the same provider_id, so DISTINCT
    # + LIMIT 1 is safe. NOTE: 2026-05-24 initial fix queried llm_models
    # which doesn't exist on prod — that was a fictional table the PR-18
    # migration never created. stage_model_config is the real source.
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT p.api_base, p.api_key_env "
                "FROM stage_model_config s "
                "JOIN llm_providers p ON s.provider_id = p.provider_id "
                "WHERE s.model_id = %s AND p.enabled = true "
                "LIMIT 1",
                (model_id,),
            )
            row = cur.fetchone()
        if not row:
            _CREDS_CACHE[model_id] = ("", "", now)
            return None
        api_base = (row.get("api_base") or "").strip()
        api_key_env = (row.get("api_key_env") or "").strip()
        api_key = os.environ.get(api_key_env, "") if api_key_env else ""
        _CREDS_CACHE[model_id] = (api_key, api_base, now)
        return api_key, api_base
    except Exception as _e:  # noqa: BLE001
        # DB blip or schema mismatch — never block the LLM call. Log
        # once per model to surface a misconfig without log-spam.
        _CREDS_CACHE[model_id] = ("", "", now)
        print(
            f"[cost.hook] creds lookup failed for {model_id} "
            f"(falling back to litellm env-var defaults): "
            f"{type(_e).__name__}: {str(_e)[:120]}",
            flush=True,
        )
        return None


def _enforce_cap_enabled() -> bool:
    """Pre-call cap enforcement. Default ON. Operators can flip
    `SQ_ENFORCE_COST_CAP=false` to revert to advisory-only behavior
    (the pre-2026-05-18 default).

    Note: this is read on every call so EB envvar changes take effect
    immediately, no redeploy needed.
    """
    return os.getenv("SQ_ENFORCE_COST_CAP", "true").strip().lower() not in {
        "0", "false", "no", "off", "",
    }


def _mark_spec_cap_exceeded(spec_id: str, used: int, cap: int) -> None:
    """Mark every non-terminal v2_sessions row for this spec as
    `state='failed'` + cascade cancel its milestones, so subsequent
    `check_cancelled` polls surface the cap-hit through the same
    customer-friendly path that handles the round-boundary cap check.

    Idempotent: re-running on an already-failed spec is a no-op.
    Never raises — meter must not block the call path on a DB blip.
    """
    if not spec_id:
        return
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET state = 'failed',
                       updated_at = NOW()
                 WHERE data->>'spec_id' = %s
                   AND state NOT IN ('completed', 'failed', 'cancelled', 'expired')
                """,
                (spec_id,),
            )
        try:
            from v2.cancellation import cascade_cancel_to_milestones  # noqa: PLC0415
            cascade_cancel_to_milestones(
                spec_id, reason=f"cost_cap_exceeded:{used}c/{cap}c",
            )
        except Exception:
            pass
        try:
            from v2.cancellation import invalidate_cache as _inv  # noqa: PLC0415
            _inv()  # clear any cached session-state for this spec's sessions
        except Exception:
            pass
        print(
            f"[cost.hook] COST CAP EXCEEDED — spec={spec_id[:14]} "
            f"used=${used / 100:.2f} cap=${cap / 100:.2f} — marked spec "
            f"failed + cascaded; in-flight call will now raise CapBlocked",
            flush=True,
        )
    except Exception as e:
        print(f"[cost.hook] _mark_spec_cap_exceeded failed: {e}", flush=True)


def _extract_usage(kwargs: dict, response_obj: Any) -> dict[str, Any]:
    """Pull token counts + model id from a LiteLLM response.

    LiteLLM exposes the response under different shapes depending on
    provider — we look in the common places and tolerate misses.
    """
    out = {
        "model": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }

    # Model id — LiteLLM usually echoes it back via kwargs
    out["model"] = (kwargs or {}).get("model") or ""

    if response_obj is None:
        return out

    # Standard ModelResponse path
    usage = getattr(response_obj, "usage", None) or {}
    if hasattr(usage, "model_dump"):
        usage = usage.model_dump()
    if isinstance(usage, dict):
        out["input_tokens"]  = int(usage.get("prompt_tokens") or 0)
        out["output_tokens"] = int(usage.get("completion_tokens") or 0)
        # Anthropic cache fields (litellm normalizes some, not all)
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            out["cache_read_tokens"] = int(details.get("cached_tokens") or 0)
        out["cache_write_tokens"] = int(usage.get("cache_creation_input_tokens") or 0)
        out["cache_read_tokens"]  = int(usage.get("cache_read_input_tokens") or out["cache_read_tokens"] or 0)
        # DeepSeek native API context caching (auto-enabled per
        # https://api-docs.deepseek.com/guides/kv_cache, verified
        # 2026-05-26). Exposes `prompt_cache_hit_tokens` /
        # `prompt_cache_miss_tokens` in `usage` — different from
        # Anthropic's `cache_read_input_tokens` and from OpenAI's
        # `prompt_tokens_details.cached_tokens`. Without this fallback,
        # DeepSeek cache savings showed as $0 in admin reports despite
        # the API charging ~1/10th the price for cached prefixes.
        if not out["cache_read_tokens"]:
            out["cache_read_tokens"] = int(usage.get("prompt_cache_hit_tokens") or 0)

    # If model is empty, try response.model
    if not out["model"]:
        out["model"] = getattr(response_obj, "model", "") or ""
    return out


_BILLING_META_KEY = "_squadcode_billing"


def _read_billing(kwargs: dict) -> dict:
    """Prefer the billing snapshot stashed into kwargs by the call-site
    wrapper (where contextvars ARE populated). Fall back to ctx.get()
    for direct callers that bypass the wrapper.

    LiteLLM dispatches success_callback in its own logging worker
    thread, which does NOT inherit caller contextvars — so reading
    ctx.get() inside the callback returns the empty default and every
    cost row lands with tenant_id = NULL. The wrapper-injected
    metadata is the source of truth.
    """
    meta = (kwargs or {}).get("metadata") or {}
    billing = meta.get(_BILLING_META_KEY)
    if isinstance(billing, dict):
        return billing
    c = ctx.get()
    return {
        "spec_id":    c.spec_id,
        "session_id": c.session_id,
        "todo_id":    c.todo_id,
        "project_id": c.project_id,
        "tenant_id":  c.tenant_id,
        "stage":      c.stage,
    }


def _compute_latency_ms(start_time: Any, end_time: Any) -> Optional[int]:
    """LiteLLM passes start/end as datetime, float (epoch), or None
    depending on callback path. Normalize to integer milliseconds, or
    None if we can't compute. Never raises — meter must not block."""
    try:
        if start_time is None or end_time is None:
            return None
        # Datetime path (most common in LiteLLM)
        if hasattr(start_time, "timestamp") and hasattr(end_time, "timestamp"):
            return int((end_time.timestamp() - start_time.timestamp()) * 1000)
        # Float epoch path
        if isinstance(start_time, (int, float)) and isinstance(end_time, (int, float)):
            return int((float(end_time) - float(start_time)) * 1000)
    except Exception:
        pass
    return None


def _log_success(kwargs: dict, response_obj: Any, start_time: Any, end_time: Any) -> None:
    """LiteLLM success callback.

    ═══════════════════════════════════════════════════════════════════
    2026-05-25 — Option B disabled the charging path here.
    ═══════════════════════════════════════════════════════════════════

    LiteLLM fires this callback N+1 times per streaming completion
    (once per chunk + once for the post-stream summary). The
    `skip_hook_charge` marker we set in kwargs.metadata didn't
    propagate consistently to every callback fire — litellm strips or
    mutates kwargs.metadata in some streaming-callback paths. The
    result was duplicate cost rows + lost stage tags.

    Migration to explicit-charge (cost.explicit_charge) means every
    caller of litellm.completion / acompletion charges explicitly
    AFTER the call returns. The 9 production sites are:
      - v2.brain._llm_structured_call
      - v2.agents.unified._force_answer + compaction
      - v2.agents.unified engine streaming round
      - claude_runner.quick_llm + summary + executor round
      - v2.api_client
      - v2.agents.dialogue_classifier
      - v2.agents.discovery.agent
      - v2.enhancements
      - agent.ci.ratchet
    Scripts + admin test endpoints are not load-bearing and don't
    need migration.

    The `_log_failure` callback below stays — failure events fire only
    once and don't have the duplicate problem.

    Kept the function definition + registration to avoid breaking any
    consumer that checks for callback presence; just made the body a
    no-op.
    """
    return


# A provider that rejects calls for BILLING reasons (402 / no balance / quota)
# silently breaks every spec — the founder must hear about it immediately.
_PAYMENT_MARKERS = (
    "insufficient balance", "insufficient_quota", "insufficient funds",
    "exceeded your current quota", "payment required", "error code: 402",
)
_last_payment_alert: dict = {}   # provider -> epoch seconds (10-min dedup)


def _provider_of(model: str) -> str:
    m = (model or "?").strip()
    if "/" in m:
        return m.split("/", 1)[0]
    if "." in m:
        return m.split(".", 1)[0]
    return m


def _maybe_alert_payment_error(kwargs: dict, response_obj: Any, model: str) -> None:
    """WhatsApp the founder (ops) when a model call fails for a BILLING reason.
    Deduped per provider (10-min cooldown). Best-effort; never raises."""
    try:
        exc_str = str(
            (kwargs or {}).get("exception")
            or (kwargs or {}).get("traceback_exception")
            or response_obj or "")
        low = exc_str.lower()
        if not any(mk in low for mk in _PAYMENT_MARKERS):
            return
        provider = _provider_of(model)
        import time as _t_pay  # noqa: PLC0415
        now = _t_pay.time()
        if now - _last_payment_alert.get(provider, 0) < 600:
            return
        _last_payment_alert[provider] = now
        import threading  # noqa: PLC0415

        def _run() -> None:
            try:
                import asyncio  # noqa: PLC0415

                from ops_notify import notify_provider_payment_error  # noqa: PLC0415
                asyncio.run(notify_provider_payment_error(
                    provider=provider, model=model, detail=exc_str[:400]))
            except Exception as _pe_err:  # noqa: BLE001
                print(f"[cost.hook] payment alert send failed: {_pe_err}", flush=True)

        threading.Thread(target=_run, daemon=True).start()
        print(f"[cost.hook] 🚨 provider payment error ({provider}) — alerting founder", flush=True)
    except Exception:  # noqa: BLE001
        pass


def _log_failure(kwargs: dict, response_obj: Any, start_time: Any, end_time: Any) -> None:
    """LiteLLM failure callback. We don't charge for failed calls — but
    we DO record a zero-cost `costs` row so admin can see "burned
    cycles" (calls that consumed Bedrock budget before erroring).

    ── 2026-05-18 (Phase G: G7) ──
    Pre-fix: only printed when `SQ_VERBOSE_LLM=true`. Bedrock often
    bills for partial-token consumption on timeouts and 5xx, but those
    burned cycles were invisible to the cost meter and admin views.
    Now: write a `kind="tokens", amount_cents=0` row with  # gitleaks:allow (token-count field)
    `metadata.outcome="failed"` so the admin "calls per stage" view
    counts them. Token counts default to 0 since we don't know what
    actually got consumed.
    """
    try:
        b = _read_billing(kwargs)
        model = (kwargs or {}).get("model", "?")
        stage = b.get("stage") or ""
        if os.getenv("SQ_VERBOSE_LLM", "").strip().lower() == "true":
            print(f"[cost.hook] LLM failure: model={model} stage={stage}", flush=True)
        # Founder alert on provider BILLING failures (402 / no balance / quota).
        _maybe_alert_payment_error(kwargs, response_obj, model)
        # Write a zero-cost telemetry row so admin views count this
        # call. Best-effort; if charge() itself fails, we don't care.
        try:
            _ctok = ctx.set_context(**{k: b.get(k) for k in (
                "spec_id", "session_id", "todo_id", "project_id", "tenant_id", "stage",
                "initiative_id", "milestone_id", "feature_id", "project_stage",
                "platform", "source") if b.get(k) not in (None, "")})
        except Exception as _se:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("cost.hook").debug("failure attribution scope skipped: %s", _se)
            _ctok = None
        try:
            charge(
                spec_id=b.get("spec_id"),
                session_id=b.get("session_id"),
                todo_id=b.get("todo_id"),
                project_id=b.get("project_id"),
                tenant_id=b.get("tenant_id"),
                kind="tokens",
                model=model,
                amount_cents=0,
                stage=stage or None,
                latency_ms=_compute_latency_ms(start_time, end_time),
                metadata={"stage": stage, "outcome": "failed"} if stage else {"outcome": "failed"},
            )
        except Exception:
            pass
        finally:
            if _ctok is not None:
                ctx.reset(_ctok)
        # harvest W0 — record the stage's not-ok outcome to the event spine
        # (flag-gated, never-raises). The costs ledger holds the successful
        # calls; this adds the `ok=False` dimension the zombie post-mortems need.
        try:
            from observability import pipeline_events as _pe  # noqa: PLC0415
            _pe.record(
                kind="stage_outcome", ok=False,
                spec_id=b.get("spec_id"), tenant_id=b.get("tenant_id"),
                stage=stage or None, model=model,
                detail={"outcome": "failed"},
            )
        except Exception:
            pass
    except Exception:
        pass


def _wrap_completion(orig):
    """Return a wrapper that snapshots the current BillingContext into
    kwargs.metadata before delegating to the original litellm.completion.

    Runs in the caller's thread (sync) or in the asyncio.to_thread worker
    (async). Both paths inherit the caller's contextvars at call time,
    so ctx.get() returns the right tenant_id here. We then stash that
    snapshot in `metadata` — which LiteLLM passes through to its
    callback dict — so the success_callback (which runs in LiteLLM's
    own logging worker without contextvars) can recover it.
    """
    if getattr(orig, "_squadcode_wrapped", False):
        return orig

    def wrapped(*args, **kwargs):
        try:
            c = ctx.get()
            meta = kwargs.get("metadata")
            if not isinstance(meta, dict):
                meta = {}
            # Full snapshot (session/initiative/platform/source too) so the
            # failure callback — LiteLLM's own thread — records the row with
            # the caller's attribution (2026-10-26). An explicit caller tag
            # wins key by key: mark_skip_hook_charge() pre-creates the dict
            # with only {skip_hook_charge}, which used to leave every failed
            # call of an explicitly-charged caller with NO tenant (2,782
            # failure rows this month).
            _snap = {k: v for k, v in ctx.snapshot().items() if v not in (None, "")}
            _tag = meta.get(_BILLING_META_KEY)
            if isinstance(_tag, dict):
                for _k, _v in _snap.items():
                    _tag.setdefault(_k, _v)
            else:
                meta[_BILLING_META_KEY] = _snap
            kwargs["metadata"] = meta

            # ── 2026-05-18: pre-call cap enforcement ──
            # `cost.meter.charge(enforce_cap=True)` only fires AFTER the
            # LLM call has already burned tokens — useless for stopping
            # a runaway todo mid-flight. Check the spec's cap status
            # HERE, before dispatching the call. If we're already over
            # the cap, raise CapBlocked so the caller's chain unwinds
            # cleanly (api_client + claude_runner both catch CapBlocked
            # and translate it into a customer-visible cap message via
            # the existing per-todo cap handler).
            #
            # No projected-cost math — we don't know how many tokens
            # this call will consume. The simple "block if used >= cap"
            # rule is right for stopping a runaway in <1 call instead
            # of N. In-flight calls already dispatched at the moment of
            # crossing the cap can still complete; that's the small
            # bounded overshoot the cap accepts.
            if _enforce_cap_enabled():
                _spec_id = (meta.get(_BILLING_META_KEY) or {}).get("spec_id") or ""
                _tenant_id = (meta.get(_BILLING_META_KEY) or {}).get("tenant_id") or ""
                if _spec_id and _tenant_id:
                    try:
                        _status = cap_status(spec_id=_spec_id, tenant_id=_tenant_id)
                        if (_status.get("cap_cents") is not None
                                and not _status.get("within_cap", True)):
                            _used = int(_status.get("used_cents") or 0)
                            _cap = int(_status.get("cap_cents") or 0)
                            # Mark the spec failed + cascade so the
                            # next check_cancelled() surfaces this
                            # through the customer-friendly cap path.
                            _mark_spec_cap_exceeded(_spec_id, _used, _cap)
                            raise CapBlocked(
                                used_cents=_used,
                                cap_cents=_cap,
                                would_charge=0,
                            )
                    except CapBlocked:
                        raise
                    except Exception:
                        # Cap-status lookup itself failing must NOT
                        # block the LLM call — DB blip can't cost us a
                        # customer's task. Soft-fail, log, continue.
                        pass
        except CapBlocked:
            raise
        except Exception:
            pass

        # ── 2026-12-23 per-model request parameters ──
        # Only send a temperature the model accepts (models.json "temperature":
        # omit / fixed_1). Claude Opus 5.6 rejects temperature=0, which broke every
        # spec_generation call of the claude-opus-plan preset.
        try:
            import model_params  # noqa: PLC0415

            model_params.apply(kwargs)
        except Exception as _mp_err:
            from observability.logging import get_logger as _mp_logger  # noqa: PLC0415

            _mp_logger("cost.hook").warning("model_params.skipped", error=type(_mp_err).__name__)

        # ── 2026-05-24 credential injection for openai_compatible ──
        # The DB's llm_providers.api_key_env / api_base were never
        # threaded through to litellm calls — see comment at top of
        # this file. Inject them here so every call site benefits.
        # Caller-supplied api_key/api_base always wins (lets ad-hoc
        # tests override). Non-openai/ models pass through untouched.
        try:
            if "api_key" not in kwargs:
                _model = kwargs.get("model")
                if _model is None and args:
                    _model = args[0]
                _creds = _resolve_creds(_model)
                if _creds is not None:
                    _ak, _ab = _creds
                    if _ak:
                        kwargs["api_key"] = _ak
                    if _ab and "api_base" not in kwargs:
                        kwargs["api_base"] = _ab
        except Exception:
            # Never let credential injection break the LLM call.
            pass

        # ── 2026-05-26 GLOBAL prompt caching ──
        # Provider mix today, with caching mechanism per family:
        #
        # 1. **Anthropic (Bedrock)** needs explicit `cache_control:
        #    ephemeral` markers on system / first-user / tools /
        #    last-tool-result. We apply the same wrappers unified.py
        #    uses — idempotent (skip messages already list-of-blocks),
        #    so call sites that wrap locally still work.
        #
        # 2. **DeepSeek native** (`deepseek_direct` per migration 054):
        #    automatic server-side KV cache, enabled by default for all
        #    users — no client code needed. Cache hits captured via
        #    `usage.prompt_cache_hit_tokens` (see `_extract_usage`
        #    above). Source: https://api-docs.deepseek.com/guides/kv_cache
        #    (verified 2026-05-26).
        #
        # 3. **Kimi native** (`moonshot_direct` per migration 054) and
        #    **GLM native** (`zhipu_direct` per migrations 054 + 055):
        #    native API caching support varies — verify per-vendor
        #    docs before claiming. The wrappers below are no-ops for
        #    these (the `_is_anthropic_model` gate returns False), so
        #    we don't touch their messages.
        #
        # 4. **Qwen / Gemma via `bedrock_mantle_openweight`**: no
        #    caching available. Wrappers are no-ops here too.
        #
        # Failure-safe: any exception in cache-wiring is swallowed —
        # prompt caching is an optimization, not a correctness
        # requirement. Better to pay full input price than to drop the
        # whole LLM call because of a cache-wiring bug.
        try:
            _model_for_cache = kwargs.get("model")
            if _model_for_cache is None and args:
                _model_for_cache = args[0]
            if _model_for_cache:
                # Lazy import so cost/litellm_hook stays free of v2/
                # import cycles at module load time.
                from v2.prompt_cache import (  # noqa: PLC0415
                    _apply_anthropic_cache_breakpoints,
                    _apply_anthropic_cache_to_tools,
                )
                _msgs = kwargs.get("messages")
                if _msgs:
                    # tools → agent-loop signal: a single-shot call keeps
                    # only system/tools breakpoints (cache audit 2026-10-27).
                    kwargs["messages"] = _apply_anthropic_cache_breakpoints(
                        _msgs, _model_for_cache, tools=kwargs.get("tools"),
                    )
                _tools_in = kwargs.get("tools")
                if _tools_in:
                    kwargs["tools"] = _apply_anthropic_cache_to_tools(
                        _tools_in, _model_for_cache,
                    )
        except Exception:
            pass

        # ── 2026-06-04 DSML-leak normalization ──
        # DeepSeek-v4-pro (and other deepseek_direct models) routed
        # through litellm's openai-compatible adapter sometimes emit
        # their NATIVE DSML tool-call markup as plain TEXT in the
        # response body instead of using OpenAI's structured
        # `tool_calls` field. The adapter does not translate this.
        # Result: discovery / planner / executor see garbage text,
        # treat the response as malformed, and lose the model's
        # actual INTENT (e.g. invoke read_file with file_path=X).
        #
        # Fix at the wire: post-process the response. If DSML markup
        # is present in the message content, translate every
        # invocation into a synthetic OpenAI tool_calls entry and
        # strip the markup from content. Upstream code dispatches
        # the tool naturally. Idempotent + failure-safe — any
        # translation error leaves the response unmodified so the
        # legacy parse-failure path still applies.
        #
        # Sync vs async: `orig` may be litellm.completion (sync,
        # returns a response object) OR litellm.acompletion (async,
        # returns a coroutine). The wrapper itself is sync — so for
        # async callers, return a coroutine that awaits + translates,
        # and let the caller `await` it.
        import asyncio as _dsml_asyncio  # noqa: PLC0415

        def _try_translate(resp_obj):
            try:
                from cost.dsml_response_fixer import (  # noqa: PLC0415
                    translate_response as _dsml_translate,
                )
                if _dsml_translate(resp_obj):
                    print(
                        "[litellm_hook] DSML leak translated to OpenAI "
                        "tool_calls — upstream parser now sees the "
                        "structured invocation",
                        flush=True,
                    )
            except Exception as _dsml_err:
                print(
                    f"[litellm_hook] DSML translation skipped "
                    f"(non-fatal): {type(_dsml_err).__name__}: "
                    f"{str(_dsml_err)[:160]}",
                    flush=True,
                )
            return resp_obj

        _result = orig(*args, **kwargs)
        if _dsml_asyncio.iscoroutine(_result):
            # Async path: return a coroutine that awaits the inner
            # call then translates the resolved response.
            async def _await_and_translate(coro):
                resp = await coro
                return _try_translate(resp)
            return _await_and_translate(_result)
        # Sync path: translate inline.
        return _try_translate(_result)

    wrapped._squadcode_wrapped = True  # type: ignore[attr-defined]
    return wrapped


def install() -> None:
    """Idempotent: register our callbacks with LiteLLM and wrap
    litellm.completion so the billing context travels through to the
    success_callback (which runs in a worker thread without
    contextvars)."""
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    try:
        import litellm  # type: ignore
        # litellm.callbacks accepts callable objects + a few magic strings
        litellm.callbacks = list(getattr(litellm, "callbacks", []) or [])
        litellm.success_callback = list(getattr(litellm, "success_callback", []) or [])
        litellm.failure_callback = list(getattr(litellm, "failure_callback", []) or [])

        if _log_success not in litellm.success_callback:
            litellm.success_callback.append(_log_success)
        if _log_failure not in litellm.failure_callback:
            litellm.failure_callback.append(_log_failure)

        # Wrap completion + acompletion so the billing snapshot is
        # captured in the calling thread, where contextvars are set.
        if hasattr(litellm, "completion"):
            litellm.completion = _wrap_completion(litellm.completion)
        if hasattr(litellm, "acompletion"):
            litellm.acompletion = _wrap_completion(litellm.acompletion)

        _HOOK_INSTALLED = True
        # Threads / pool workers inherit the caller's billing context
        # (cost attribution 2026-10-26) — same boot point, main + worker.
        try:
            ctx.install_thread_propagation()
        except Exception as _tp:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("cost.hook").warning("thread propagation install failed: %s", _tp)
        print("[cost.hook] installed LiteLLM success+failure callbacks (+ completion wrapper)", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[cost.hook] install failed: {e}", flush=True)
