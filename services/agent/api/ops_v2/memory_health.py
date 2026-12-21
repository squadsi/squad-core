"""api/ops_v2/memory_health.py — Ops probe for Squad's memory + Jev (Phase 8).

GET /api/admin/v2/memory_health → per subsystem (repeat step, lessons,
recurrence, workspace memory, spec library, continuity, Jev) the 24 h / 14 d
event counts by op, last-seen age, errors and a red / green / idle status
(v2/memory_health.health). A red subsystem also lands in the Attention queue
(attention.py source 'memory_health'): it FAILED or went DEAD (0 events for
SQ_MEMORY_DEAD_H hours while specs were flowing). Counts only — no content.
"""
from __future__ import annotations

from api.ops_v2 import _common as c


def health() -> dict:
    from v2 import memory_health as mh  # noqa: PLC0415
    return mh.collect(c.rows)


def health_cached() -> dict:
    return c.cached("memory:health", 60, health)


def attention_items() -> list[dict]:
    h = health_cached()
    out = []
    for s in (h.get("subsystems") or []) if isinstance(h, dict) else []:
        if s.get("status") == "red":
            out.append({"subsystem": s.get("subsystem"), "why": s.get("why") or [],
                        "n24": s.get("n24"), "n14": s.get("n14"), "err24": s.get("err24"),
                        "last_age_s": s.get("last_age_s")})
    return out
