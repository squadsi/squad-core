"""Bedrock + LiteLLM model pricing (cents per 1M tokens).

Source: AWS Bedrock pricing pages, current as of 2026-Q2. Update when AWS
publishes new tiers. All values are CENTS PER 1M TOKENS.

Cache pricing for Anthropic models (per their docs):
  - cache_read:  10% of input price (cheap)
  - cache_write: 125% of input price (one-time write surcharge)

NOTE on Bedrock Marketplace models (qwen, glm, deepseek, gemma):
  These prices come from the AWS Bedrock Marketplace seller, not the
  standard Bedrock pricing page. Entries marked `# OPERATOR_VERIFY`
  are best-effort estimates and may be off by 2-3x — confirm in the
  AWS console before trusting admin-dashboard $ figures for them.
"""
from __future__ import annotations

from typing import Optional

# (input_cents_per_1m, output_cents_per_1m)
# Prices are in CENTS per 1,000,000 tokens. e.g. 300 = $3.00 per 1M.
_PRICING: dict[str, tuple[int, int]] = {
    # ── Anthropic API direct (provider anthropic_api, litellm id «anthropic/claude-…») ──
    # Vendor list prices (platform.claude.com pricing, fetched 2026-12-22): Sonnet 5.6 / 5.5 $2 / $10, Opus 5.6 / 5.5
    # $4 / $20, Haiku 5.5 $0.10 / $0.50 (<= 100K prompt). FIRST so they win over the Bedrock keys below, which never
    # matched the direct «anthropic/claude-…» ids (those calls were booked at the $3 / $15 unknown-model default).
    "claude-sonnet-5-6":                                (200, 1000),
    "claude-opus-5-6":                                  (400, 2000),
    "claude-sonnet-5-5":                                (200, 1000),
    "claude-opus-5-5":                                  (400, 2000),
    "claude-haiku-5-5":                                 (10,  50),
    # ── Anthropic via Bedrock (verified standard Bedrock pricing) ────
    "anthropic.claude-sonnet-4-20250514-v1:0":          (300, 1500),
    "anthropic.claude-sonnet-4-5-20250929-v1:0":        (300, 1500),
    "anthropic.claude-sonnet-4-6":                      (300, 1500),
    # Sonnet 5 (launched 2026-06-30). Rates refined 2026-07-14 from the
    # founder's CUMULATIVE Bedrock-Marketplace bill through 07-13 ($56.64,
    # much larger sample than the 07-09 invoice): input $2.20/1M (NOT the
    # $2.00 list price — the ~10% marketplace markup applies to input
    # too), output $11.00, cache read $0.22 (exactly 10% × input), cache
    # write $2.75 (exactly 125% × input). The internal consistency of the
    # standard 10%/125% multipliers against $2.20 is what pinned the input
    # correction — 073's rates never satisfied them against any input.
    # Per-model cache read/write rates live in the DB `model_pricing` row
    # (migration 074); cost_dollars reads them there and only falls back
    # to 10%/125% of input when the row is absent. Substring matcher is
    # first-match-wins, but "sonnet-5" shares no substring with the
    # sonnet-4 ids, so its position among the Anthropic keys is safe.
    # ── NOTE / FOLLOW-UP ─────────────────────────────────────────────
    # The marketplace markup very likely applies to the OTHER Anthropic-
    # on-Bedrock models too; only sonnet-5 has a confirmed bill. Do NOT
    # guess the others' rates — revisit when their invoices land.
    # Sonnet 5.5 / Opus 5.5 — OFFICIAL prices from the owner (2026-10-27),
    # all four components in _FULL_RATES below (no prompt-size tier given).
    # Sonnet 5.5 MUST stay ABOVE "anthropic.claude-sonnet-5": that key is a
    # substring of "claude-sonnet-5-5", so before this entry Sonnet 5.5 was
    # booked at Sonnet 5's $2.20/$11 marketplace rate; Opus 5.5 had no entry
    # and fell back to the $3/$15 default.
    "anthropic.claude-sonnet-5-5":                      (200, 1000),
    "anthropic.claude-opus-5-5":                        (400, 2000),
    "anthropic.claude-sonnet-5":                        (220, 1100),
    # Haiku 4.5 list price $1 / $5 (was $0.80 / $4, the Haiku 3.5 rate — cost
    # verify 2026-11-10). The `us.` CRIS id (+10%) is in _FULL_RATES below.
    "anthropic.claude-haiku-4-5-20251001":              (100, 500),
    # Haiku 5.5 — OFFICIAL price from the owner (2026-10-27): $0.10 in /
    # $0.50 out, cache read $0.01, cache write $0.125 for prompts <= 100K
    # tokens; x5 above 100K (see _FULL_RATES / _PRICE_TIERS below). Before
    # this entry it fell back to the $3/$15 unknown-model default (~30x over).
    "anthropic.claude-haiku-5-5":                       (10,  50),
    # Opus 4.5 was seeded in db.py:1227 but missing from this table —
    # substring matcher couldn't find it inside the "opus-4-7" entry,
    # so every Opus 4.5 call rounded down to Sonnet pricing → 5×
    # undercount (real price is $15/$75 per 1M, default is $3/$15).
    # Fixed 2026-05-18.
    "anthropic.claude-opus-4-5":                        (1500, 7500),
    "anthropic.claude-opus-4-7":                        (1500, 7500),

    # ── Amazon Nova (verified standard Bedrock pricing) ──────────────
    "amazon.nova-micro":                                (4,   14),
    "amazon.nova-lite":                                 (6,   24),
    "amazon.nova-pro":                                  (80,  320),

    # ── Amazon Titan embeddings (verified, output is free) ───────────
    "amazon.titan-embed-text-v2:0":                     (2,   0),     # $0.02/M in, output free
    "amazon.titan-embed-text-v1":                       (10,  0),     # legacy v1, $0.10/M
    "amazon.titan-embed-g1-text-02":                    (2,   0),

    # ── Bedrock Marketplace — OPERATOR_VERIFY in AWS console ─────────
    # Qwen (Alibaba). Marketplace SKUs, vary by region; below are
    # best-effort estimates based on equivalent OpenRouter / Alibaba
    # pricing.
    "qwen.qwen3-next-80b-a3b":                          (40,  120),   # OPERATOR_VERIFY
    # Bedrock Mantle us-east-1 (our region) $0.50 / $1.20 (AWS Bedrock pricing,
    # cost verify 2026-11-10; eu-west-1 would be $0.60 / $1.44). Was $0.40 in.
    "qwen.qwen3-coder-next":                            (50,  120),
    "qwen.qwen3-coder-30b-a3b-v1:0":                    (20,  60),    # OPERATOR_VERIFY
    "qwen.qwen3-32b-v1:0":                              (20,  60),    # OPERATOR_VERIFY
    "qwen.qwen3-vl-235b-a22b":                          (80,  240),   # OPERATOR_VERIFY

    # Zhipu GLM family — Marketplace (Bedrock-Mantle), prices vary
    "zai.glm-5":                                        (50,  200),   # OPERATOR_VERIFY (legacy guess)
    "zai.glm-4.7":                                      (40,  160),   # OPERATOR_VERIFY
    "zai.glm-4.7-flash":                                (20,  80),    # OPERATOR_VERIFY
    # GLM-4.7 / GLM-4.5-Flash native (zhipu_direct): mirror the live
    # model_pricing rows (2026-10-27). Both are in stage_model_config and
    # had no static entry, so they were booked at the $3/$15 fallback.
    # GLM-4.5-Flash is Zhipu's free tier ($0/$0). Bare keys: the "zai."
    # entries above are not substrings of "glm-4.7".
    "glm-4.5-flash":                                    (0,   0),
    "glm-4.7":                                          (50,  150),
    # Zhipu GLM native — open.bigmodel.cn (zhipu_direct provider).
    # Distinct from the `zai.*` marketplace prices above — native API
    # is what the brain hits when stage_model_config picks
    # provider_id='zhipu_direct'. Pre-2026-06-02 the unprefixed key
    # was missing so the cost meter (which doesn't thread provider_id)
    # logged `[pricing] unknown model 'openai/glm-5'` per call and
    # fell back to Sonnet $3/$15 — inflating GLM-routed spec_gen costs
    # by ~10x in admin reports. Matches db.py:1328 zhipu_direct seed.
    # GLM-5.2 native (2026-06-13 release). Verified from z.ai docs +
    # OpenRouter: $1.40/M in, $4.40/M out (cached input ~$0.26/M). MUST stay
    # ABOVE the bare `glm-5` key — the matcher is first-substring-wins and
    # "glm-5.2" contains "glm-5", so without this it would misprice as
    # GLM-5 ($1.00/$3.00) and undercount cost. Output cap (128K) is already
    # correct via model_out_limit's `glm-5` branch.
    "glm-5.2":                                          (140, 440),   # GLM-5.2 native
    "glm-5.1":                                          (100, 300),   # GLM-5.1 native
    "glm-5-turbo":                                      (30,  100),   # GLM-5-turbo native
    "glm-5":                                            (100, 300),   # GLM-5 native — KEEP AFTER glm-5.1/glm-5.2/glm-5-turbo (substring matcher uses first match)
    "glm-4-plus":                                       (50,  150),   # GLM-4-plus native

    # Moonshot Kimi via Bedrock-Mantle. The "moonshotai." prefix is
    # what Bedrock-Mantle emits (different from "moonshot.kimi-k2-*"
    # below). Pre-2026-05-25 these fell through to the Sonnet default
    # ($3/$15), inflating admin cost reports for every Kimi K2.5 call
    # by 2× — observed in live logs as
    # `[pricing] unknown model 'moonshotai.kimi-k2.5' — falling back
    # to Sonnet pricing`. Real rate matches the bedrock_mantle
    # model_pricing seed in db.py:1328.
    "moonshotai.kimi-k2.5":                             (150, 600),   # Kimi K2.5 (matches bedrock_mantle row)
    "moonshotai.kimi-k2-thinking":                      (150, 600),   # Kimi K2 thinking
    "moonshot.kimi-k2-thinking":                        (150, 600),   # legacy id (no -ai. prefix)
    # Direct API (moonshot.ai) — same model family, different ids.
    "kimi-k2.5":                                        (150, 600),
    "kimi-k2.6":                                        (150, 600),
    # K2.7 (incl. -code + -highspeed). Real Moonshot rate CONFIRMED
    # 2026-06-22 ($0.95 in / $4.00 out per 1M; platform.kimi.ai +
    # tokencost). Was a (150,600) K2.6-copy placeholder over-reporting
    # ~1.5×; before that it fell through to Sonnet ($3/$15) → ~10× off.
    "kimi-k2.7-code":                                   (95,  400),
    "kimi-k2.7-code-highspeed":                         (95,  400),   # same API contract; highspeed price unpublished — mirrors standard, refresh on invoice
    "kimi-k2.7":                                        (95,  400),
    "moonshot-v1-8k":                                   (20,  40),
    "moonshot-v1-32k":                                  (30,  60),
    "moonshot-v1-128k":                                 (60,  120),

    # DeepSeek (Bedrock-hosted, lower than Marketplace via AWS rebate)
    "deepseek.v3.2":                                    (27,  110),   # OPERATOR_VERIFY
    "deepseek-r1":                                      (135, 540),   # standard Bedrock pricing

    # DeepSeek (direct API). Source:
    # https://api-docs.deepseek.com/quick_start/pricing/ (2026-05-31).
    # Cache-hit pricing is on the input side; we don't track it in
    # this static table — `cache_read_per_1m_usd` lives in the DB
    # `model_pricing` table instead, accessed via the provider_id
    # path above. These bare-id entries are the substring fallback
    # for callers that don't yet pass provider_id.
    "deepseek-v4-flash":                                (14,  28),
    # deepseek-v4-pro: the 75%-off promo ended. OFF-PEAK list $0.66 / $1.98
    # (cache hit $0.022, DB row); PEAK (Mon–Fri 01–04 + 06–10 UTC) is 2x —
    # applied by the meter at booking time, see _PEAK_PRICING (docshaiku 2026-11-11).
    "deepseek-v4-pro":                                  (66,  198),

    # ── xAI Grok ────────────────────────────────────────────────────
    # Grok 4.5: $2.00 in / $6.00 out per 1M (xAI direct API, api.x.ai/v1,
    # verified 2026-07-09). Cached input is ~$0.20/1M — exact only when a
    # `model_pricing` DB row supplies cache_read_per_1m_usd=0.20; without
    # it the non-Anthropic 20% fallback applies. Routed via the
    # `xai_direct` provider (openai-compatible), NOT Bedrock. `grok-4.5`
    # is not a substring of `grok-4.3`, so first-match order is safe.
    "grok-4.5":                                         (200, 600),
    # Grok 4.3: $1.25 in / $2.50 out per 1M (AWS Bedrock pricing page,
    # verified 2026-07-07). Cached input is $0.20/1M — exact only when a
    # `model_pricing` DB row supplies cache_read_per_1m_usd=0.20; without
    # it the non-Anthropic 20% fallback ($0.25/1M) applies. `grok-4.3`
    # substring matches the mantle id `bedrock_mantle/xai.grok-4.3`.
    "grok-4.3":                                         (125, 250),
    "deepseek-chat":                                    (14,  28),    # alias → v4-flash
    "deepseek-reasoner":                                (14,  28),    # alias → v4-flash

    # Google Gemma on Bedrock Marketplace
    "google.gemma-3-27b-it":                            (20,  40),    # OPERATOR_VERIFY
}

