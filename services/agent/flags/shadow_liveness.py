"""flags/shadow_liveness.py — a silent telemetry stream must be
VISIBLE (2026-07-22 lesson).

Both shadow streams (estimate_shadow, todo_disjointness) ran for 7 days
producing zero events — their hooks sat on paths prod specs never took, and
nothing surfaced the silence. This module fixes the observability half:
every emitted event bumps a DB-backed liveness record (feature_flags row,
key `shadow_liveness:<stream>` — zero-migration, survives deploys, readable
from ANY process), which /api/admin/flags/state now renders. A stream that
claims to be on but shows no events in N days is a red flag on the audit
page instead of a silent hole in a measurement window.

Prometheus counters are deliberately NOT the source of truth here: events
fire in the ARQ worker while the audit endpoint runs in the API process —
per-process counters read zero exactly when you look. Never raises.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("shadow_liveness")

_PREFIX = "shadow_liveness:"


def bump(stream: str) -> None:
    """Record one emitted event for `stream`. Best-effort read-modify-write —
    liveness needs 'recent and roughly how many', not exactness."""
    try:
        from flags import service as fs
        key = _PREFIX + stream
        prior: dict[str, Any] = {}
        try:
            raw = fs.get(key)  # walks global scope
            if raw:
                prior = json.loads(raw) if isinstance(raw, str) else {}
        except Exception as _prior_err:  # noqa: BLE001 — corrupt record must not stop the bump
            log.warning("shadow_liveness_prior_unreadable",
                        stream=stream, error=str(_prior_err))
            prior = {}
        fs.set_flag(key, value=json.dumps({
            "count": int(prior.get("count") or 0) + 1,
            "last_event_at": datetime.now(timezone.utc).isoformat(),
        }))
    except Exception as e:  # noqa: BLE001 — liveness must never break the caller
        log.warning("shadow_liveness_bump_failed", stream=stream, error=str(e))


def read_all(rows: list[dict]) -> dict[str, Optional[dict]]:
    """Extract liveness records from already-fetched feature_flags rows
    (the flag-state endpoint passes its list; pure, no I/O)."""
    out: dict[str, Optional[dict]] = {}
    for r in rows or []:
        key = str(r.get("key") or "")
        if key.startswith(_PREFIX):
            try:
                out[key[len(_PREFIX):]] = json.loads(r.get("value") or "{}")
            except Exception as _rec_err:  # noqa: BLE001
                log.warning("shadow_liveness_record_unreadable",
                            key=key, error=str(_rec_err))
                out[key[len(_PREFIX):]] = None
    return out


def is_liveness_key(key: str) -> bool:
    return str(key or "").startswith(_PREFIX)


__all__ = ["bump", "read_all", "is_liveness_key"]
