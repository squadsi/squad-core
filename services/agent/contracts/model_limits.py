"""
contracts/model_limits.py — per-model max-output-token caps.

Pure and dependency-free (substring lookups over hardcoded, doc-verified
values) so the API edge can read a model's output cap WITHOUT importing the
Core (claude_runner). Moved here from claude_runner.py, which now re-exports
both names so its many importers and internal call sites keep working.

⚠️ Every value is from the OFFICIAL AWS Bedrock / vendor model card. Do NOT
guess — fetch the card and read "Max output tokens". (See the incident notes
in model_out_limit's docstring.)
"""


def model_out_limit(model: str) -> int:
    """Maximum response tokens for a Bedrock-hosted model.

    All LLM traffic is Bedrock (see memory: feedback_bedrock_only); the
    model id we receive carries the underlying vendor in its name
    (`bedrock/zai.glm-5`, `bedrock/us.anthropic.claude-sonnet-4-6`, etc.)
    so we can pick the right per-vendor cap by substring match.

    ── Source of truth ──
    Every value below is from the OFFICIAL AWS Bedrock model card on
    docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html
    (verified 2026-05-16 against 41 model cards). Do NOT guess values
    — when adding a new model, fetch its model card and read the
    "Max output tokens" line.

    ── Most specific match wins ──
    Patterns are checked in order; first match returns. Put model-
    family-specific entries BEFORE vendor-wildcard entries so newer
    or larger models override the family fallback.

    ── 2026-05-16 incident ──
    Pre-fix the fallback was 8192 and Qwen wasn't recognized → planner
    LLM hit exactly 8192 output_tokens 4 retries in a row, all
    degeneration-loop garbage (`ProviderProviderProvider...`). Customer's
    todo 0 was abandoned. Even after expanding the lookup, the original
    update used GUESSED values for Qwen / DeepSeek / Nova — got pushed
    back hard by founder ("must be updated based on docs not by your
    stupid opinions"). This rewrite uses ONLY values verified against
    the model cards.
    """
    _m = (model or "").lower()

    # ── 2026-06-10: Bedrock Mantle hard cap ────────────────────────
    # Mantle-hosted open-weight models cap output at 163840 regardless
    # of the vendor's native cap. deepseek.v3.2 on Mantle 400'd with
    # "'max_tokens' (384000) exceeds model max (163840)" because the
    # DeepSeek branch below returns 384000 (the DIRECT-API cap). When
    # the model id is the Mantle-prefixed form, clamp the whole
    # function's result to Mantle's ceiling. Native deepseek_direct
    # ids ("openai/deepseek-v4-pro") are unaffected.
    _MANTLE_CAP = 163840
    if _m.startswith("bedrock_mantle/") or "bedrock_mantle" in _m:
        return min(_MANTLE_CAP, _model_out_limit_uncapped(_m))

    return _model_out_limit_uncapped(_m)


