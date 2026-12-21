"""Claude Sonnet 5 output-token cap (2026-07-06).

Same failure class as the Kimi K2.7 16K-starvation incident
(test_kimi_output_limit.py, 2026-06-13): a THINKING model given too small
an output budget. Sonnet 5 (launched 2026-06-30) has adaptive thinking
ALWAYS ON (cannot be disabled — AWS Bedrock model card, verified
2026-07-06), so reasoning eats a large share of the output budget before
the answer/tool-call.

Sonnet 5 wasn't in model_out_limit's substring table at all — `sonnet-5`
does NOT match the `sonnet-4` branch — so it fell through to the 8000
default. On the first live spec_generation run (spec_1446a7c2, 2026-07-06)
the submit_spec tool-call truncated at out_tokens=8000 on all three calls,
forcing 3 repair re-runs and a 10.7-minute spec_gen. The card says
"Max output tokens: 128K", so pin it to 128000.
"""
from __future__ import annotations

from claude_runner import model_out_limit


def test_sonnet5_gets_full_128k_cap():
    # Every id form the resolver can hand us (bedrock-prefixed, geo-
    # prefixed us., and the bare in-region id) must resolve to 128K.
    assert model_out_limit("bedrock/us.anthropic.claude-sonnet-5") == 128000
    assert model_out_limit("us.anthropic.claude-sonnet-5") == 128000
    assert model_out_limit("anthropic.claude-sonnet-5") == 128000


def test_sonnet5_does_not_collide_with_sonnet4_family():
    # The sonnet-5 branch sits above sonnet-4; the 4.x family keeps 64K.
    assert model_out_limit("us.anthropic.claude-sonnet-4-6") == 64000
    assert model_out_limit("us.anthropic.claude-sonnet-4-5") == 64000


def test_sonnet5_not_left_on_the_starvation_default():
    # Regression guard: 8000 is the unknown-model fallback that starved
    # this thinking model. It must never resolve to that again.
    assert model_out_limit("us.anthropic.claude-sonnet-5") != 8000