# Fallback when we don't recognize a model — use Sonnet pricing so we
# never under-report. Worst case we over-charge our internal ledger;
# customer never sees this anyway. The pricing-table audit below logs
# every miss so operators know which models to add.
_DEFAULT = (300, 1500)


# ── Full static rates + prompt-size tiers (2026-10-27) ──────────────────
# Some models have an official price for ALL FOUR components and/or a price
# that depends on the request's prompt size. Both tables use the same
# first-substring-wins keys as _PRICING. Values are CENTS per 1M tokens:
# (input, output, cache_read, cache_write).
#
# _FULL_RATES: the <= threshold rates. When a model is here, these win over
#   the DB cache rates and the 10 % / 1.25x fallbacks (the DB row mirrors
#   them, migration 103, so both sources agree).
# _PRICE_TIERS: (threshold_prompt_tokens, rates). A request whose TOTAL
#   prompt (plain input + cache read + cache write) is STRICTLY greater than
#   the threshold is priced entirely at the tier rates. A DB row may carry
#   the same shape (model_pricing.tier_*), used only when there is no static
#   tier for the model.
_FULL_RATES: dict[str, tuple[float, float, float, float]] = {
    # Anthropic API direct, vendor list prices 2026-12-22: cache read 0.05x input (Sonnet / Opus 5.x), cache write
    # (5 min) 1.25x input; Haiku 5.5 read $0.01 / write $0.125.
    "claude-sonnet-5-6": (200.0, 1000.0, 10.0, 250.0),
    "claude-opus-5-6": (400.0, 2000.0, 20.0, 500.0),
    "claude-haiku-5-5": (10.0, 50.0, 1.0, 12.5),
    "claude-sonnet-5-5": (200.0, 1000.0, 10.0, 250.0),
    "claude-opus-5-5": (400.0, 2000.0, 20.0, 500.0),
    "anthropic.claude-haiku-5-5": (10.0, 50.0, 1.0, 12.5),
    # Owner 2026-10-27: Sonnet 5.5 $2 / $10 / cache read $0.10 / write $2.50;
    # Opus 5.5 $4 / $20 / $0.20 / $5 (migration 104 mirrors them in the DB).
    "anthropic.claude-sonnet-5-5": (200.0, 1000.0, 10.0, 250.0),
    "anthropic.claude-opus-5-5": (400.0, 2000.0, 20.0, 500.0),
    # US cross-region (`us.`) inference profiles = list x 1.1 (AWS Bedrock pricing;
    # cost verify 2026-11-10). Sonnet 4.6 $3.30 / $16.50 / read $0.33 / write
    # $4.125 (the DB row had write 0); Haiku 4.5 $1.10 / $5.50 / $0.11 / $1.375.
    # Migration 112 mirrors them in model_pricing (tests/test_docshaiku_2026_11_11.py).
    "us.anthropic.claude-sonnet-4-6": (330.0, 1650.0, 33.0, 412.5),
    "us.anthropic.claude-haiku-4-5": (110.0, 550.0, 11.0, 137.5),
}