def _model_out_limit_uncapped(_m: str) -> int:
    """Per-vendor output cap by model-name substring. Wrapped by
    model_out_limit which applies the Bedrock-Mantle clamp."""
    # ── Anthropic Claude — most-specific FIRST ─────────────────────
    # Sonnet 5 (launched 2026-06-30): 128K max output, 1M context.
    # Adaptive thinking is ALWAYS ON and cannot be disabled — verified on
    # the AWS Bedrock model card 2026-07-06
    # (model-card-anthropic-claude-sonnet-5: "Max output tokens: 128K",
    # "Reasoning: Supported (adaptive thinking is always on ...)"). That
    # always-on thinking is WHY it rejects temperature != 1 AND why the
    # 8000 fallback default STARVED it: reasoning ate the whole budget →
    # the submit_spec tool-call truncated at out_tokens=8000 every call →
    # 3 repair re-runs → 10.7-min spec_gen (spec_1446a7c2, 2026-07-06).
    # This is the identical class to the Kimi K2.7 16K-starvation incident
    # (2026-06-13, spec_34fd). MUST sit ABOVE the "sonnet-4" line — both
    # contain the "sonnet-" stem, and we want 5 matched before the 4 fam.
    if "sonnet-5" in _m:
        return 128000
    # Claude 5.5 family (launched 2026-10-07): Haiku 5.5 and Opus 5.5 — 128K
    # max output, 1M context, adaptive thinking ON by default — verified
    # 2026-10-27 on the AWS Bedrock model card
    # (model-card-anthropic-claude-haiku-5-5: "Max output tokens: 128K") and
    # Anthropic's models overview ("Max output 128K tokens" for Opus 5.5 /
    # Sonnet 5.5 / Haiku 5.5). Before this, "haiku-5" fell through to the
    # 8000 unknown default: the metadata-stage plan draft (initiative.plan)
    # hit output_tokens == 8000 on BOTH attempts — thinking ate the budget,
    # the JSON was cut mid-string → "plan draft empty" (2026-10-27).
    # MUST sit above the haiku-4 / opus-4 lines.
    if "haiku-5" in _m or "opus-5" in _m:
        return 128000
    if "opus-4-7" in _m or "opus-4-6" in _m:
        return 128000
    if "opus-4-5" in _m:
        return 64000
    if "opus-4-1" in _m:
        return 32000
    if (
        "sonnet-4-6" in _m or "sonnet-4-5" in _m or "sonnet-4" in _m
        or "haiku-4-5" in _m or "haiku-4" in _m
    ):
        return 64000
    if "claude-3-5-haiku" in _m or "claude-3.5-haiku" in _m:
        return 8000
    if "claude-3-haiku" in _m or "claude-haiku-3" in _m:
        return 4000

    # ── Z.AI GLM ───────────────────────────────────────────────────
    if "glm-5" in _m:
        return 128000  # 128K per model card (NOT 131072)
    if "glm-4-7" in _m or "glm-4.7" in _m:
        return 4000  # GLM 4.7 + 4.7-Flash both 4K despite 200K context

    # ── Qwen — model card values (NOT 32K guess) ───────────────────
    if "qwen3-coder-next" in _m or "qwen3-coder-480b" in _m or "qwen3-coder-30b" in _m:
        return 16000
    if "qwen3-next-80b" in _m or "qwen3-235b" in _m or "qwen3-32b" in _m:
        return 8000
    if "qwen" in _m:
        return 8000  # conservative family default — verify before raising

    # ── DeepSeek (native API only — never Bedrock per founder rule) ─
    # Source: https://api-docs.deepseek.com/quick_start/pricing/
    # Verified 2026-05-26 via direct fetch:
    #   • deepseek-v4-pro   — 1M context, MAXIMUM 384K output
    #   • deepseek-v4-flash — 1M context, MAXIMUM 384K output
    #   • deepseek-chat / deepseek-reasoner — deprecated aliases for
    #     v4-flash (non-thinking and thinking modes respectively),
    #     same 384K output cap.
    # Earlier guesses of 8K/64K here were wrong by ~48× — caught by
    # founder via the actual docs URL, fixed against the source not
    # speculation (per [[feedback_verify_before_ranking]]).
    if "deepseek" in _m:
        return 384000

    # ── Amazon Nova — Nova 2 Lite is 64K, legacy v1 series is 5K ───
    if "nova-2-lite" in _m or "nova-2" in _m:
        return 64000
    if "nova-premier" in _m:
        return 25000
    if "nova-pro" in _m or "nova-lite" in _m or "nova-micro" in _m:
        return 5000
    if "nova" in _m:
        return 5000

    # ── Moonshot Kimi ──────────────────────────────────────────────
    # K2.7-code: 256K context (262144, verified live via /models +
    # max_tokens probe 2026-06-13). Moonshot's documented default
    # max_tokens is 32K and the only hard ceiling is the context window
    # (the API accepts max_tokens up to ~262K − prompt). K2.7 is a
    # THINKING model that spends a large share of output on
    # reasoning_content before the answer/tool-call — the old blanket
    # 16K (a K2.5-era value) STARVED it: thinking ate the budget, the
    # answer truncated/emptied, the planner couldn't commit → empty-plan
    # / refusal failures (spec_34fd..., 2026-06-13). Raise K2.7 to 128K
    # (same tier as glm-5; leaves >130K of the 262K context for the
    # prompt). Older K2.5 / K2-thinking stay at 16K (their real cap).
    if "kimi-k2-5" in _m or "kimi-k2.5" in _m or "kimi-k2-thinking" in _m:
        return 16000
    if "kimi-k2-7" in _m or "kimi-k2.7" in _m or "kimi-k2-6" in _m or "kimi-k2.6" in _m:
        return 128000
    if "kimi" in _m:
        return 32000  # unknown future Kimi — Moonshot's documented default, not the stale 16K

    # ── MiniMax ────────────────────────────────────────────────────
    if "minimax-m2" in _m:
        return 8000

    # ── Meta Llama ─────────────────────────────────────────────────
    if "llama4-maverick" in _m or "llama4-scout" in _m or "llama-4-maverick" in _m or "llama-4-scout" in _m:
        return 8000
    if "llama-3-3" in _m or "llama3-3" in _m or "llama-3.3" in _m:
        return 4000
    if "llama" in _m:
        return 4000

    # ── Mistral ────────────────────────────────────────────────────
    if "magistral-small" in _m:
        return 40000
    if "mistral-large-3" in _m or "devstral-2-123b" in _m or "devstral-2" in _m:
        return 32000

    # ── Google Gemma ───────────────────────────────────────────────
    if "gemma-3" in _m or "gemma3" in _m:
        return 8000

    # ── OpenAI GPT-OSS (open-weights via Bedrock) ──────────────────
    if "gpt-oss-120b" in _m or "gpt-oss-20b" in _m:
        return 16000

    # ── NVIDIA Nemotron ────────────────────────────────────────────
    if "nemotron-super-3-120b" in _m or "nemotron-3-super" in _m:
        return 32000
    if "nemotron-nano-3-30b" in _m or "nemotron" in _m:
        return 8000

    # ── xAI Grok (direct api.x.ai/v1 + Bedrock Mantle) ─────────────
    # Grok 4.5 (direct, api.x.ai/v1; verified 2026-07-09): 500K context,
    # reasoning always on — same starvation risk as 4.3, so it gets the
    # full 131072 output cap, never the 8000 unknown-model default.
    # Grok 4.3 (launched 2026-06-15): 1M context, max_completion_tokens
    # 131072. Reasoning is ALWAYS on (configurable none/low/medium/high,
    # default low) — verified on the AWS Bedrock model card 2026-07-07.
    # Like every always-on-thinking model (kimi-k2.7, sonnet-5), a small
    # cap would let reasoning starve the answer, so give it the full
    # 131072 (the Mantle clamp of 163840 leaves it untouched). MUST sit
    # above any short vendor default.
    if "grok-4-5" in _m or "grok-4.5" in _m:
        return 131072
    if "grok-4-3" in _m or "grok-4.3" in _m:
        return 131072
    if "grok" in _m:
        return 131072  # unknown future Grok — reasoning model, verify on raise

    # ── Unknown — conservative default ─────────────────────────────
    # 8K matches the smallest published Bedrock model output cap
    # outside the legacy Claude 3 Haiku (4K). Stops a misclassified
    # model from being given a wildly wrong budget. Update this
    # function explicitly when a new model is added.
    return 8000
