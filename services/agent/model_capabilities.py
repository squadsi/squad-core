"""model_capabilities — what a model can do, from the per-model capability list.

The resolver used to guess capabilities from the model NAME (substring rules
such as ``"deepseek" in model`` -> 384K output). squad-core reads them
from data instead:

  model_presets/models.json   shipped list: "<provider_id>/<model>" ->
                              tools, json_mode, vision, context_tokens,
                              max_output_tokens, source
  $SQ_MODELS_FILE             optional operator file with the same shape,
                              merged on top (local / custom models)

Each stage tier in presets.json declares what its stages need (needs: tools /
json_mode / vision; optional min_context_tokens). require() raises
ModelCapabilityMissing — a clear, actionable error — when the model chosen
for a stage is KNOWN to lack one of them.

A model missing from both lists is "unknown": allowed (one warning per model)
unless SQ_MODEL_CAPS_UNKNOWN=refuse. Pure apart from reading the JSON files;
no DB, no network.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

from model_policy import ModelNotConfigured
from observability.logging import get_logger

_log = get_logger("model_capabilities")
_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_presets")
BOOL_CAPS = ("tools", "json_mode", "vision")
_warned: set = set()


class ModelCapabilityMissing(ModelNotConfigured):
    """The model chosen for a stage lacks a capability the stage requires."""


@dataclass(frozen=True)
class Capabilities:
    ref: str                       # "<provider_id>/<model>" ('' when unknown)
    known: bool
    tools: Optional[bool] = None
    json_mode: Optional[bool] = None
    vision: Optional[bool] = None
    context_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    source: str = ""
    extra: dict = field(default_factory=dict, compare=False)

    def has(self, cap: str) -> Optional[bool]:
        return getattr(self, cap, None) if cap in BOOL_CAPS else None


# ── data ─────────────────────────────────────────────────────────────────
@lru_cache(maxsize=4)
def _load(extra_path: str) -> dict:
    with open(os.path.join(_DIR, "models.json"), encoding="utf-8") as f:
        models = dict(json.load(f).get("models") or {})
    if extra_path:
        try:
            with open(extra_path, encoding="utf-8") as f:
                raw = json.load(f)
            models.update((raw.get("models") if isinstance(raw, dict) and "models" in raw else raw) or {})
        except (OSError, ValueError) as e:
            _log.warning("model_capabilities.extra_file_unreadable", path=extra_path, error=type(e).__name__)
    return models


def all_models() -> dict:
    return _load((os.getenv("SQ_MODELS_FILE") or "").strip())


@lru_cache(maxsize=1)
def _tiers() -> dict:
    with open(os.path.join(_DIR, "presets.json"), encoding="utf-8") as f:
        return json.load(f).get("tiers") or {}


def reload() -> None:
    """Drop the caches (tests, or after editing SQ_MODELS_FILE)."""
    for fn in (_load, _tiers):
        getattr(fn, "cache_clear", lambda: None)()
    _warned.clear()


# ── lookup ───────────────────────────────────────────────────────────────
def _candidates(model: str, provider: str) -> list:
    """Keys to try, most specific first. model may carry a litellm prefix
    (openai/deepseek-v4-pro) or be the bare id; provider is the stage row's
    provider_id."""
    m = (model or "").strip()
    p = (provider or "").strip()
    bare = m.split("/", 1)[1] if "/" in m else m
    out: list = []
    for k in (f"{p}/{m}" if p else "", f"{p}/{bare}" if p else "", m):
        if k and k not in out:
            out.append(k)
    return out


def lookup(model: str, provider: str = "") -> Capabilities:
    models = all_models()
    for key in _candidates(model, provider):
        row = models.get(key)
        if isinstance(row, dict):
            return _from_row(key, row)
    if not provider:   # a bare id listed under exactly one provider
        bare = (model or "").split("/", 1)[-1]
        hits = [(k, v) for k, v in models.items() if isinstance(v, dict) and v.get("model") == bare]
        if len(hits) == 1:
            return _from_row(*hits[0])
    return Capabilities(ref="", known=False)


def _from_row(key: str, row: dict) -> Capabilities:
    def _b(v):
        return None if v is None else bool(v)

    def _i(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return int(v)
        return int(v.strip()) if isinstance(v, str) and v.strip().isdigit() else None
    std = {"provider_id", "model", "tools", "json_mode", "vision", "context_tokens", "max_output_tokens", "source"}
    return Capabilities(ref=key, known=True, tools=_b(row.get("tools")), json_mode=_b(row.get("json_mode")),
                        vision=_b(row.get("vision")), context_tokens=_i(row.get("context_tokens")),
                        max_output_tokens=_i(row.get("max_output_tokens")), source=str(row.get("source") or ""),
                        extra={k: v for k, v in row.items() if k not in std})


# ── stage requirements ───────────────────────────────────────────────────
def stage_needs(stage: str) -> dict:
    """{"caps": [...], "min_context_tokens": int|None, "tier": str|None} for a stage."""
    for name, t in _tiers().items():
        if stage in (t.get("stages") or []):
            caps = [c for c in (t.get("needs") or []) if c in BOOL_CAPS]
            mc = t.get("min_context_tokens")
            return {"caps": caps, "min_context_tokens": int(mc) if mc else None, "tier": name}
    return {"caps": [], "min_context_tokens": None, "tier": None}


def missing(stage: str, caps: Capabilities, extra_needs: tuple = ()) -> list:
    """What the stage needs that this model is LISTED as lacking (null = not verified, not counted)."""
    need = stage_needs(stage)
    wanted = list(need["caps"]) + [c for c in extra_needs if c in BOOL_CAPS]
    out = [c for c in wanted if caps.has(c) is False]
    mc = need["min_context_tokens"]
    if mc and caps.context_tokens is not None and caps.context_tokens < mc:
        out.append(f"context_tokens>={mc} (model has {caps.context_tokens})")
    return list(dict.fromkeys(out))


def unknown_policy() -> str:
    v = (os.getenv("SQ_MODEL_CAPS_UNKNOWN", "allow") or "allow").strip().lower()
    return v if v in ("allow", "refuse") else "allow"


def require(stage: str, model: str, provider: str = "", extra_needs: tuple = ()) -> Capabilities:
    """Raise ModelCapabilityMissing when model cannot serve stage; else return its capabilities."""
    caps = lookup(model, provider)
    label = f"{provider}/{(model or '').split('/', 1)[-1]}" if provider else (model or "")
    if not caps.known:
        needs = stage_needs(stage)["caps"] + [c for c in extra_needs if c in BOOL_CAPS]
        if unknown_policy() == "refuse" and needs:
            raise ModelCapabilityMissing(
                f"stage '{stage}' needs {', '.join(needs)}, but model {label} is not in the capability list "
                "(model_presets/models.json or SQ_MODELS_FILE). Add it with its capabilities, or set "
                "SQ_MODEL_CAPS_UNKNOWN=allow.")
        if label not in _warned:
            _warned.add(label)
            _log.warning("model_capabilities.unknown_model", model=label, stage=stage,
                         hint="add it to SQ_MODELS_FILE to have its capabilities checked")
        return caps
    lack = missing(stage, caps, extra_needs)
    if lack:
        tier = stage_needs(stage)["tier"] or "this"
        raise ModelCapabilityMissing(
            f"stage '{stage}' ({tier} tier) needs {', '.join(lack)}, which model {caps.ref} does not support "
            f"(capability list: {caps.source or 'models.json'}). Pick a model that has it for this stage "
            "(Admin -> Models, python -m tools.first_run use-model, or another preset).")
    return caps


def capable(stage: str, model: str, provider: str = "") -> bool:
    """require() without raising: False when the model is listed as lacking a need (or is unknown under refuse)."""
    caps = lookup(model, provider)
    if not caps.known:
        return not (unknown_policy() == "refuse" and stage_needs(stage)["caps"])
    return not missing(stage, caps)


def max_output_tokens(model: str, provider: str = "", default: Optional[int] = None) -> Optional[int]:
    """The listed output cap, or default when the model is unknown / its cap not verified."""
    caps = lookup(model, provider)
    return caps.max_output_tokens if caps.max_output_tokens else default