# Time-of-day pricing (docshaiku 2026-11-11). DeepSeek direct bills OFF-PEAK
# rates (the tables / DB rows above) except at PEAK — Monday–Friday 01:00–04:00
# and 06:00–10:00 UTC — when every component costs 2x (api-docs.deepseek.com
# pricing, fetched 2026-11-11; Chinese public holidays are off-peak there, which
# we don't model → a holiday peak hour is booked 2x, never under). key ->
# (multiplier, weekdays Mon=0, UTC hours).
_PEAK_PRICING: dict[str, tuple[float, frozenset, frozenset]] = {
    "deepseek-v4-pro": (2.0, frozenset(range(5)), frozenset({1, 2, 3, 6, 7, 8, 9})),
}


def peak_multiplier(model: str, at=None) -> float:
    """Price multiplier for a call made at `at` (aware or UTC-naive datetime).
    1.0 when `at` is None, for every model without time-of-day pricing and
    off-peak. The meter passes the booking time; rollups that re-price stored
    tokens pass nothing (they show the off-peak rate). Never raises."""
    try:
        k = _match(model, _PEAK_PRICING) if at is not None else None
        if not k:
            return 1.0
        from datetime import timezone  # noqa: PLC0415
        mult, days, hours = _PEAK_PRICING[k]
        u = at.astimezone(timezone.utc) if at.tzinfo else at
        return mult if (u.weekday() in days and u.hour in hours) else 1.0
    except Exception as e:  # noqa: BLE001 — pricing never breaks a call
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.pricing").warning("peak multiplier failed for model=%s: %s", model, e)
        return 1.0
