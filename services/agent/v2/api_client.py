"""
v2/api_client.py — Unified LLM client (Anthropic-shape API).

SINGLE SOURCE OF TRUTH for which model runs at a given stage:
`stage_model_config` (DB) via `claude_runner._get_litellm_model(task_type)`.

Every public entry point in this module resolves its model from the DB
chain — there are no local model dicts, no `MODEL_PLAN` env reads, no
`SQ_MODEL_*` overrides. The legacy `ANTHROPIC_API_MODELS`/`BEDROCK_MODELS`/
`OAUTH_MODELS`/`OPENAI_MODELS`/`GOOGLE_MODELS`/`TASK_MODEL_MAP` dicts and
the multi-tier MODEL_PLAN logic were ripped out 2026-05-05 along with
the matching code in claude_runner.py.

Public surface (kept for back-compat with consumers):
  - get_anthropic_client(task_type)  → (shim, model_id, "litellm_shim")
  - call_llm(task_type, system, user_message, max_tokens) → str
  - build_langchain_llm(task_type)   → langchain ChatLiteLLM wrapper

Everything routes through `_LitellmAnthropicShim`, which exposes
`.messages.create(...)` (the contract every caller already uses) and
funnels into `litellm.completion` with the model + provider selected
by `_get_litellm_model`. LiteLLM's existing cost/observability hook
(see cost/litellm_hook.py) attaches automatically.
"""

import os

# ─────────────────────────────────────────────────────────────────────
# Notify-once helper — preserved from the legacy file for parity with
# callers that surface auth issues via Slack/WhatsApp.
# ─────────────────────────────────────────────────────────────────────

_api_key_warned = False


def _notify_api_key_issue(error_msg: str) -> None:
    """Notify admin phones about API key exhaustion. Only warns once
    per process — once a successful send goes through.

    ── 2026-05-18 (Phase G: G4) ──
    Pre-fix flipped `_api_key_warned = True` BEFORE the create_task
    fired. If the wa_send task subsequently failed (channel down,
    auth lapse), the flag stayed True forever — no further admin
    alerts that LLM auth was broken. The next provider-creds incident
    silently rolled into a multi-hour outage because the one alert
    dropped. Now: only flip the flag after the send was scheduled
    AND a done-callback confirms delivery.
    """
    global _api_key_warned
    if _api_key_warned:
        return
    print(f"[api_client] API KEY ISSUE: {error_msg}", flush=True)
    try:
        admin_phones = os.getenv("ADMIN_PHONES", "").split(",")
        if admin_phones and admin_phones[0]:
            import asyncio

            from shared import wa_send
            msg = (
                f"*API Key Issue*\n\n"
                f"LLM provider problem:\n{error_msg[:200]}\n\n"
                f"Resolver fell through to the configured fallback chain."
            )
            _sent_any = False
            for phone in admin_phones:
                phone = phone.strip()
                if not phone:
                    continue
                _t = asyncio.create_task(wa_send(phone, msg))

                def _on_done(task: "asyncio.Task") -> None:
                    global _api_key_warned
                    if task.cancelled() or task.exception() is not None:
                        # Send failed — leave the flag False so the next
                        # incident can re-attempt the alert.
                        return
                    _api_key_warned = True

                _t.add_done_callback(_on_done)
                _sent_any = True
            if not _sent_any:
                # No admin phones configured — set the flag so we
                # don't spam stdout for every call afterward, but log
                # one final note so ops can see the missing config.
                _api_key_warned = True
                print(
                    "[api_client] No ADMIN_PHONES configured — "
                    "API-key incident notification dropped",
                    flush=True,
                )
    except Exception as e:
        # Couldn't even attempt the notify — don't lock out future
        # attempts on a code error.
        print(f"[api_client] Could not notify: {e}", flush=True)


# ─────────────────────────────────────────────────────────────────────
# Anthropic-shape response shim
#
# Callers across the repo use `client.messages.create(...)` and read
# `resp.content[i].text` / `resp.content[i].input` / `resp.stop_reason`
# / `resp.usage.input_tokens` etc. Mirroring those attributes lets the
# shim drop into existing code unchanged.
# ─────────────────────────────────────────────────────────────────────


