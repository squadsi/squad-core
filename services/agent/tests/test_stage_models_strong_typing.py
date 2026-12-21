"""Regression for the 2026-06-08 12:32 UTC stage_model_config incident.

What happened
=============
131 rows in stage_model_config had `provider_id=""` (empty / NULL).
The resolver `v2.stage_models._refresh_cache` fell back to the legacy
substring rule `endpoint_for_model()` for those rows. That rule
buckets every non-Anthropic/non-Nova model as `bedrock_mantle` — so:

    deepseek-v4-pro   → bedrock_mantle/deepseek-v4-pro  → Bedrock 404
    glm-5             → bedrock_mantle/glm-5            → 404
    kimi-k2.6         → bedrock_mantle/kimi-k2.6        → 404

DeepSeek is supposed to run through `deepseek_direct` (native API),
GLM through `zhipu_direct`, Kimi through `moonshot_direct`. The
operator had been editing rows in the admin UI WITHOUT setting
provider_id (or with mismatching value), and the validator didn't
catch it. Every routing call burned 4 attempts on Bedrock 404 before
the chain walked far enough to find a model that actually works.

Founder rule (per memory feedback_bedrock_mantle_for_open_models):
the model_id IS unique per provider_id. Model name DICTATES the
provider — the operator never picks one.

Fix in v2/stage_models.py + api/admin_stage_models.py:
  1. `provider_id_for_model(model_id)` — single-source-of-truth
     lookup against `model_pricing.provider_id`.
  2. `sm.upsert(provider_id=None)` auto-fills from the lookup. The
     operator can pass model_id only; provider_id is derived.
  3. PUT /api/admin/stage-models/{stage}/{priority} REJECTS calls
     where the supplied provider_id doesn't match the canonical
     one. 400 with a message telling the operator what to do.

These tests pin the new contract.
"""
from __future__ import annotations

from contextlib import contextmanager
from unittest import mock


@contextmanager
def _patched_pricing(rows):
    """Stub the model_pricing SELECT result + reset the lookup cache."""
    from v2 import stage_models as sm

    # Reset module-level cache so the next call re-reads.
    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0

    @contextmanager
    def _fake_cursor():
        cur = mock.MagicMock()
        cur.fetchall.return_value = rows
        yield cur

    with mock.patch("db.get_cursor", _fake_cursor):
        yield

    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0


def test_provider_id_for_model_direct_hit():
    from v2.stage_models import provider_id_for_model
    rows = [
        {"model_id": "deepseek-v4-pro", "provider_id": "deepseek_direct"},
        {"model_id": "glm-5",           "provider_id": "zhipu_direct"},
        {"model_id": "kimi-k2.6",       "provider_id": "moonshot_direct"},
    ]
    with _patched_pricing(rows):
        assert provider_id_for_model("deepseek-v4-pro") == "deepseek_direct"
        assert provider_id_for_model("glm-5") == "zhipu_direct"
        assert provider_id_for_model("kimi-k2.6") == "moonshot_direct"


def test_provider_id_for_model_unknown_family_fallback(monkeypatch):
    """An unknown model isn't in model_pricing, so it falls through to the
    family fallback (added 2026-06-21, commit fb53926) so the operator never
    has to pick a provider for a just-released version:
      • glm*/deepseek*/kimi* → their direct provider (founder rule);
      • anything else → Bedrock open-weight default.
    Empty model_id still returns None."""
    monkeypatch.setenv("SQ_MODEL_FAMILY_ROUTING", "on")  # opt-in in squad-core
    from v2.stage_models import provider_id_for_model
    with _patched_pricing([{"model_id": "deepseek-v4-pro", "provider_id": "deepseek_direct"}]):
        # not in pricing, not a direct family → Bedrock open-weight default
        assert provider_id_for_model("totally-fake-model") == "bedrock_mantle_openweight"
        # unseeded direct-family versions still route to their native provider
        assert provider_id_for_model("glm-5.2") == "zhipu_direct"
        assert provider_id_for_model("deepseek-v5") == "deepseek_direct"
        assert provider_id_for_model("kimi-k3") == "moonshot_direct"
        # xAI Grok direct family (2026-07-09) — grok*/xai* → xai_direct so a
        # stage_model_config row of (grok-4.5, xai_direct) PASSES the admin
        # PUT strong-typed check even before model_pricing is seeded.
        assert provider_id_for_model("grok-4.5") == "xai_direct"
        assert provider_id_for_model("grok-4.3") == "xai_direct"
        assert provider_id_for_model("xai.grok-4.5") == "xai_direct"
        assert provider_id_for_model("grok-5") == "xai_direct"
        # empty stays None
        assert provider_id_for_model("") is None