_PRICE_TIERS: dict[str, tuple[int, tuple[float, float, float, float]]] = {
    "claude-haiku-5-5": (100_000, (50.0, 250.0, 5.0, 62.5)),
    "anthropic.claude-haiku-5-5": (100_000, (50.0, 250.0, 5.0, 62.5)),
}

# Models whose price the OWNER has not decided yet / that have no verified
# price. They intentionally keep today's ledger behaviour (the $3/$15
# default) and are listed here so the pricing guard
# (tests/test_model_price_guard.py) and the Ops Attention "unpriced model"
# item treat them as KNOWN-PENDING and say so, never silently.
PENDING_OWNER_PRICE: dict[str, str] = {
    "kimi-k3": "no verified Moonshot price and no model_pricing row",
}


def _match(model: str, table: dict) -> Optional[str]:
    needle = (model or "").lower()
    for key in table:
        if key.lower() in needle:
            return key
    return None


def has_explicit_price(model: str) -> bool:
    """True when the static table prices this model (no $3/$15 fallback)."""
    return bool(model) and (_match(model, _PRICING) is not None
                            or _match(model, _FULL_RATES) is not None)


def pending_price_reason(model: str) -> Optional[str]:
    k = _match(model, PENDING_OWNER_PRICE)
    return PENDING_OWNER_PRICE[k] if k else None


