"""model_params — per-model request parameters, from the capability list (models.json).

Some models accept only their default sampling temperature: Claude Opus 5.6 rejects
temperature=0 ("claude-opus-5-6 does not support temperature=0.0. Only temperature=1 is
supported"), so a stage that asks for a deterministic call failed before it started (the
claude-opus-plan preset never produced a plan). The capability list says what each model
accepts instead of matching model names:

  "temperature": "omit"     the parameter is NOT sent (the provider's default is used)
  "temperature": "fixed_1"  always sent as 1.0
  (absent / "any")          sent as the caller asked

apply() is called once per request by the LiteLLM wrapper (cost/litellm_hook.py), so every
call site — quick_llm, the API shim, the static repair, the provider test, the preset smoke
check — gets the same rule. Pure: reads models.json / SQ_MODELS_FILE only.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("model_params")
POLICIES = ("any", "omit", "fixed_1")


def temperature_policy(model: str, provider: str = "") -> str:
    """'any' | 'omit' | 'fixed_1' for a model ref (litellm prefix or bare id both work)."""
    try:
        import model_capabilities as mcap

        caps = mcap.lookup(model or "", provider or "")
    except Exception as e:  # noqa: BLE001 - an unreadable list never blocks a call
        _log.warning("model_params.capabilities_unreadable", model=model, error=type(e).__name__)
        return "any"
    v = str((caps.extra or {}).get("temperature") or "any").strip().lower()
    return v if v in POLICIES else "any"


def apply(kwargs: dict) -> dict:
    """Make a litellm.completion kwargs dict valid for its model (in place; returns it)."""
    if not isinstance(kwargs, dict) or "temperature" not in kwargs:
        return kwargs
    pol = temperature_policy(str(kwargs.get("model") or ""), str(kwargs.get("provider_id") or ""))
    if pol == "omit":
        kwargs.pop("temperature", None)
    elif pol == "fixed_1":
        kwargs["temperature"] = 1.0
    return kwargs
