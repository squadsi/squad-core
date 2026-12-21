"""Identifying detail for unrepaired cross-spec residual drift rows, for the
finalize contract receipt — so a `xspec_enforce_residual: N` event
SELF-EXPLAINS which contract / endpoint / reason stayed in violation, without
hand-querying `contract_registry` (observability gap found 2026-10-19).

Pure + unit-tested; lives here (not in the pipeline god-module) so the
telemetry formatting has a real home.
"""
from __future__ import annotations

# The identifying fields of a residual drift row (= the raw drift rows built in
# contract_registry.py). Excludes the bulky `directive`.
_WHITELIST = (
    "contract_id", "side", "reason", "no_facts", "param_only",
    "party_key", "treaty_endpoint", "emitted_endpoint", "error",
)


def xspec_residual_detail(residual: list) -> list:
    """Whitelisted fields of each unrepaired residual row, capped 20 rows ×
    200 chars/field. `treaty_endpoint` = the expected route; `emitted_endpoint`
    = what the party actually emitted; `error` = the enforce_crashed trace."""
    out: list = []
    for _r in (residual or [])[:20]:
        if not isinstance(_r, dict):
            continue
        out.append({
            _k: str(_r.get(_k))[:200]
            for _k in _WHITELIST
            if _r.get(_k) is not None
        })
    return out
