"""model_policy.py — squad-core model-selection policy (no hidden fallbacks).

* ModelNotConfigured: raised when a stage has no usable model.
* model_fallback_on(): chain fallback, opt-in (SQ_MODEL_FALLBACK=on).
* explicit_default_model(): the only default model, set by the operator
  (SQ_DEFAULT_MODEL + SQ_DEFAULT_MODEL_PROVIDER).
"""
from __future__ import annotations

import os

_ON = {"1", "true", "yes", "on"}


class ModelNotConfigured(RuntimeError):
    """A stage has no usable model (nothing configured, or its provider key is
    missing). Never silently replaced."""


def model_fallback_on() -> bool:
    return os.getenv("SQ_MODEL_FALLBACK", "off").strip().lower() in _ON


def explicit_default_model() -> tuple[str, str]:
    m = (os.getenv("SQ_DEFAULT_MODEL") or "").strip()
    p = (os.getenv("SQ_DEFAULT_MODEL_PROVIDER") or "").strip()
    return (m, p) if m and p else ("", "")


def not_usable(task_type: str, chain: list, *, primary_only: bool = False) -> ModelNotConfigured:
    """The clear error for a stage whose model cannot be used."""
    if primary_only and chain:
        m0, p0 = chain[0]
        return ModelNotConfigured(
            f"stage '{task_type}': primary model {m0} needs provider '{p0}', whose API key is not set. "
            "Set the key, change the stage model in Admin -> Models, or opt in to chain fallback "
            "with SQ_MODEL_FALLBACK=on.")
    if chain:
        missing = ", ".join(sorted({p for _, p in chain}))
        return ModelNotConfigured(
            f"stage '{task_type}': no configured model is usable — API key missing for provider(s): {missing}.")
    return ModelNotConfigured(
        f"stage '{task_type}': no model configured. Pick a preset (python -m tools.first_run preset apply "
        "cheapest|best-quality|all-chinese|fully-local), choose models in Admin -> Models, "
        "or set SQ_DEFAULT_MODEL + SQ_DEFAULT_MODEL_PROVIDER.")