class _ShimTextBlock:
    """An Anthropic-style text content block."""
    __slots__ = ("type", "text")

    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class _ShimToolUseBlock:
    """An Anthropic-style tool_use content block."""
    __slots__ = ("type", "id", "name", "input")

    def __init__(self, id: str, name: str, input: dict):
        self.type = "tool_use"
        self.id = id
        self.name = name
        self.input = input


class _ShimUsage:
    __slots__ = ("input_tokens", "output_tokens")

    def __init__(self, input_tokens: int, output_tokens: int):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class _ShimResponse:
    """Anthropic-style response object wrapping a litellm completion."""
    __slots__ = ("content", "stop_reason", "usage", "model", "role")

    def __init__(self, content: list, stop_reason: str, usage: _ShimUsage, model: str):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = usage
        self.model = model
        self.role = "assistant"


def _anthropic_tools_to_openai(tools: list) -> list:
    """Translate Anthropic tool defs to OpenAI function-tool defs."""
    out = []
    for t in tools or []:
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {
                    "type": "object", "properties": {}, "required": [],
                },
            },
        })
    return out


def _block_type(block) -> str:
    if isinstance(block, dict):
        return block.get("type", "")
    return getattr(block, "type", "")


def _block_attr(block, name: str, default=None):
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)


def _anthropic_messages_to_openai(messages: list, system: str = "") -> list:
    """Translate Anthropic messages (which may contain content blocks and
    tool_result entries) into OpenAI chat-completions messages."""
    out: list = []
    if system:
        out.append({"role": "system", "content": system})

    for m in messages or []:
        role = m.get("role", "user")
        content = m.get("content", "")

        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        # Content is a list of blocks (Anthropic content-block form)
        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            for block in content:
                btype = _block_type(block)
                if btype == "text":
                    text_parts.append(_block_attr(block, "text", ""))
                elif btype == "tool_use":
                    import json as _json
                    tool_calls.append({
                        "id": _block_attr(block, "id", ""),
                        "type": "function",
                        "function": {
                            "name": _block_attr(block, "name", ""),
                            "arguments": _json.dumps(
                                _block_attr(block, "input", {}) or {}
                            ),
                        },
                    })
            msg: dict = {"role": "assistant"}
            if text_parts:
                msg["content"] = "\n".join(text_parts)
            else:
                msg["content"] = None
            if tool_calls:
                msg["tool_calls"] = tool_calls
            out.append(msg)
            continue

        if role == "user":
            text_parts = []
            for block in content:
                btype = _block_type(block)
                if btype == "tool_result":
                    tool_content = _block_attr(block, "content", "")
                    if isinstance(tool_content, list):
                        tool_content = "\n".join(
                            _block_attr(tc, "text", str(tc)) for tc in tool_content
                        )
                    out.append({
                        "role": "tool",
                        "tool_call_id": _block_attr(block, "tool_use_id", ""),
                        "content": str(tool_content),
                    })
                elif btype == "text":
                    text_parts.append(_block_attr(block, "text", ""))
            if text_parts:
                out.append({"role": "user", "content": "\n".join(text_parts)})
            continue

        out.append({"role": role, "content": str(content)})

    return out


_STOP_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "end_turn",
    "function_call": "tool_use",
}


