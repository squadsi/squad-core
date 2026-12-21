"""Kimi K2.7 output-token cap (2026-06-13).

Why isn't Kimi doing its best at planning/analysis? Its OUTPUT cap was
16000 — a stale K2.5-era value applied to K2.7 by a catch-all
`if "kimi"`. Kimi K2.7 is a THINKING model: it spends a large share of
output on reasoning_content before the answer, so a 16K cap starved it
(thinking ate the budget → truncated/empty → couldn't commit to a plan
→ over-investigate → force-answer → refusal). Peers had far more
(deepseek 384K, glm-5 128K). Verified live: the Moonshot API accepts
max_tokens well past 128K for k2.7-code (ceiling is the 262K context).
Raised K2.7/K2.6 to 128K; old K2.5/thinking stay at their real 16K cap.
"""
from __future__ import annotations

from claude_runner import model_out_limit


def test_kimi_k27_gets_generous_output_cap():
    assert model_out_limit("openai/kimi-k2.7-code") == 128000
    assert model_out_limit("kimi-k2.7-code") == 128000
    assert model_out_limit("openai/kimi-k2.6") == 128000


def test_old_kimi_keeps_low_cap():
    # K2.5 / K2-thinking genuinely capped lower — don't raise them.
    assert model_out_limit("kimi-k2.5") == 16000
    assert model_out_limit("kimi-k2-thinking") == 16000


def test_unknown_kimi_uses_moonshot_default_not_stale_16k():
    # A future/unknown Kimi falls back to Moonshot's documented 32K
    # default, NOT the stale 16K that starved K2.7.
    assert model_out_limit("kimi-k9-future") == 32000


def test_peers_unchanged():
    assert model_out_limit("openai/deepseek-v4-pro") == 384000
    assert model_out_limit("openai/glm-5") == 128000