def prompt_tokens_total(input_tokens: int, cache_read_tokens: int = 0,
                        cache_write_tokens: int = 0) -> int:
    """Total prompt size of ONE request, for tier selection, in the ledger's
    convention (input_tokens is the FULL prompt incl. cache): plain + read +
    write, where plain = max(0, input - read - write). Equals
    max(input, read + write), so a row that stored only the plain slice is
    never counted below its cache tokens."""
    i = int(input_tokens or 0)
    cr = int(cache_read_tokens or 0)
    cw = int(cache_write_tokens or 0)
    return max(0, i - cr - cw) + cr + cw


_Rates = tuple[float, float, float, float]


def _db_tier(model: str, provider_id: str = "") -> Optional[tuple[int, _Rates]]:
    prices = _pricing_rows()
    mid = model.split("/", 1)[1] if "/" in model else model
    row = (prices.get(f"{provider_id}::{mid}") if provider_id else None) or prices.get(mid)
    if not row or not row.get("tier_threshold_tokens"):
        return None
    try:
        usd = [float(row.get(f"tier_{c}_per_1m_usd") or 0)
               for c in ("input", "output", "cache_read", "cache_write")]
        return int(row["tier_threshold_tokens"]), (usd[0] * 100, usd[1] * 100,
                                                   usd[2] * 100, usd[3] * 100)
    except (TypeError, ValueError) as e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.pricing").warning("bad tier_* pricing row for model=%s: %s", model, e)
        return None


