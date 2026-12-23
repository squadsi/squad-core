"""claude-opus-plan preset (model comparison 2026-12-23, run C4): Claude Opus 5.6 rejects
temperature=0, so spec_generation failed and the user got «Something went wrong preparing the
plan»; `preset apply` had printed «ok» for every stage because it only resolved the models.

Pinned here: the per-model parameter policy comes from models.json (temperature omitted for
Opus 5.6, every other model unchanged), the LiteLLM wrapper applies it to every call, and
`preset apply` makes one live smoke call per preset model and exits 1 when one fails."""
from __future__ import annotations

import model_params
import model_setup as ms


# ── per-model parameter policy ─────────────────────────────────────────────
def test_opus_5_6_temperature_is_omitted_by_data():
    assert model_params.temperature_policy("anthropic/claude-opus-5-6") == "omit"
    assert model_params.temperature_policy("claude-opus-5-6", "anthropic_api") == "omit"
    kw = {"model": "anthropic/claude-opus-5-6", "temperature": 0.0, "max_tokens": 5}
    assert "temperature" not in model_params.apply(kw)
    assert kw["max_tokens"] == 5


def test_models_that_accept_temperature_keep_the_callers_value():
    for model in ("openai/deepseek-v4-pro", "openai/deepseek-v4-flash", "anthropic/claude-opus-5-5",
                  "local_openai/qwen3-coder:30b", "some-unknown-model"):
        kw = {"model": model, "temperature": 0.0}
        assert model_params.apply(kw)["temperature"] == 0.0, model


def test_fixed_1_policy_forces_one(monkeypatch):
    monkeypatch.setattr(model_params, "temperature_policy", lambda m, p="": "fixed_1")
    assert model_params.apply({"model": "x", "temperature": 0.2})["temperature"] == 1.0


def test_apply_without_temperature_is_a_no_op():
    kw = {"model": "anthropic/claude-opus-5-6", "max_tokens": 1}
    assert model_params.apply(kw) == {"model": "anthropic/claude-opus-5-6", "max_tokens": 1}


def test_safe_temperature_reads_the_policy_and_leaves_others_alone():
    from claude_runner import _safe_temperature

    assert _safe_temperature("anthropic/claude-opus-5-6", 0) == 1.0
    assert _safe_temperature("openai/deepseek-v4-pro", 0) == 0
    assert _safe_temperature("anthropic/claude-opus-5-5", 0) == 0


def test_litellm_wrapper_drops_the_unsupported_temperature(monkeypatch):
    from cost import litellm_hook

    seen: list[dict] = []

    def fake_completion(*args, **kwargs):
        seen.append(dict(kwargs))
        return object()

    wrapped = litellm_hook._wrap_completion(fake_completion)
    wrapped(model="anthropic/claude-opus-5-6", messages=[], temperature=0.0)
    wrapped(model="openai/deepseek-v4-pro", messages=[], temperature=0.0)
    assert "temperature" not in seen[0]
    assert seen[1]["temperature"] == 0.0


# ── preset smoke check ─────────────────────────────────────────────────────
class _Adapter:
    litellm_prefix = "anthropic"

    def safe_temperature(self, model, t):
        from claude_runner import _safe_temperature

        return _safe_temperature(model, t)

    def build_kwargs(self, prow, model, base):
        return {}


def _fake_adapters(monkeypatch):
    from v2 import provider_adapter

    monkeypatch.setattr(provider_adapter, "adapter_for_provider_id", lambda pid: (object(), _Adapter()))


