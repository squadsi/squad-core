"""v2/provider_adapter.py — Per-provider-kind LLM call adapters.

THE single place where each provider kind's quirks are encoded:

  * Cache strategy (Anthropic explicit ephemeral breakpoints; DeepSeek
    implicit server-side caching; everyone else: passthrough).
  * Tool-calling format (Anthropic native; OpenAI tools array — the
    only one open-weight Bedrock-Mantle vendors keep intact, per
    feedback_bedrock_mantle_for_open_models).
  * Response extraction (content vs reasoning_content vs
    provider_specific_fields, learned from GLM + DeepSeek-reasoner).
  * JSON mode (OpenAI/DeepSeek expose `response_format`; Anthropic is
    prompt-engineered).
  * Per-model temperature ceilings (Kimi K2 must be 1.0; Gemini-3
    floors at 1.0).
  * Output-token caps (Bedrock model-card values; DeepSeek 384K).
  * litellm wiring (prefix + api_base + api_key injection for direct
    providers).

The resolver in v2/stage_models.py looks up `llm_providers.kind` for
each row and returns the matching adapter via `get_adapter(kind)`.
Adding a new direct provider with an existing kind = 1 DB row, no
code change. Adding a new kind = 1 subclass below + a CHECK widening
in the next migration.

Phase A (this PR): the adapters expose the methods, but the heavy
substring-keyed helpers in claude_runner.py (`_safe_temperature`,
`_apply_anthropic_cache_breakpoints`, `model_out_limit`,
`_extract_response`) keep working unchanged — the adapters delegate
to them. This keeps blast radius small. Phase B moves those bodies
INTO the adapter classes; mechanical refactor, no behavior change.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

# ─────────────────────────────────────────────────────────────────────
# Provider row — the DB record an adapter is bound to. Filled by the
# resolver from one `llm_providers` row + cached for the request.
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProviderRow:
    provider_id: str
    kind: str
    api_base: Optional[str]
    api_key_env: str
    display_name: str = ""
    enabled: bool = True

    @property
    def api_key(self) -> str:
        """Resolve the API key from the env var the row points at.
        Returns empty string if unset — caller must check; the resolver
        skips rows whose creds aren't present (the chain walks past)."""
        return os.getenv(self.api_key_env, "") if self.api_key_env else ""


# ─────────────────────────────────────────────────────────────────────
# Base adapter — each kind subclass overrides only what's different.
# Defaults are the "OpenAI-compatible passthrough" behaviour: most
# generic OpenAI-style endpoints just work with these.
# ─────────────────────────────────────────────────────────────────────