def tier_for(model: str, provider_id: str = "") -> Optional[tuple[int, _Rates]]:
    """(threshold, (in, out, cache_read, cache_write) cents/1M) or None.
    Static _PRICE_TIERS first, else the DB row's tier_* columns."""
    if not model:
        return None
    k = _match(model, _PRICE_TIERS)
    if k:
        return _PRICE_TIERS[k]
    return _db_tier(model, provider_id)


def tier_rates_usd(model: str, prompt_tokens: int, rates_usd: tuple[float, float, float, float],
                   provider_id: str = "") -> tuple[float, float, float, float]:
    """db.compute_cost_usd's hook: the tier's (in, out, cache_read, cache_write)
    USD/1M when `prompt_tokens` is above the model's tier threshold, else the
    caller's `rates_usd` unchanged. Never raises (pricing must not break a call)."""
    try:
        t = tier_for(model, provider_id)
        if t and int(prompt_tokens or 0) > t[0]:
            return tuple(x / 100.0 for x in t[1])  # type: ignore[return-value]
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.pricing").warning("tier lookup failed for model=%s: %s", model, e)
    return rates_usd


def rates_for(model: str, prompt_tokens: int = 0, provider_id: str = "") -> _Rates:
    """(input, output, cache_read, cache_write) CENTS per 1M for ONE request
    with `prompt_tokens` total prompt tokens. The single rate resolver behind
    cost_dollars and meter._cents_from_tokens / micros_from_tokens:
      1. prompt > tier threshold -> the tier's four rates;
      2. _FULL_RATES entry -> its four rates;
      3. static in/out (price_for_model) + DB cache rates, else the
         family-aware cache-read fraction and the 1.25x cache-write fallback.
    """
    t = tier_for(model, provider_id)
    if t and int(prompt_tokens or 0) > t[0]:
        return t[1]
    k = _match(model, _FULL_RATES)
    if k:
        return _FULL_RATES[k]
    in_c, out_c = price_for_model(model, provider_id)
    cr = cache_read_cents_per_1m(model, provider_id)
    if cr is None:
        cr = in_c * cache_read_fallback_fraction(model)
    cw = cache_write_cents_per_1m(model, provider_id)
    if cw is None:
        cw = in_c * _CACHE_WRITE_FALLBACK_MULTIPLIER
    return float(in_c), float(out_c), float(cr), float(cw)