class _LitellmAnthropicShim:
    """Drop-in replacement for `anthropic.Anthropic` exposing only the
    subset of the API used in this repo. Routes every call through
    litellm with the model picked by
    `claude_runner._get_litellm_model(task_type)` — i.e. through
    `stage_model_config` priority order."""

    def __init__(self, task_type: str, default_model: str = ""):
        self._task_type = task_type
        self._default_model = default_model
        self.messages = self  # `client.messages.create(...)` → `self.create(...)`

    def create(
        self,
        model: str | None = None,
        max_tokens: int = 4096,
        messages: list | None = None,
        system: str = "",
        temperature: float = 0.0,
        tools: list | None = None,
        **kwargs,
    ):
        import litellm

        from claude_runner import (
            _get_litellm_fallback,
            _get_litellm_model,
            _glm_kwargs,
            _safe_temperature,
        )

        # Re-resolve every call so live admin-panel changes in
        # `stage_model_config` take effect on the next request without
        # needing to recreate the shim.
        lm_model, lm_provider = _get_litellm_model(self._task_type)
        if not lm_model:
            raise RuntimeError(
                f"[shim] No model resolved for task_type={self._task_type}"
            )

        lm_messages = _anthropic_messages_to_openai(messages or [], system=system)

        # ── Watchdog timeout (Pillar B, 2026-05-15) ─────────────────
        # litellm passes `timeout` through to the underlying HTTP
        # client (httpx for Anthropic, boto3 for Bedrock). A network
        # deadlock on the LLM call WILL raise litellm.Timeout after
        # `timeout` seconds instead of hanging forever. Per-stage env
        # var override: SQ_WATCHDOG_<UPPER_TASK_TYPE>_S, else global
        # SQ_WATCHDOG_S, else default 900s (15min — way longer than
        # any healthy LLM call, observed max ~3min for complex
        # executor agent loops).
        import os as _os
        _watchdog_s = int(
            _os.getenv(f"SQ_WATCHDOG_{self._task_type.upper()}_S")
            or _os.getenv("SQ_WATCHDOG_S")
            or "900"
        )

        lm_kwargs: dict = {
            "model": lm_model,
            "max_tokens": max_tokens,
            # _safe_temperature pins Kimi K2 (any kimi-k2* incl.
            # kimi-k2.7-code) and Gemini-3 to temperature=1.0 — those
            # models 400 on any other value ("only 1 is allowed for this
            # model"). This direct openai_compatible path previously sent
            # the raw temperature, so a stage calling Kimi via
            # moonshot_direct with temperature!=1 would 400 on every call
            # (verified live 2026-06-13). Applying the same guard the
            # brain/quick_llm paths already use closes that gap.
            "temperature": _safe_temperature(lm_model, temperature),
            "messages": lm_messages,
            "stream": False,
            "timeout": _watchdog_s,
        }
        try:
            lm_kwargs.update(_glm_kwargs(lm_model, lm_provider, self._task_type))
        except Exception as _ek:
            print(
                f"[shim] _glm_kwargs({lm_model}, {lm_provider}) failed: {_ek}",
                flush=True,
            )

        if tools:
            lm_kwargs["tools"] = _anthropic_tools_to_openai(tools)
            lm_kwargs["tool_choice"] = "auto"

        # Walk the FULL `stage_model_config` chain on transient failures.
        # ── 2026-05-18 fix (Phase A: A2) ──
        # Pre-fix: one fallback hop. If priority 1 AND 2 both hit a
        # Bedrock blip at the same moment, the shim re-raised even
        # though priorities 3 + 4 were healthy. Now: loop over the
        # whole DB chain via repeated `_get_litellm_fallback`. Non-
        # transient errors (CapBlocked, validation, schema, auth) skip
        # the chain entirely — retrying with a different model can't
        # fix those.
        #
        # 2026-05-17: wrap the litellm call in cost.context.scope(stage=...)
        # so the cost row's metadata->>'stage' field is populated. Without
        # this scope, every shim call landed under `stage='unknown'` in
        # the admin cost views.
        from cost import context as _cost_ctx
        cur_model, cur_provider = lm_model, lm_provider
        last_err: Exception | None = None
        attempts = 0
        # Hard cap on chain walk — DB chains are typically 4 deep but
        # an operator could seed more; this avoids an infinite loop on
        # a misconfigured row that always errors.
        _MAX_CHAIN_ATTEMPTS = 8
        resp = None
        while attempts < _MAX_CHAIN_ATTEMPTS:
            attempts += 1
            lm_kwargs["model"] = cur_model
            # Re-pin temperature for the CURRENT model on every hop. The
            # chain can fall back from a temperature-0 model (e.g. glm-5)
            # onto Kimi K2 at a lower priority — Kimi 400s on any
            # temperature!=1, so the per-hop model change must re-derive
            # the safe temperature, not keep the original model's value.
            lm_kwargs["temperature"] = _safe_temperature(cur_model, temperature)
            try:
                lm_kwargs.update(_glm_kwargs(cur_model, cur_provider, self._task_type))
            except Exception:
                pass
            try:
                # ── 2026-05-25 explicit-charge (Option B) ──
                from cost.explicit_charge import (  # noqa: PLC0415
                    charge_completion,
                    mark_skip_hook_charge,
                )
                mark_skip_hook_charge(lm_kwargs)
                with _cost_ctx.scope(stage=self._task_type):
                    import time as _t_ac  # noqa: PLC0415
                    _t0_ac = _t_ac.perf_counter()
                    resp = litellm.completion(**lm_kwargs)
                    charge_completion(
                        kwargs=lm_kwargs,
                        resp=resp,
                        latency_ms=int(
                            (_t_ac.perf_counter() - _t0_ac) * 1000
                        ),
                    )
                break  # success
            except Exception as _err:
                last_err = _err
                err_name = type(_err).__name__
                err_str = str(_err)
                # CapBlocked is non-transient by design (Phase A fix #4) —
                # propagate immediately, the cap won't lift on retry.
                if err_name == "CapBlocked":
                    raise
                _is_transient = (
                    "Timeout" in err_name
                    or "ServiceUnavailable" in err_str
                    or "Throttling" in err_str
                    or "503" in err_str or "502" in err_str or "504" in err_str
                    or "RateLimit" in err_name
                    or "Overloaded" in err_str
                    or "ModelErrorException" in err_str
                    or "InternalServerError" in err_str
                )
                if not _is_transient:
                    raise
                fb_model, fb_provider = _get_litellm_fallback(cur_model, self._task_type)
                if not fb_model:
                    print(
                        f"[shim] chain exhausted after {attempts} attempts "
                        f"({cur_model} failed: {err_name}: {err_str[:100]}) — "
                        f"re-raising",
                        flush=True,
                    )
                    raise
                print(
                    f"[shim] {cur_model} failed ({err_name}: {err_str[:100]}); "
                    f"walking to {fb_model} (attempt {attempts}/{_MAX_CHAIN_ATTEMPTS})",
                    flush=True,
                )
                cur_model, cur_provider = fb_model, fb_provider
        if resp is None:
            # Hit attempt cap without success (or any single exception)
            # — re-raise the last error so the caller's outer handler
            # surfaces a real failure.
            if last_err is not None:
                raise last_err
            raise RuntimeError(
                f"[shim] chain walk completed {attempts} attempts but "
                f"never received a response for task_type={self._task_type}"
            )

        # ── Translate litellm response → Anthropic response ──
        choice = resp.choices[0]
        msg = choice.message

        content_blocks: list = []

        text = getattr(msg, "content", None) or ""
        if text:
            content_blocks.append(_ShimTextBlock(text))

        raw_tool_calls = getattr(msg, "tool_calls", None) or []
        for tc in raw_tool_calls:
            import json as _json
            fn = getattr(tc, "function", None)
            if not fn:
                continue
            name = getattr(fn, "name", "") or ""
            args_raw = getattr(fn, "arguments", "") or "{}"
            try:
                args = _json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
            except Exception:
                args = {}
            content_blocks.append(_ShimToolUseBlock(
                id=getattr(tc, "id", "") or "",
                name=name,
                input=args,
            ))

        if not content_blocks:
            content_blocks.append(_ShimTextBlock(""))

        finish_reason = getattr(choice, "finish_reason", "stop") or "stop"
        stop_reason = _STOP_REASON_MAP.get(finish_reason, "end_turn")

        usage_obj = getattr(resp, "usage", None)
        usage = _ShimUsage(
            input_tokens=int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage_obj, "completion_tokens", 0) or 0),
        )

        return _ShimResponse(
            content=content_blocks,
            stop_reason=stop_reason,
            usage=usage,
            model=lm_model,
        )