class ProviderAdapter:
    """Contract every provider kind implements.

    Subclass = one kind. Instances are stateless and safe to cache;
    `get_adapter(kind)` returns the same singleton on every call.
    """

    kind: str = "openai_compatible"

    # ── Cache strategy ──────────────────────────────────────────────
    # 'anthropic_ephemeral' → explicit cache_control: ephemeral
    #                         breakpoints on system+user+tools+last-tool.
    # 'implicit_server_side' → no breakpoints; the vendor caches their
    #                         end automatically (DeepSeek's behaviour
    #                         per their docs — pricing has a cache_hit
    #                         row separate from the miss row).
    # 'none' → passthrough, no caching available.
    cache_strategy: str = "none"

    # ── Tool format ─────────────────────────────────────────────────
    # 'openai_tools' → OpenAI tools array, message.tool_calls in response.
    # 'anthropic_tools' → Anthropic tools array, content blocks in response.
    tool_format: str = "openai_tools"

    # ── JSON mode ───────────────────────────────────────────────────
    supports_json_mode: bool = True

    # ── Litellm routing ─────────────────────────────────────────────
    # Prefix the resolver prepends to model_id when building the
    # litellm `model=` string. None means "use as-is" (the row's
    # model_id is already qualified, e.g. `bedrock/us.anthropic.*`).
    litellm_prefix: Optional[str] = "openai"

    def build_kwargs(
        self,
        provider_row: ProviderRow,
        model: str,
        base_kwargs: dict[str, Any],
        task_type: str = "",
    ) -> dict[str, Any]:
        """Return extra kwargs to merge into the litellm call.
        Default: inject `api_base` + `api_key` from the row when the
        kind is direct-API (anything that isn't Bedrock). Subclasses
        override to add provider-specific extras (e.g.
        thinking-control, response_format)."""
        extras: dict[str, Any] = {}
        if provider_row.api_base:
            extras["api_base"] = provider_row.api_base
        api_key = provider_row.api_key
        if api_key:
            extras["api_key"] = api_key
        return extras

    def apply_cache_breakpoints(
        self,
        messages: list,
        tools: Optional[list],
        model: str,
    ) -> tuple[list, Optional[list]]:
        """Default: passthrough (no caching). Override per kind."""
        return messages, tools

    def normalize_tool_calls(self, message: Any) -> list[dict[str, Any]]:
        """Return a list of `{id, name, arguments}` dicts from one
        response message. Default: OpenAI tool_calls shape (works for
        DeepSeek, GLM-via-Mantle, Qwen-via-Mantle, anything OpenAI-
        compatible). Override in AnthropicConverseAdapter."""
        out: list[dict[str, Any]] = []
        for tc in (getattr(message, "tool_calls", None) or []):
            fn = getattr(tc, "function", None) or {}
            name = getattr(fn, "name", None) or (fn.get("name") if isinstance(fn, dict) else "") or ""
            args = getattr(fn, "arguments", None) or (fn.get("arguments") if isinstance(fn, dict) else "") or ""
            tc_id = getattr(tc, "id", None) or ""
            out.append({"id": tc_id, "name": name, "arguments": args})
        return out

    def extract_text(self, response: Any) -> str:
        """Pull text out of one litellm response. Default handles:
          1. `choices[0].message.content`
          2. `choices[0].message.reasoning_content` (GLM + DeepSeek-reasoner)
          3. `choices[0].message.provider_specific_fields.reasoning_content`
        Returns empty string if nothing usable is present."""
        try:
            text = response.choices[0].message.content or ""
            if text:
                return text
        except (AttributeError, IndexError, TypeError):
            pass
        try:
            raw = response.to_dict()
            choices = raw.get("choices", [{}])
            msg = choices[0].get("message", {}) if choices else {}
            rc = msg.get("reasoning_content", "")
            if not rc:
                rc = (
                    msg.get("provider_specific_fields", {}) or {}
                ).get("reasoning_content", "")
            return rc or ""
        except (AttributeError, IndexError, TypeError, KeyError):
            return ""

    def json_mode_kwargs(self) -> dict[str, Any]:
        """Kwargs to merge when the caller wants JSON-only output.
        Default: OpenAI/DeepSeek `response_format=json_object`.
        Anthropic returns {} — it's prompt-engineered there."""
        if self.supports_json_mode:
            return {"response_format": {"type": "json_object"}}
        return {}

    def safe_temperature(self, model: str, temperature: float) -> float:
        """Per-model temperature ceiling. Phase A delegates to the
        existing `_safe_temperature` in claude_runner so behavior is
        byte-identical. Phase B will move the per-model rules into
        adapter subclasses."""
        try:
            from claude_runner import _safe_temperature
            return _safe_temperature(model, temperature)
        except Exception:
            return temperature

    def max_output_tokens(self, model: str) -> int:
        """Per-model output cap. Default: 8192 — a safe floor for
        chat models. Override in BedrockConverseAdapter to read from
        the model-card table in claude_runner.model_out_limit."""
        return 8192

    def is_transient_error(self, exc: BaseException) -> bool:
        """Reuses the central transient classifier; adapters can
        override if they need provider-specific quirks (e.g. DeepSeek
        returns 429 for soft-rate-limit, which is already covered by
        the central `RateLimit` substring match)."""
        try:
            from claude_runner import _is_transient_llm_error
            return _is_transient_llm_error(exc)
        except Exception:
            return False


