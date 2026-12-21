"""112_model_pricing_refresh_1111 — refresh 5 stale model_pricing rows (data only).

Cost verify 2026-11-10 (sq-tools out/cost-verify-2026-11-10.md) found these rows
stale against the official price pages; owner approved the fix 2026-11-11
(docshaiku). USD per 1M tokens: input / output / cache read / cache write.

  deepseek_direct  deepseek-v4-pro      0.435/0.87/0.003625 (75% promo, ended)
                                     -> 0.66/1.98/0.022 OFF-PEAK list; peak (Mon–Fri
                                        01–04 + 06–10 UTC) = 2x, applied by the meter
                                        (cost/pricing.py _PEAK_PRICING)
  xai_direct       grok-4.5             cached 0.50 -> 0.30; + long-context tier
                                        (prompt > 200K: 4.00/12.00/0.60)
  bedrock_mantle   qwen.qwen3-coder-next (+ the bare alias) 0.40/1.60 -> 0.50/1.20
                                        (us-east-1, our Mantle region)
  bedrock_anthro   us.anthropic.claude-sonnet-4-6 (+ the long alias)
                                        3.00/15.00/0.30/write 0 -> 3.30/16.50/0.33/4.125
                                        (US cross-region = list x 1.1)
  bedrock_anthro   us.anthropic.claude-haiku-4-5-20251001-v1:0
                                        0.80/4.00/0.08 -> 1.10/5.50/0.11/1.375

model_pricing ONLY — no costs row is rewritten (owner: no history rewrite); the
new prices apply to calls booked after deploy. The code table (cost/pricing.py)
carries the same numbers (tests/test_docshaiku_2026_11_11.py pins both).
downgrade() restores the previous values exactly.

Revision ID: 112
Revises: 111
"""
from alembic import op

revision = "112"
down_revision = "111"
branch_labels = None
depends_on = None

_DS, _XAI, _MANTLE, _ANTHRO = ("deepseek_direct", "xai_direct", "bedrock_mantle_openweight",
                               "bedrock_anthropic_classic")
_TIER_COLS = ("tier_threshold_tokens", "tier_input_per_1m_usd", "tier_output_per_1m_usd",
              "tier_cache_read_per_1m_usd", "tier_cache_write_per_1m_usd")

# (provider_id, model_id, input, output, cache_read, cache_write, tier or None, note)
NEW = (
    (_DS, "deepseek-v4-pro", 0.66, 1.98, 0.022, 0.0, None,
     "DeepSeek v4-pro OFF-PEAK list (api-docs.deepseek.com 2026-11-11); peak Mon-Fri 01-04+06-10 UTC "
     "= 2x, applied by the meter (cost/pricing.py _PEAK_PRICING). Promo ended. [112]"),
    (_XAI, "grok-4.5", 2.00, 6.00, 0.30, 0.0, (200_000, 4.00, 12.00, 0.60, 0.0),
     "Grok 4.5 (direct; 500K ctx) per docs.x.ai 2026-11-11: $2/$6, cached $0.30; prompt >= 200K "
     "= $4/$12/cached $0.60 [112]"),
    (_MANTLE, "qwen.qwen3-coder-next", 0.50, 1.20, 0.04, 0.0, None,
     "Qwen3 Coder Next — Bedrock Mantle us-east-1 $0.50/$1.20 (AWS pricing, cost verify 2026-11-10) [112]"),
    (_MANTLE, "qwen3-coder-next", 0.50, 1.20, 0.04, 0.0, None,
     "Qwen3 Coder Next (no-prefix alias) — us-east-1 $0.50/$1.20 [112]"),
    (_ANTHRO, "us.anthropic.claude-sonnet-4-6", 3.30, 16.50, 0.33, 4.125, None,
     "Sonnet 4.6 US cross-region = list x 1.1: $3.30/$16.50/read $0.33/write $4.125 [112]"),
    (_ANTHRO, "us.anthropic.claude-sonnet-4-6-20250929-v1:0", 3.30, 16.50, 0.33, 4.125, None,
     "Sonnet 4.6 long-form alias — US cross-region list x 1.1 [112]"),
    (_ANTHRO, "us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.10, 5.50, 0.11, 1.375, None,
     "Haiku 4.5 US cross-region = list ($1/$5) x 1.1: $1.10/$5.50/$0.11/$1.375 [112]"),
)

# The live values before 112 (read 2026-11-11), for downgrade().
OLD = (
    (_DS, "deepseek-v4-pro", 0.435, 0.87, 0.003625, 0.0, None,
     "75% off promo per DeepSeek pricing docs 2026-05-31. List rate: $1.74 / $3.48 / $0.0145 per 1M. "
     "Revisit when promo ends — operator should refresh this row."),
    (_XAI, "grok-4.5", 2.00, 6.00, 0.50, 0.0, None,
     "Grok 4.5 (direct; 500K ctx). 2026-07-13 fix: cached input $0.50/1M per docs.x.ai "
     "(was $0.20 — 2.5x undercount on ~82%-cached traffic)"),
    (_MANTLE, "qwen.qwen3-coder-next", 0.40, 1.60, 0.04, 0.0, None, "Qwen3 Coder Next — primary planning"),
    (_MANTLE, "qwen3-coder-next", 0.40, 1.60, 0.04, 0.0, None, "Qwen3 Coder Next (no-prefix alias)"),
    (_ANTHRO, "us.anthropic.claude-sonnet-4-6", 3.00, 15.00, 0.30, 0.0, None,
     "Sonnet 4.6 — primary analysis/execution"),
    (_ANTHRO, "us.anthropic.claude-sonnet-4-6-20250929-v1:0", 3.00, 15.00, 0.30, 0.0, None,
     "Sonnet 4.6 long-form alias"),
    (_ANTHRO, "us.anthropic.claude-haiku-4-5-20251001-v1:0", 0.80, 4.00, 0.08, 0.0, None,
     "Haiku 4.5 — cheap routing"),
)


def _apply(rows) -> None:
    b = op.get_bind()
    b.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
    for pid, mid, i, o, cr, cw, tier, note in rows:
        t = tier or (None, None, None, None, None)
        b.exec_driver_sql(
            "UPDATE model_pricing SET input_per_1m_usd = %(i)s, output_per_1m_usd = %(o)s, "
            " cache_read_per_1m_usd = %(cr)s, cache_write_per_1m_usd = %(cw)s, "
            + ", ".join(f"{c} = %(t{n})s" for n, c in enumerate(_TIER_COLS))
            + ", notes = %(note)s, updated_at = now() "
            "WHERE provider_id = %(pid)s AND model_id = %(mid)s",
            {"i": i, "o": o, "cr": cr, "cw": cw, "note": note, "pid": pid, "mid": mid,
             **{f"t{n}": v for n, v in enumerate(t)}})
        print(f"[112] {pid}::{mid} -> {i}/{o}/{cr}/{cw} tier={tier}", flush=True)


def upgrade() -> None:
    _apply(NEW)


def downgrade() -> None:
    _apply(OLD)