def test_provider_id_for_model_us_prefix_normalisation():
    """Pricing rows use the `us.` cross-region inference profile
    prefix for Anthropic + Nova. Stage rows sometimes drop it.
    Lookup must tolerate both directions."""
    from v2.stage_models import provider_id_for_model
    rows = [
        {"model_id": "us.anthropic.claude-sonnet-4-6", "provider_id": "bedrock_anthropic_classic"},
    ]
    with _patched_pricing(rows):
        # Stage drops the us. prefix — still resolves
        assert provider_id_for_model("anthropic.claude-sonnet-4-6") == "bedrock_anthropic_classic"
        # And the direct match
        assert provider_id_for_model("us.anthropic.claude-sonnet-4-6") == "bedrock_anthropic_classic"


def test_provider_id_for_model_empty_input():
    from v2.stage_models import provider_id_for_model
    assert provider_id_for_model("") is None
    assert provider_id_for_model(None) is None  # type: ignore[arg-type]
    assert provider_id_for_model("   ") is None


def test_provider_id_for_model_handles_db_failure_gracefully():
    """If model_pricing query fails (DB blip), we return None and let
    the caller fall back to endpoint_for_model. No raise."""
    from v2 import stage_models as sm
    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0

    @contextmanager
    def _broken_cursor():
        raise RuntimeError("DB blip")
        yield  # unreachable

    with mock.patch("db.get_cursor", _broken_cursor):
        assert sm.provider_id_for_model("deepseek-v4-pro") is None


def test_upsert_auto_fills_provider_id_when_omitted():
    """The operator passes ONLY model_id; sm.upsert auto-fills
    provider_id from model_pricing. This is the strongly-typed
    contract: model_id IS the source of truth."""
    from v2 import stage_models as sm

    rows = [{"model_id": "deepseek-v4-pro", "provider_id": "deepseek_direct"}]

    @contextmanager
    def _ok_cursor():
        cur = mock.MagicMock()
        cur.fetchall.return_value = rows  # for the lookup
        cur.fetchone.return_value = {
            "id": 99, "stage": "routing", "priority": 1,
            "model_id": "deepseek-v4-pro", "provider": "bedrock",
            "provider_id": "deepseek_direct",
            "enabled": True, "notes": None, "updated_at": "x",
        }
        yield cur

    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0
    with mock.patch("db.get_cursor", _ok_cursor):
        result = sm.upsert(
            stage="routing", priority=1,
            model_id="deepseek-v4-pro",
            # NO provider_id supplied
        )
    assert result["provider_id"] == "deepseek_direct", (
        f"Upsert did not auto-fill provider_id. Got: {result!r}"
    )


def test_upsert_keeps_caller_supplied_provider_id_when_matching():
    """When caller passes a matching provider_id, it's preserved
    (auto-fill only triggers on empty)."""
    from v2 import stage_models as sm

    rows = [{"model_id": "deepseek-v4-pro", "provider_id": "deepseek_direct"}]

    @contextmanager
    def _ok_cursor():
        cur = mock.MagicMock()
        cur.fetchall.return_value = rows
        cur.fetchone.return_value = {
            "id": 99, "stage": "routing", "priority": 1,
            "model_id": "deepseek-v4-pro", "provider": "openai",
            "provider_id": "deepseek_direct",
            "enabled": True, "notes": None, "updated_at": "x",
        }
        yield cur

    sm._PROVIDER_ID_LOOKUP_CACHE = {}
    sm._PROVIDER_ID_LOOKUP_TS = 0.0
    with mock.patch("db.get_cursor", _ok_cursor):
        result = sm.upsert(
            stage="routing", priority=1,
            model_id="deepseek-v4-pro",
            provider_id="deepseek_direct",  # matches canonical
        )
    assert result["provider_id"] == "deepseek_direct"
