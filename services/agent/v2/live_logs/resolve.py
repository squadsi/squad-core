"""v2/live_logs/resolve.py — turn a project's stored binding into a live
LogSource, and gate the whole capability .

Binding model (no schema change): the tenant's provider credentials live in the
existing `integrations` row (config JSONB); each project selects its target under
`projects.settings.deployment_topology.log_source`, e.g.
    {"provider": "aws", "region": "eu-west-1",
     "log_groups": ["/aws/eb/Apiv1-env-2"]}
The secret bits (role_arn / external_id / token) come from the tenant integration
config, merged here — so a project references a connection without re-storing
secrets. Pure resolution; never raises.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.live_logs.resolve")


def live_logs_enabled() -> bool:
    return True


def project_log_binding(project: dict) -> dict:
    """The project's log-source binding from
    projects.settings.deployment_topology.log_source, or {}. Pure."""
    if not isinstance(project, dict):
        return {}
    settings = project.get("settings") or {}
    if isinstance(settings, str):
        return {}
    topo = settings.get("deployment_topology") or {}
    return (topo.get("log_source") or {}) if isinstance(topo, dict) else {}


def resolve_log_source(
    *, project: dict, integration_config: Optional[dict] = None,
    client_factory: Any = None,
) -> Optional[Any]:
    """Build the LogSource for a project from its binding + the tenant provider
    integration config. Returns None when live-logs is off, the project has no
    binding, or the provider is unknown/unconfigured. Never raises."""
    if not live_logs_enabled():
        return None
    try:
        binding = project_log_binding(project)
        provider = str(binding.get("provider") or "").strip().lower()
        if not provider:
            return None
        merged = {**(integration_config or {}), **binding}
        if provider in ("aws", "cloudwatch"):
            from .cloudwatch import CloudWatchLogSource, config_from_dict
            cfg = config_from_dict(merged)
            if not cfg.is_valid():
                _log.debug("live_logs.resolve_incomplete", provider=provider)
                return None
            return CloudWatchLogSource(cfg, client_factory=client_factory)
        # gcp / digitalocean / http_logs / sentry → P5 adapters.
        _log.debug("live_logs.resolve_unsupported_provider", provider=provider)
        return None
    except Exception as e:  # noqa: BLE001 — resolution must never raise
        _log.warning("live_logs.resolve_failed", error=type(e).__name__)
        return None


def build_project_source(
    project: dict, project_id: str, *, client_factory: Any = None,
) -> Optional[Any]:
    """Build a read-only LogSource for a project from its binding + the stored
    integration credentials — WITHOUT the diagnosis mode-gate.

    `resolve_log_source` returns None whenever live-logs diagnosis is off; but
    /find and the incident sweep must be able to READ a customer's logs the moment
    they connect them, independent of whether diagnosis USES them. Returns None
    when the project isn't connected/configured. Never raises."""
    try:
        binding = project_log_binding(project)
        provider = str(binding.get("provider") or "").strip().lower()
        if provider not in ("aws", "cloudwatch"):
            return None
        from .cloudwatch import CloudWatchLogSource, config_from_dict
        from .diagnose import _load_integration_config
        cfg = config_from_dict({**_load_integration_config(project_id), **binding})
        if not cfg.is_valid():
            return None
        return CloudWatchLogSource(cfg, client_factory=client_factory)
    except Exception as e:  # noqa: BLE001 — reading logs must never raise
        _log.warning("live_logs.build_source_failed", error=type(e).__name__)
        return None


__all__ = ["live_logs_enabled", "project_log_binding",
    "resolve_log_source", "build_project_source",
]