# ─────────────────────────────────────────────────────────────────────
# Public API (kept stable for ~25 call sites across the repo)
# ─────────────────────────────────────────────────────────────────────


def get_anthropic_client(task_type: str = "execution"):
    """Return (client, model_id, source) for an Anthropic-shape client.

    The "client" is the LiteLLM shim — every consumer that calls
    `client.messages.create(...)` gets routed through
    `stage_model_config` regardless of provider (Bedrock Claude, GLM,
    Qwen, DeepSeek, Moonshot, etc.). Model + provider are resolved at
    call time, not at construction time.

    Returns (None, None, None) only if the resolver itself fails to
    return a model — the emergency last-resort in
    `claude_runner._EMERGENCY_MODEL` should make that effectively
    impossible.
    """
    from claude_runner import _get_litellm_model

    lm_model, _lm_provider = _get_litellm_model(task_type)
    if not lm_model:
        return None, None, None

    shim = _LitellmAnthropicShim(task_type=task_type, default_model=lm_model)
    return shim, lm_model, "litellm_shim"


# Aliases retained because a handful of call sites historically went
# through these instead of `get_anthropic_client`. Both now resolve
# the same way — the OpenAI/Google "tier" branching was the main
# bypass we just removed.
def get_openai_client(task_type: str = "execution"):
    """Deprecated alias — every caller now flows through the shim
    regardless of provider. Returns the same triple as
    `get_anthropic_client`. The shim's `messages.create` API is the
    one downstream code expects."""
    return get_anthropic_client(task_type)


