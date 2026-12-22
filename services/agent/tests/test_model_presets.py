"""Models phase 2: provider-neutral presets as data (model_presets/*.json)."""
from __future__ import annotations

import pytest

import model_setup as ms


def test_shipped_preset_data_is_consistent():
    assert ms.validate_data() == []


def test_the_presets_exist_and_cover_every_required_tier():
    assert set(ms.presets()) == {"cheapest", "best-quality", "all-chinese", "fully-local", "deepseek-pro", "claude",
                                 "claude-plan-deepseek-code", "claude-opus-plan"}
    req = [t for t, v in ms.tiers().items() if v.get("required")]
    for name, p in ms.presets().items():
        assert all(p["tiers"].get(t) for t in req), name


def test_every_model_has_capabilities_and_a_price():
    for ref, m in ms.load_data()["models"]["models"].items():
        assert ref == f"{m['provider_id']}/{m['model']}"
        for cap in ("tools", "json_mode", "vision"):
            assert isinstance(m[cap], bool), (ref, cap)
        assert "context_tokens" in m and m.get("source")
        pr = ms.price(ref)
        assert pr and pr["input"] >= 0 and pr["output"] >= 0, ref


def test_preset_rows_point_every_required_stage_at_one_model():
    rows = ms.preset_rows("cheapest")
    stages = [s for s, _p, _m in rows]
    assert set(ms.all_stages(required_only=True)) <= set(stages)
    assert len(stages) == len(set(stages))
    assert {p for _s, p, _m in rows} == {"deepseek_direct"}


def test_fully_local_needs_no_key_and_never_leaves_the_machine():
    p = ms.presets()["fully-local"]
    assert p["keys"] == []
    assert {pid for _s, pid, _m in ms.preset_rows("fully-local")} == {"local_openai"}


def test_unknown_preset_is_a_clear_error():
    with pytest.raises(KeyError, match="unknown preset"):
        ms.preset_rows("nope")


def test_coverage_is_incomplete_until_every_required_stage_resolves(monkeypatch):
    monkeypatch.setattr(ms, "stage_usable", lambda s: (s != "planning", "m" if s != "planning" else "",
                                                       "" if s != "planning" else "ModelNotConfigured"))
    cov = ms.coverage()
    assert cov["complete"] is False and cov["missing"] == ["planning"]
    monkeypatch.setattr(ms, "stage_usable", lambda s: (True, "m", ""))
    assert ms.coverage()["complete"] is True


def test_no_hidden_default_model_and_the_error_names_the_presets(monkeypatch):
    import claude_runner
    from model_policy import ModelNotConfigured
    from v2 import stage_models

    monkeypatch.delenv("SQ_DEFAULT_MODEL", raising=False)
    monkeypatch.setattr(stage_models, "get_stage_models", lambda stage: [])
    with pytest.raises(ModelNotConfigured, match="preset apply"):
        claude_runner._get_litellm_model("planning")


def test_hosted_bedrock_stage_defaults_are_removed_by_a_migration():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" /
           "114_provider_neutral_stage_defaults.py").read_text(encoding="utf-8")
    assert "DELETE FROM stage_model_config" in src and "enabled = FALSE" in src
