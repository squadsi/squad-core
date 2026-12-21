"""api/ops_v2/cache_health.py — is Anthropic prompt caching still working? (24 h)

The Ops cache alert (v1 Mission Control, "cache hit < 50 %") went away with the
v1 removal (2026-10-26); this is its v2 replacement, fed into the Attention
queue. Measured on the stages where caching MUST work — the agent loops that
resend the same tools + system + task prefix every round (planning, execution,
discovery, diagnosis, ask) — and only on the Anthropic family, the one whose hit
rate depends on OUR breakpoint placement (DeepSeek/Grok cache server-side;
Bedrock Mantle open-weight models have no prompt cache at all, so counting them
would turn a routing change into a fake "cache broke").

hit % = cache_read_tokens / input_tokens (input_tokens is the FULL prompt:
litellm folds cache reads + writes into prompt_tokens, the meter subtracts
them). Alerts only on a real measurement: at least cache-alert-min-tokens
input tokens in the window (default 200 000 ≈ a handful of agent runs) — no
traffic is "no data", never "0 % hit". Counts and token sums only.
"""
from __future__ import annotations

import os

from api.ops_v2 import _common as c

AGENTIC_STAGES = ("planning", "execution", "discovery", "diagnosis", "ask")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        c.log.warning("cache_alert_env_invalid", var=name, default=default)
        return float(default)


def shape(agentic: dict, oneshot: dict, threshold_pct: float, min_tokens: float) -> dict:
    """Pure: 24 h token sums → the health block (alert only on real data)."""
    a_in = int(agentic.get("tin") or 0)
    a_cr = int(agentic.get("cr") or 0)
    a_cw = int(agentic.get("cw") or 0)
    o_cr = int(oneshot.get("cr") or 0)
    o_cw = int(oneshot.get("cw") or 0)
    measured = a_in >= min_tokens
    hit = round(a_cr * 100 / a_in, 1) if a_in else None
    return {
        "window": "24h", "stages": list(AGENTIC_STAGES),
        "input_tokens": a_in, "cache_read_tokens": a_cr, "cache_write_tokens": a_cw,
        "calls": int(agentic.get("n") or 0),
        "hit_pct": hit, "measured": measured,
        "threshold_pct": threshold_pct, "min_tokens": int(min_tokens),
        # other stages: what was written vs read back (write-only = premium paid for nothing)
        "other_cache_write_tokens": o_cw, "other_cache_read_tokens": o_cr,
        "alert": bool(measured and hit is not None and hit < threshold_pct),
    }


def health() -> dict:
    ph = ",".join(["%s"] * len(AGENTIC_STAGES))
    rs = c.rows(
        f"SELECT (COALESCE(stage, metadata->>'stage', '') IN ({ph})) AS agentic, COUNT(*) AS n, "
        "COALESCE(SUM(input_tokens), 0) AS tin, COALESCE(SUM(cache_read_tokens), 0) AS cr, "
        "COALESCE(SUM(cache_write_tokens), 0) AS cw FROM costs "
        "WHERE ts >= NOW() - INTERVAL '24 hours' AND kind = 'tokens' "
        "AND model ILIKE '%%anthropic%%' GROUP BY 1",
        AGENTIC_STAGES, timeout_ms=8000)
    by = {bool(r.get("agentic")): r for r in rs}
    return shape(by.get(True, {}), by.get(False, {}),
                 50.0, 200000.0)


def health_cached() -> dict:
    return c.cached("cache:health:24h", 60, health)
