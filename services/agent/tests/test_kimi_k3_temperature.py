"""kimi-k3 requires temperature==1 (2026-07-16). The provider-test probe 400'd
`invalid temperature: only 1 is allowed for this model`; the temp pin matched
only `kimi-k2`, so K3 slipped through at temp=0. Broadened to `kimi-k`.
"""
from claude_runner import _safe_temperature as t


def test_kimi_k3_pinned_to_1():
    assert t("openai/kimi-k3", 0.0) == 1.0
    assert t("kimi-k3", 0.0) == 1.0


def test_kimi_k2_series_still_pinned():
    assert t("bedrock/moonshotai.kimi-k2.5", 0.0) == 1.0
    assert t("kimi-k2.7-code", 0.0) == 1.0
    assert t("moonshot.kimi-k2-thinking", 0.0) == 1.0


def test_sonnet5_still_pinned_others_untouched():
    assert t("us.anthropic.claude-sonnet-5", 0.0) == 1.0
    assert t("us.anthropic.claude-sonnet-4-6", 0.0) == 0.0   # NOT pinned
    assert t("deepseek-v4-pro", 0.0) == 0.0
    assert t("grok-4.5", 0.5) == 0.5