def test_smoke_check_calls_each_preset_model_once_with_the_pipeline_parameters(monkeypatch):
    _fake_adapters(monkeypatch)
    calls: list[dict] = []
    rows = ms.smoke_check("claude-opus-plan", call=lambda kw: calls.append(dict(kw)))
    refs = sorted(r["ref"] for r in rows)
    assert refs == ["anthropic_api/claude-haiku-5-5", "anthropic_api/claude-opus-5-6",
                    "anthropic_api/claude-sonnet-5-6"]
    assert len(calls) == 3 and all(r["ok"] for r in rows)
    opus = next(c for c in calls if c["model"].endswith("claude-opus-5-6"))
    assert "temperature" not in opus and opus["max_tokens"] == 16
    opus_row = next(r for r in rows if r["ref"].endswith("opus-5-6"))
    assert set(opus_row["stages"]) == {"planning", "spec_generation", "static_repair"}


def test_smoke_check_reports_a_rejecting_model_and_masks_secrets(monkeypatch):
    _fake_adapters(monkeypatch)
    fake_key = "sk-" + "a" * 30

    def call(kw):
        if kw["model"].endswith("deepseek-v4-pro"):
            raise RuntimeError(f"UnsupportedParamsError: bad temperature (key {fake_key})")

    rows = {r["ref"]: r for r in ms.smoke_check("claude-plan-deepseek-code", call=call)}
    bad = rows["deepseek_direct/deepseek-v4-pro"]
    assert bad["ok"] is False and "UnsupportedParamsError" in bad["error"]
    assert fake_key not in bad["error"]
    assert "execution" in bad["stages"] and "static_repair" not in bad["stages"]
    assert rows["anthropic_api/claude-sonnet-5-6"]["ok"] is True


def test_smoke_check_names_an_unconfigured_provider(monkeypatch):
    from v2 import provider_adapter

    monkeypatch.setattr(provider_adapter, "adapter_for_provider_id", lambda pid: (None, None))
    rows = ms.smoke_check("deepseek-pro", call=lambda kw: None)
    assert rows and all(not r["ok"] and "not configured" in r["error"] for r in rows)


def _cli(monkeypatch, smoke_rows, complete=True):
    from tools import first_run

    monkeypatch.setattr(ms, "apply_preset", lambda n: {"preset": n, "stages": 3, "providers": ["p"],
                                                       "missing_keys": []})
    monkeypatch.setattr(ms, "coverage", lambda: {"complete": complete, "missing": [] if complete else ["planning"],
                                                 "stages": {"planning": {"usable": complete, "model": "m",
                                                                         "error": ""}}})
    called: list[str] = []

    def fake_smoke(name, call=None):
        called.append(name)
        return smoke_rows
    monkeypatch.setattr(ms, "smoke_check", fake_smoke)
    return first_run, called


def test_preset_apply_exits_1_when_a_model_fails_the_smoke_call(monkeypatch, capsys):
    first_run, called = _cli(monkeypatch, [
        {"ref": "anthropic_api/claude-opus-5-6", "stages": ["planning"], "ok": False,
         "error": "UnsupportedParamsError: temperature"},
        {"ref": "anthropic_api/claude-sonnet-5-6", "stages": ["execution"], "ok": True, "error": ""}])
    assert first_run.main(["preset", "apply", "claude-opus-plan"]) == 1
    err = capsys.readouterr().err
    assert called == ["claude-opus-plan"] and "smoke FAIL anthropic_api/claude-opus-5-6" in err


def test_preset_apply_passes_when_every_model_answers(monkeypatch, capsys):
    first_run, _ = _cli(monkeypatch, [{"ref": "a/b", "stages": ["planning"], "ok": True, "error": ""}])
    assert first_run.main(["preset", "apply", "claude"]) == 0
    assert "smoke ok   a/b" in capsys.readouterr().out


def test_no_smoke_skips_the_live_calls(monkeypatch):
    first_run, called = _cli(monkeypatch, [])
    assert first_run.main(["preset", "apply", "claude", "--no-smoke"]) == 0
    assert called == []


def test_incomplete_setup_does_not_spend_on_smoke_calls(monkeypatch):
    first_run, called = _cli(monkeypatch, [], complete=False)
    assert first_run.main(["preset", "apply", "claude"]) == 1
    assert called == []