# ─────────────────────────────────────────────────────────────────────
# kind=bedrock — Anthropic + Amazon models via Converse endpoint.
# Cache: explicit ephemeral breakpoints. Tools: Anthropic native.
# ─────────────────────────────────────────────────────────────────────


class BedrockConverseAdapter(ProviderAdapter):
    kind = "bedrock"
    cache_strategy = "anthropic_ephemeral"
    tool_format = "anthropic_tools"
    supports_json_mode = False  # Anthropic Bedrock: prompt-engineered JSON
    litellm_prefix = "bedrock"

    def build_kwargs(self, provider_row, model, base_kwargs, task_type=""):
        # Bedrock uses SigV4 — no api_base / api_key needed at the
        # litellm level (boto3 reads AWS_ACCESS_KEY_ID/SECRET from env).
        return {}

    def apply_cache_breakpoints(self, messages, tools, model):
        """Delegate to the existing battle-tested cache logic in
        v2/agents/unified.py. Phase B will move that body here."""
        try:
            from v2.agents.unified import (
                _apply_anthropic_cache_breakpoints as _apply_msgs,
            )
            from v2.agents.unified import (
                _apply_anthropic_cache_to_tools as _apply_tools,
            )
            messages = _apply_msgs(messages, model, tools=tools)
            if tools:
                tools = _apply_tools(tools, model)
        except Exception:
            # Cache breakpoint insertion is best-effort — a failure
            # here must NOT break the call; we just lose the savings.
            pass
        return messages, tools

    def max_output_tokens(self, model: str) -> int:
        try:
            from claude_runner import model_out_limit
            return model_out_limit(model)
        except Exception:
            return 8192

    def json_mode_kwargs(self) -> dict[str, Any]:
        # Anthropic Bedrock: JSON via prompt engineering, not a flag.
        return {}


# ─────────────────────────────────────────────────────────────────────
# kind=bedrock_mantle — open-weight models (GLM/Kimi/DeepSeek/Qwen/
# Gemma) on AWS's OpenAI-compatible bedrock-mantle endpoint. Required
# for these vendors because Bedrock-Converse drops their tool calls.
# Cache: none (Mantle doesn't expose Anthropic's cache_control; the
# underlying models don't cache server-side the way DeepSeek-direct
# does either).
# ─────────────────────────────────────────────────────────────────────


class BedrockMantleAdapter(ProviderAdapter):
    kind = "bedrock_mantle"
    cache_strategy = "none"
    tool_format = "openai_tools"
    supports_json_mode = True
    litellm_prefix = "bedrock_mantle"

    def build_kwargs(self, provider_row, model, base_kwargs, task_type=""):
        # Mantle uses bearer auth via BEDROCK_MANTLE_API_KEY in env;
        # litellm reads it directly from os.environ when the provider
        # prefix is `bedrock_mantle`. No injection needed.
        return {}

    def max_output_tokens(self, model: str) -> int:
        try:
            from claude_runner import model_out_limit
            return model_out_limit(model)
        except Exception:
            return 8192


# ─────────────────────────────────────────────────────────────────────
# kind=openai_compatible — direct API endpoints that speak the
# OpenAI chat-completions protocol. DeepSeek-direct, Together,
# Groq, Fireworks, etc. all fit here. The DB row supplies api_base
# + api_key_env; litellm routes via the `openai/` prefix.
# ─────────────────────────────────────────────────────────────────────


