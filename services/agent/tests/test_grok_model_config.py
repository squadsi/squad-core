"""xAI Grok model config (grok-4.3 2026-07-07; grok-4.5 direct 2026-07-09).

Grok is a reasoning-first family: reasoning is ALWAYS on (configurable
none/low/medium/high). Like every always-on-thinking model we host
(kimi-k2.7, sonnet-5), a small output cap lets reasoning starve the answer
— so it must get its real 131072 cap, not the 8000 unknown-model default.

grok-4.3 (Bedrock Mantle, launched 2026-06-15): $1.25/$2.50 per 1M.
grok-4.5 (xAI DIRECT — api.x.ai/v1, verified 2026-07-09): $2/$6 per 1M,
500K ctx, prompt caching ~$0.20/1M in. Routed via the `xai_direct`
provider (openai_compatible), NOT Bedrock. The default would misprice
either as Sonnet $3/$15. Verified before flipping any stage onto it.
"""
from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

from contracts.model_limits import model_out_limit
from cost.pricing import price_for_model


def test_grok_gets_full_131k_cap_not_the_starvation_default():
    # Every id form the resolver can hand us (mantle-prefixed, xai., bare).
    assert model_out_limit("bedrock_mantle/xai.grok-4.3") == 131072
    assert model_out_limit("xai.grok-4.3") == 131072
    assert model_out_limit("grok-4.3") == 131072
    # grok-4.5 (direct) — same reasoning starvation risk, same 131072 cap.
    assert model_out_limit("grok-4.5") == 131072
    assert model_out_limit("openai/grok-4.5") == 131072
    # Never the 8000 unknown-model default that would starve reasoning.
    assert model_out_limit("xai.grok-4.3") != 8000
    assert model_out_limit("grok-4.5") != 8000


def test_grok_priced_at_real_rate_not_sonnet_default():
    # 4.3: $1.25 in / $2.50 out = (125, 250) cents. NOT the $3/$15 default.
    assert price_for_model("bedrock_mantle/xai.grok-4.3") == (125, 250)
    assert price_for_model("xai.grok-4.3") == (125, 250)
    assert price_for_model("grok-4.3") != (300, 1500)
    # 4.5 direct: $2 in / $6 out = (200, 600) cents. NOT the $3/$15 default.
    assert price_for_model("grok-4.5") == (200, 600)
    assert price_for_model("openai/grok-4.5") == (200, 600)
    assert price_for_model("grok-4.5") != (300, 1500)


def test_grok_45_canonical_provider_is_xai_direct(monkeypatch):
    """The strong-typed check the admin PUT validator runs:
    provider_id_for_model(model_id) must return the canonical provider so
    a stage_model_config row of (grok-4.5, xai_direct) PASSES. Grok has
    NO model_pricing rows in the stubbed table here → it exercises the
    family fallback (grok*/xai* → xai_direct) directly."""
    monkeypatch.setenv("SQ_MODEL_FAMILY_ROUTING", "on")  # opt-in in squad-core
    from v2 import stage_models as sm

    @contextmanager
    def _fake_cursor():
        cur = mock.MagicMock()
        # No grok rows → force the family fallback.
        cur.fetchall.return_value = [
            {"model_id": "deepseek-v4-pro", "provider_id": "deepseek_direct"},
        ]
        yield cur

    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0
    with mock.patch("db.get_cursor", _fake_cursor):
        assert sm.provider_id_for_model("grok-4.5") == "xai_direct"
        assert sm.provider_id_for_model("grok-4.3") == "xai_direct"
        # Vendor-qualified bare id form also maps home.
        assert sm.provider_id_for_model("xai.grok-4.5") == "xai_direct"
        # A future unseeded version still routes to xai_direct.
        assert sm.provider_id_for_model("grok-5") == "xai_direct"
    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0


def test_grok_does_not_disturb_sonnet():
    assert price_for_model("us.anthropic.claude-sonnet-4-6") == (300, 1500)
    assert model_out_limit("us.anthropic.claude-sonnet-4-6") == 64000
