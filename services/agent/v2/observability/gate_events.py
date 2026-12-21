"""
v2/observability/gate_events.py — Phase 7 structured gate-event logger.

Every plan-quality gate (Phases 2.1-2.4 + 3.1-3.2 + future) emits a
single structured JSON line via `log_gate_decision()`. CloudWatch /
log-aggregators index these lines so the admin dashboard can answer:

  - Which gates blocked this session's plans?
  - Why?
  - Across the fleet, which gate fires most often?
  - Which tenant has the most blocks?

Output format (one line per call, prefixed `[GATE_EVENT]` for grep):

    [GATE_EVENT] {"timestamp_iso": "...", "session_id": "sess_x",
                  "milestone_id": "ms_y", "gate": "phase_3_1_prereq",
                  "verdict": "blocked", "reason_short": "...",
                  "tenant_id": "...", "project_id": "..."}

Failure mode: never raises. Best-effort emit — if json.dumps fails
on a value, fall back to str().
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

# Map of canonical gate IDs → human-readable names. Kept small and
# additive — every new gate appends here.
GATE_IDS = frozenset({
    "phase_2_1_hex_literal",
    "phase_2_2_tw_default",
    "phase_2_3_i18n",
    "phase_2_4_wrapper_removal",
    "phase_3_1_prereq",
    "phase_3_2_brand_source_verify",
    # Self-heal events (one per recoverable AI-failure pattern).
    # Verdict=pass means the silent retry succeeded; the customer
    # never saw the original failure. Verdict=blocked means the
    # retry also failed and the original error was surfaced.
    "self_heal_plan_invented_hex_literal",
    "self_heal_plan_invented_tailwind_default",
    "self_heal_plan_missing_prerequisites",
    "self_heal_plan_token_values_mismatch_source",
    # Future:
    "phase_5_3_token_compliance",
    "phase_6_2_palette_match",
})

# Verdicts allowed in the verdict field.
GATE_VERDICTS = frozenset({"pass", "blocked", "skipped", "error"})


def log_gate_decision(
    *,
    gate: str,
    verdict: str,
    reason_short: str = "",
    session_id: str = "",
    milestone_id: str = "",
    tenant_id: str = "",
    project_id: str = "",
    extra: Optional[dict] = None,
) -> None:
    """Emit one structured gate-decision log line.

    Args:
      gate: canonical gate ID (see `GATE_IDS`). Free strings are
        accepted but logged with `gate_unknown=true` so dashboards
        can flag schema drift.
      verdict: pass | blocked | skipped | error.
      reason_short: machine-stable reason key from the gate's
        return value. Long human-readable text goes elsewhere.
      session_id, milestone_id, tenant_id, project_id: scoping ids.
      extra: extra k/v pairs (e.g. `{"invented_hex": ["#ec5252"]}`).
        Keys must be JSON-serialisable. Non-serialisable values are
        coerced via str().
    """
    rec: dict[str, Any] = {
        "timestamp_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "session_id": session_id or "",
        "milestone_id": milestone_id or "",
        "gate": gate or "",
        "verdict": verdict or "",
        "reason_short": (reason_short or "")[:200],
        "tenant_id": tenant_id or "",
        "project_id": project_id or "",
    }
    if gate not in GATE_IDS:
        rec["gate_unknown"] = True
    if verdict not in GATE_VERDICTS:
        rec["verdict_unknown"] = True
    if extra:
        for k, v in extra.items():
            if isinstance(k, str):
                try:
                    json.dumps(v)
                    rec[f"x_{k}"] = v
                except (TypeError, ValueError):
                    rec[f"x_{k}"] = str(v)[:200]
    try:
        line = json.dumps(rec, separators=(",", ":"), ensure_ascii=False)
    except Exception:
        # Last-resort: emit the dict's repr — never let logging crash
        # production. Caller should prefer fixing the value upstream.
        line = repr(rec)[:1000]
    # Prefix `[GATE_EVENT]` so log aggregators can grep+parse without
    # ambiguity. CloudWatch metric filters key off this prefix.
    print(f"[GATE_EVENT] {line}", flush=True)


__all__ = ["GATE_IDS", "GATE_VERDICTS", "log_gate_decision"]