def get_google_client(task_type: str = "execution"):
    """Deprecated alias. See `get_openai_client` — same comment."""
    return get_anthropic_client(task_type)


def get_best_client(task_type: str = "execution"):
    """Deprecated alias. See `get_openai_client` — same comment."""
    return get_anthropic_client(task_type)


def call_llm(
    task_type: str,
    system: str,
    user_message: str,
    max_tokens: int = 4096,
) -> str:
    """Universal one-shot LLM call.

    Used for simple prompt → response calls (classifier, planner,
    metadata helpers). Routes through the shim → litellm →
    `stage_model_config`. Not for tool_use loops; those need the
    full shim API.
    """
    client, model, _ctype = get_anthropic_client(task_type)
    if client is None:
        raise RuntimeError(f"No LLM provider available for {task_type}")
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        temperature=0,
        system=system,
        messages=[{"role": "user", "content": user_message}],
    )
    blocks = resp.content or []
    return blocks[0].text if blocks else ""


def build_langchain_llm(task_type: str = "analysis"):
    """Build a LangChain LLM that routes through `stage_model_config`.

    Returns a `ChatLiteLLM` instance wrapping the resolved model. Every
    LangChain agent that previously instantiated `ChatAnthropic` /
    `ChatOpenAI` / `ChatGoogleGenerativeAI` directly now flows through
    the same DB-backed resolver.

    Raises ImportError if `langchain_community` isn't installed (which
    indicates the deploy is missing the dependency that backs the
    unified path).
    """
    from claude_runner import _get_litellm_model, _safe_temperature, model_out_limit

    lm_model, _lm_provider = _get_litellm_model(task_type)
    if not lm_model:
        raise RuntimeError(
            f"[api_client] No model resolved for task_type={task_type}"
        )

    from langchain_community.chat_models import ChatLiteLLM
    llm = ChatLiteLLM(
        model=lm_model,
        max_tokens=model_out_limit(lm_model),
        # ChatLiteLLM passes temperature straight to litellm — it does NOT
        # go through _LitellmAnthropicShim (which guards temperature for
        # the call_llm path). Kimi K2 thinking variants 400 on
        # temperature != 1.0, so pin here too. analysis/execution/metadata
        # all route through here and are Kimi-eligible.
        temperature=_safe_temperature(lm_model, 0),
    )
    print(
        f"[api_client] build_langchain_llm({task_type}) → ChatLiteLLM({lm_model})",
        flush=True,
    )
    return llm