def token_cents(model: str, input_tokens: int, output_tokens: int,
                cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    """Un-rounded CENTS for one request (ledger convention: input_tokens is
    the full prompt; plain = input - cache_read - cache_write)."""
    i = int(input_tokens or 0)
    o = int(output_tokens or 0)
    cr = int(cache_read_tokens or 0)
    cw = int(cache_write_tokens or 0)
    in_c, out_c, cr_c, cw_c = rates_for(model, prompt_tokens_total(i, cr, cw))
    plain_in = max(0, i - cr - cw)
    return (
        plain_in * in_c / 1_000_000
        + cr * cr_c / 1_000_000
        + cw * cw_c / 1_000_000
        + o * out_c / 1_000_000
    )

# Track unrecognized models so operators can spot pricing-table drift.
# Bounded set — if a model ID keeps appearing, an operator should add
# it to _PRICING above.
_UNKNOWN_MODELS_SEEN: set[str] = set()


def price_for_model(model: str, provider_id: str = "") -> tuple[int, int]:
    """Return (input_cents_per_1m, output_cents_per_1m) for a model id.

    Resolution order:
      1. If `provider_id` is given, look up the exact `(provider_id,
         model_id)` row in the DB `model_pricing` table. This is the
         post-053 happy path — direct-DeepSeek (cheap cache) vs
         Bedrock-Mantle-DeepSeek (older rate) resolve correctly.
      2. Bare model_id substring-match against the in-process `_PRICING`
         table below. This is the legacy fallback that pre-053 callers
         keep hitting; values mirror the public Bedrock rates as of
         2026-Q2. Substring so "us.anthropic.claude-sonnet-4-..." finds
         "anthropic.claude-sonnet-4-20250514-v1:0".

    Accepts both bare ids and litellm-style "bedrock/<id>".
    Unrecognized models get logged once each (de-duped via
    `_UNKNOWN_MODELS_SEEN`) so the operator dashboard can list them.
    """
    if not model:
        return _DEFAULT
    # 1) DB-backed exact match when provider_id is supplied (post-053).
    if provider_id:
        try:
            import db
            prices = db._load_pricing() or {}
            # Strip litellm prefix if the caller passed one.
            mid = model.split("/", 1)[1] if "/" in model else model
            row = prices.get(f"{provider_id}::{mid}")
            if row:
                in_c = int(round(float(row.get("input_per_1m_usd") or 0) * 100))
                out_c = int(round(float(row.get("output_per_1m_usd") or 0) * 100))
                return (in_c, out_c)
        except Exception:
            pass
    # 2) Substring fallback against the static table.
    needle = model.lower()
    for key, prices in _PRICING.items():
        if key.lower() in needle:
            return prices
    # First time we've seen this model — log it for operator triage.
    if model not in _UNKNOWN_MODELS_SEEN:
        _UNKNOWN_MODELS_SEEN.add(model)
        import logging
        logging.getLogger(__name__).warning(
            "[pricing] unknown model %r — falling back to Sonnet pricing "
            "($3/$15). Add a row to model_pricing or cost/pricing.py:_PRICING.",
            model,
        )
    return _DEFAULT


def unknown_models_seen() -> list[str]:
    """Return the set of unrecognized models seen this process. Used by
    /api/admin/cost/overview to surface "models we're estimating for"
    so operators can fill in pricing.py."""
    return sorted(_UNKNOWN_MODELS_SEEN)


def _pricing_rows() -> dict:
    """All `model_pricing` rows (keyed by model_id, and provider::model_id),
    via `db._load_pricing`. One indirection so there's a single patch point
    for tests and one place that tolerates a missing DB. Returns {} on any
    failure (no DATABASE_URL, import error, etc.)."""
    try:
        import db  # noqa: PLC0415 — local import avoids a circular dep
        return db._load_pricing() or {}
    except Exception:
        return {}


def cache_read_cents_per_1m(model: str, provider_id: str = "") -> Optional[float]:
    """Per-model cache-READ rate in CENTS per 1M tokens, from the DB
    `model_pricing.cache_read_per_1m_usd`. Returns None when unknown.

    Why this exists (2026-06-29): the cost math used a hardcoded
    `in_price × 0.10` for cache reads. That 10% is correct for the
    Anthropic family (its DB cache rate is 0/absent → callers fall back
    to 10%), but WRONG for Moonshot/DeepSeek/GLM, whose real cache-read
    rates are stored in the DB. Kimi K2.7-code = $0.19/M = 19 cents/M —
    NOT the 9.5 cents that 10%×$0.95 implies (≈2× undercount on cache,
    and cache is ~90% of agentic-stage input). Never raises.
    """
    if not model:
        return None
    prices = _pricing_rows()
    mid = model.split("/", 1)[1] if "/" in model else model
    row = (prices.get(f"{provider_id}::{mid}") if provider_id else None) \
        or prices.get(mid)
    if row:
        try:
            v = row.get("cache_read_per_1m_usd")
            if v is not None and float(v) > 0:
                return float(v) * 100.0  # USD/1M → cents/1M
        except (TypeError, ValueError):
            pass
    return None


def cache_write_cents_per_1m(model: str, provider_id: str = "") -> Optional[float]:
    """Per-model cache-WRITE rate in CENTS per 1M tokens, from the DB
    `model_pricing.cache_write_per_1m_usd`. Returns None when unset (0 or
    absent) so the caller keeps the legacy `input × 1.25` fallback.

    Why this exists (2026-07-09): cache writes were HARDCODED at
    `input × 1.25` in all three cost sites (cost_dollars, meter, db). That
    1.25× is the Anthropic list-price surcharge, but the founder's REAL
    Bedrock-Marketplace invoice shows Sonnet 5's cache write is $2.744/1M
    — 1.372× its $2.00 input, not 1.25×. Without a per-model column, a
    model whose real cache-write ≠ 1.25× input can't be represented, so
    we undercount. Models WITHOUT this column keep the 1.25× fallback
    (fully backward-compatible). Never raises.
    """
    if not model:
        return None
    prices = _pricing_rows()
    mid = model.split("/", 1)[1] if "/" in model else model
    row = (prices.get(f"{provider_id}::{mid}") if provider_id else None) \
        or prices.get(mid)
    if row:
        try:
            v = row.get("cache_write_per_1m_usd")
            if v is not None and float(v) > 0:
                return float(v) * 100.0  # USD/1M → cents/1M
        except (TypeError, ValueError) as _e:
            # Malformed rate in the row — log and fall through to the
            # 1.25× fallback (don't let a bad DB value break pricing).
            from observability.logging import get_logger
            get_logger("cost.pricing").warning(
                "bad cache_write_per_1m_usd for model=%s: %s", model, _e,
            )
    return None


# Cache-write fallback: the Anthropic list-price surcharge for creating a
# cache slot is 1.25× the input rate. Used when a model has NO per-model
# `cache_write_per_1m_usd` in `model_pricing` — every model keeps this
# unless its DB row overrides it (see cache_write_cents_per_1m).
_CACHE_WRITE_FALLBACK_MULTIPLIER = 1.25


# ── Cache-read fallback (harvest W3.3) ───────────────────────────────────
# When a model has NO per-model cache_read rate in `model_pricing`, price
# cache reads as a fraction of input. The Anthropic family's real cache-read
# is 10% of input; the models that otherwise slip through to this fallback
# (Moonshot/DeepSeek/GLM) are ~20% — pricing THOSE at 10% under-counted cache
# ~1.35x (cache is ~90% of agentic input). Family-aware on purpose: a flat
# 0.20 would fix the majority but silently OVER-price Anthropic (its true
# 10%), trading one family's error for another's. Per-model DB rates remain
# authoritative and override this entirely.
_CACHE_READ_FALLBACK_ANTHROPIC = 0.10
_CACHE_READ_FALLBACK_DEFAULT = 0.20


def cache_read_fallback_fraction(model: str) -> float:
    """Fraction of input price to charge cache reads at when the DB has no
    per-model rate: 10% for the Anthropic family (its true rate), 20%
    otherwise (the ~20% Moonshot/DeepSeek/GLM majority)."""
    m = (model or "").lower()
    if "anthropic" in m or "claude" in m:
        return _CACHE_READ_FALLBACK_ANTHROPIC
    return _CACHE_READ_FALLBACK_DEFAULT


def cost_dollars(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Return the cost in DOLLARS as a float, no rounding.

    Used by admin dashboard rollup endpoints when summing across many
    rows. The integer-cents ledger loses sub-cent precision (a single
    Titan v2 call costs $0.0000008 → rounds to 0 cents) but the
    aggregate of millions of such calls is real money — this function
    accumulates accurately.

    Same math as `_cents_from_tokens` in meter.py, kept here so
    endpoints can import without circular dep on meter (which depends
    on db, which can be slow to import in some entry points).

    Returns a float in dollars (e.g. 0.0000008 for a tiny Titan call).
    Callers format for display, e.g. `f"${x:.4f}"` or `f"${x:.2f}"`.
    """
    # All four rates come from rates_for: a prompt-size tier when the request
    # is above it, else static full rates, else static in/out + the DB cache
    # rates (cache read falls back to 10 % Anthropic / 20 % others of input,
    # cache write to input x 1.25).
    return token_cents(model, input_tokens, output_tokens,
                       cache_read_tokens, cache_write_tokens) / 100.0


# Non-token kinds: flat rates, in cents per unit.
# These are coarse — exact AWS billing comes monthly. We use them so the
# internal `costs` ledger is never too far off in real-time.
PREVIEW_CENTS_PER_HOUR = 20    # Coolify small env on m6i.2xlarge ≈ $0.20/hr
BUILD_CENTS_PER_MINUTE = 2     # Builder container CPU ≈ $0.02/min
SMOKE_CENTS_PER_RUN    = 2     # Playwright run on browser container ≈ $0.02
