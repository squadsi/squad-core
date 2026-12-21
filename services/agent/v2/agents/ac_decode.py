"""v2/agents/ac_decode.py — ac-decode (default on; migfix2 2026-11-10).

Forensic S-3T1YSE: specs.acceptance_criteria held JSON-ENCODED strings
('{"criterion": "…", "covered_by_todo_titles": ["…"]}') — the model sent each structured criterion
as a string, the spec generator treated it as a plain criterion, so the stored text was raw JSON
and every analysis.acceptance_coverage[*].covered_by_todo_titles was [] (coverage matching ran on
double-encoded text). decode() turns such a string back into the object it encodes (also when it
was encoded twice); anything else is returned unchanged. Pure; never raises.
"""
from __future__ import annotations

import json
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.ac_decode")
_OFF = {"off", "0", "false", "no"}


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unavailable → env / default
        _log.debug("ac_decode.flag_failed", error=type(e).__name__)
        return True


def decode(entry: Any) -> Any:
    """A criterion entry: a JSON string encoding {criterion, …} (once or twice) → that dict."""
    if not isinstance(entry, str) or not enabled():
        return entry
    cur: Any = entry
    for _ in range(3):
        s = cur.strip() if isinstance(cur, str) else ""
        if not (s.startswith("{") or (s.startswith('"') and s.endswith('"'))):
            break
        try:
            cur = json.loads(s)
        except ValueError as e:
            _log.debug("ac_decode.not_json", error=type(e).__name__)
            return entry
        if isinstance(cur, dict):
            return cur if str(cur.get("criterion") or "").strip() else entry
    return entry


def decode_all(entries: Any) -> Any:
    return [decode(e) for e in entries] if isinstance(entries, list) else entries


__all__ = ["decode", "decode_all", "enabled"]
