"""router_registry.py — which HTTP routers squad-core mounts, in order.

Core routers are listed in CORE_ROUTERS and MUST import (a broken core router
fails boot loudly). Extra routers come from installed plugins through the
Python entry-point group ``squad_core.routers`` (value = "module:attr" of an
APIRouter or of a callable ``install(app)``), or from SQ_EXTRA_ROUTERS
("pkg.mod:router,other.mod:install"). A plugin whose module is not installed
is skipped with a log line — it never breaks boot.

Order matters: FastAPI matches the first registered route.
"""
from __future__ import annotations

import importlib
import os
from importlib import metadata

from observability.logging import get_logger

_log = get_logger("router_registry")

CORE_ROUTERS: list[str] = [
    "api.auth:router",
    "api.chat_cli:router",
    "api.admin:router",
    "api.ops_pipeline_events:router",
    "api.admin_spec_review:router",
    "api.admin_previews:router",
    "api.admin_specs_lifecycle:router",
    "api.admin_po:router",
    "api.admin_stage_models:router",
    "api.admin_stage_presets:router",
    "api.admin_failure_modes:router",
    "api.live_stream:router",
    "api.goal_run_shots:router",
    "api.admin_llm_providers:router",
    "api.admin_costs:router",
    "api.admin_benchmark:router",
    "api.ops_v2:router",
    "api.admin_spec_timeline:router",
    "api.admin_spec_events:router",
    "api.admin_experiment:router",
    "api.admin_flag_state:router",
    "api.admin_latency:router",
    "api.admin_atlas:router",
    "api.time_saved:router",
    "api.entities:router",
    "api.specs:router",
    "api.initiatives:router",
    "api.github_oauth:router",
    "api.github_app:router",
    "routers.vibe_files:router",
    "routers.best_practices:router",
    "routers.indexing:router",
    "api.ops:router",
    "channels.api:router",
    "api.setup:router",
]


def _resolve(spec: str):
    mod_name, _, attr = spec.partition(":")
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr or "router")


def _mount(app, obj, spec: str) -> None:
    if hasattr(obj, "routes"):
        app.include_router(obj)
    elif callable(obj):
        obj(app)
    else:
        raise TypeError(f"{spec} is neither an APIRouter nor install(app)")


def plugin_specs() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        for ep in metadata.entry_points(group="squad_core.routers"):
            out.append((ep.name, ep.value))
    except Exception as e:  # noqa: BLE001
        _log.warning("router_registry.entry_points_failed", error=type(e).__name__)
    for raw in (os.getenv("SQ_EXTRA_ROUTERS") or "").split(","):
        if raw.strip():
            out.append((raw.strip(), raw.strip()))
    return out


def load_routers(app) -> dict:
    loaded, skipped = [], []
    for spec in CORE_ROUTERS:
        _mount(app, _resolve(spec), spec)
        loaded.append(spec)
    for name, spec in plugin_specs():
        try:
            _mount(app, _resolve(spec), spec)
            loaded.append(spec)
        except ModuleNotFoundError as e:
            skipped.append(spec)
            _log.warning("router_registry.plugin_missing", plugin=name, module=str(e.name))
    _log.info("router_registry.loaded", core=len(CORE_ROUTERS), total=len(loaded), skipped=len(skipped))
    return {"loaded": loaded, "skipped": skipped}
