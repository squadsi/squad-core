"""Admin model APIs: the provider must be named explicitly (no "bedrock" default).

Missing / blank / malformed provider → HTTP 400 with a message that says what to
send — on stage-model upsert, preset authoring and pricing upsert. The body
models accept a missing provider (so the client gets our 400 + message, not a
generic 422), and nothing is written.
"""
from __future__ import annotations

from unittest import mock

import pytest
from fastapi import HTTPException

from api.model_provider_field import provider_error, require_provider


def test_require_provider_normalises_and_rejects():
    assert require_provider(" OpenAI ") == "openai"
    assert require_provider("bedrock") == "bedrock"
    assert provider_error("ollama") is None
    for bad in (None, "", "   "):
        with pytest.raises(HTTPException) as e:
            require_provider(bad)
        assert e.value.status_code == 400
        assert "provider is required" in e.value.detail
        assert "no default provider" in e.value.detail
    with pytest.raises(HTTPException) as e:
        require_provider("not a provider!")
    assert e.value.status_code == 400 and "not a valid provider" in e.value.detail


def test_body_models_have_no_bedrock_default():
    from api.admin_costs import PricingIn
    from api.admin_stage_models import StageModelIn
    from api.admin_stage_presets import PresetRowIn
    assert StageModelIn(model_id="m").provider is None
    assert PresetRowIn(stage="routing", priority=1, model_id="m").provider is None
    assert PricingIn(model_id="m", input_per_1m_usd=1, output_per_1m_usd=2).provider is None


def test_stage_model_upsert_without_provider_is_400_and_writes_nothing():
    from api import admin_stage_models as api
    with mock.patch.object(api.sm, "upsert") as up:
        with pytest.raises(HTTPException) as e:
            api.upsert("routing", 1, api.StageModelIn(model_id="mock-model"))
    assert e.value.status_code == 400
    assert "provider is required" in e.value.detail
    up.assert_not_called()


def test_stage_model_upsert_with_provider_passes_it_through():
    from api import admin_stage_models as api
    with mock.patch.object(api.sm, "upsert", return_value={"ok": True}) as up, \
         mock.patch.object(api.sm, "provider_id_for_model", return_value=None), \
         mock.patch.object(api, "_validate_model_stage_compat"), \
         mock.patch.object(api, "_validate_direct_only_routing"), \
         mock.patch.object(api, "_validate_provider_id_exists"):
        api.upsert("routing", 1, api.StageModelIn(model_id="mock-model", provider="OpenAI"))
    assert up.call_args.kwargs["provider"] == "openai"


def test_preset_put_without_provider_is_400_naming_the_row():
    from api import admin_stage_presets as api
    rows = [api.PresetRowIn(stage="routing", priority=1, model_id="a", provider="openai"),
            api.PresetRowIn(stage="routing", priority=2, model_id="b")]
    with mock.patch.object(api.P, "set_preset_rows") as setp:
        with pytest.raises(HTTPException) as e:
            api.set_preset("deep", rows)
    assert e.value.status_code == 400
    assert "rows[1].provider is required" in e.value.detail
    setp.assert_not_called()


def test_set_preset_rows_refuses_rows_without_provider_before_db():
    from v2 import stage_presets as P
    res = P.set_preset_rows("deep", [{"stage": "routing", "priority": 1, "model_id": "m"}])
    assert res["error"] == "invalid rows"
    assert any("provider is required" in d for d in res["details"])


def test_pricing_upsert_without_provider_is_400_and_writes_nothing():
    from api import admin_costs as api
    with mock.patch.object(api.db, "get_cursor") as cur:
        with pytest.raises(HTTPException) as e:
            api.upsert_pricing("m", api.PricingIn(model_id="m", input_per_1m_usd=1, output_per_1m_usd=2))
    assert e.value.status_code == 400 and "provider is required" in e.value.detail
    cur.assert_not_called()
