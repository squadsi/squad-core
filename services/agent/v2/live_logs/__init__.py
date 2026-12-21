"""v2/live_logs — Observability Integrations foundation (P1, 2026-08-07).

Lets Squad OBSERVE the customer's running system during diagnosis by reading the
LOGS behind a failure — the signal that manually cracked the SCORM 7×-failure
(`Session not found for RuntimeId`). Customer-connected + customer-controlled:
each tenant links a provider (AWS/GCP/DO/…) on the existing `integrations`
framework, and each project binds to its deploy's log source under
`projects.settings.deployment_topology.log_source`.

This package is the BACKEND FOUNDATION:
  * sources  — LogLine/LogQuery, the LogSource protocol, and the PURE
               signal-extraction engine (raw log lines → ranked error signals +
               intermittency detection).
  * cloudwatch — the first provider adapter (read-only, AssumeRole+ExternalId).
  * resolve — resolve a project's configured LogSource.

No diagnosis wiring yet (that's P3, shadow-first). Everything is read-only,
never raises, and (default off ⇒ inert).
"""
from __future__ import annotations

from .sources import (
    LogLine,
    LogQuery,
    LogSignal,
    extract_signals,
    normalize_message,
)

__all__ = [
    "LogLine", "LogQuery", "LogSignal", "extract_signals", "normalize_message",
]
