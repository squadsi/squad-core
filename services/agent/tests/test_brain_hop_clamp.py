"""P6 fix: chain-walk max_tokens must be re-clamped to each hop's model cap.

Regression guard for the real incident where attempt-1's deepseek cap (384000)
rode along to glm-5 (cap 131072) and the provider 400'd, wasting the rung.
"""
from __future__ import annotations

from v2.brain import _hop_max_tokens


def test_clamps_down_to_smaller_model_cap():
    # deepseek's 384000 must NOT reach glm-5 (model_out_limit → 128000 ≤ 131072 API cap)
    assert _hop_max_tokens(384000, "openai/glm-5") == 128000


def test_preserves_callers_intentional_smaller_cap():
    # a small requested budget (e.g. routing's min(..,2000)) is never raised
    assert _hop_max_tokens(2000, "openai/deepseek-v4-pro") == 2000
    assert _hop_max_tokens(2000, "openai/glm-5") == 2000


def test_full_cap_when_model_allows():
    assert _hop_max_tokens(384000, "openai/deepseek-v4-pro") == 384000


def test_unknown_model_uses_lookup_fallback_not_crash():
    # model_out_limit returns its conservative fallback for unknowns; min still applies
    v = _hop_max_tokens(500000, "openai/totally-unknown-model")
    assert isinstance(v, int) and 0 < v <= 500000


def test_never_exceeds_each_chain_model_cap():
    # the live spec_generation chain: every hop clamped at or below its own cap
    from contracts.model_limits import model_out_limit
    for m in ("openai/deepseek-v4-pro", "openai/glm-5", "openai/kimi-k2.7-code"):
        assert _hop_max_tokens(384000, m) <= model_out_limit(m)