class OpenAICompatibleAdapter(ProviderAdapter):
    kind = "openai_compatible"
    # DeepSeek caches server-side automatically — their pricing has a
    # separate cache-hit rate. No client-side breakpoints needed; we
    # just track the cache-hit token count from the response usage.
    # Other OpenAI-compatible vendors that don't cache server-side
    # still get 'implicit_server_side' here because the adapter does
    # nothing to messages either way — the strategy is informational.
    cache_strategy = "implicit_server_side"
    tool_format = "openai_tools"
    supports_json_mode = True
    litellm_prefix = "openai"

    def max_output_tokens(self, model: str) -> int:
        """The model's listed output cap (model_presets/models.json or
        SQ_MODELS_FILE — e.g. DeepSeek V4: 384K), not a guess from its
        name; the conservative 8192 for models not in the list."""
        import model_capabilities as _mcap  # noqa: PLC0415
        return _mcap.max_output_tokens(model, default=8192) or 8192


# ─────────────────────────────────────────────────────────────────────
# kind=anthropic_direct — Anthropic's hosted API (api.anthropic.com).
# Same cache + JSON + tool-format semantics as Bedrock Converse but
# the wire protocol goes through litellm's `anthropic/` prefix. Kept
# disabled by default; activate when an operator inserts the row.
# ─────────────────────────────────────────────────────────────────────


class AnthropicDirectAdapter(ProviderAdapter):
    kind = "anthropic_direct"
    cache_strategy = "anthropic_ephemeral"
    tool_format = "anthropic_tools"
    supports_json_mode = False
    litellm_prefix = "anthropic"

    def apply_cache_breakpoints(self, messages, tools, model):
        try:
            from v2.agents.unified import (
                _apply_anthropic_cache_breakpoints as _apply_msgs,
            )
            from v2.agents.unified import (
                _apply_anthropic_cache_to_tools as _apply_tools,
            )
            messages = _apply_msgs(messages, model, tools=tools)
            if tools:
                tools = _apply_tools(tools, model)
        except Exception:
            pass
        return messages, tools

    def json_mode_kwargs(self) -> dict[str, Any]:
        return {}


# ─────────────────────────────────────────────────────────────────────
# Registry — singletons keyed by kind. Modules import `get_adapter`
# and call methods on the returned instance.
# ─────────────────────────────────────────────────────────────────────


_ADAPTERS: dict[str, ProviderAdapter] = {
    "bedrock": BedrockConverseAdapter(),
    "bedrock_mantle": BedrockMantleAdapter(),
    "openai_compatible": OpenAICompatibleAdapter(),
    "anthropic_direct": AnthropicDirectAdapter(),
}


def get_adapter(kind: str) -> ProviderAdapter:
    """Return the adapter for one provider kind.
    squad-core: an unknown kind is a configuration error, reported clearly
    (no silent guess). Valid kinds: bedrock, bedrock_mantle,
    openai_compatible, anthropic_direct."""
    ad = _ADAPTERS.get(kind)
    if ad is None:
        raise ValueError(f"unknown provider kind {kind!r}; expected one of {sorted(_ADAPTERS)}")
    return ad


def adapter_for_provider_id(provider_id: str) -> tuple[Optional[ProviderRow], Optional[ProviderAdapter]]:
    """Read the row for `provider_id` from llm_providers and return
    (row, adapter). Returns (None, None) when the row is missing,
    disabled, or the table doesn't exist yet (pre-migration boot).
    Result is intentionally NOT cached here — the cache lives in
    v2/stage_models so admin edits propagate within the 60s TTL."""
    if not provider_id:
        return None, None
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT provider_id, kind, api_base, api_key_env, "
                "       display_name, enabled "
                "FROM llm_providers WHERE provider_id = %s",
                (provider_id,),
            )
            row = cur.fetchone()
    except Exception:
        return None, None
    if not row or not row.get("enabled", True):
        return None, None
    pr = ProviderRow(
        provider_id=row["provider_id"],
        kind=row["kind"] or "openai_compatible",
        api_base=row.get("api_base"),
        api_key_env=row["api_key_env"] or "",
        display_name=row.get("display_name") or "",
        enabled=bool(row.get("enabled", True)),
    )
    return pr, get_adapter(pr.kind)
