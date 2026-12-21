"""Ops KPI for plan-haiku-first / plan-capture-fix (2026-11-03).

Read-only. Every planning cost row carries costs.metadata.planner_tier
(haiku | sonnet_fallback | sonnet_direct) + escalation_reason / direct_reason
when plan-haiku-first is on. `kpi(cur, since)` returns:

  * per-tier calls / todos / $ / median output tokens (adaptive-thinking watch);
  * first-try capture rate = Haiku todos that never escalated / Haiku todos;
  * escalation rate + reasons, direct (ineligible) reasons;
  * attempts per todo (planning runs split on a >10 min gap) per tier;
  * planning $ per MERGED step (epic_specs.status='merged'), Haiku-touched vs not.

Used by ~/projects/sq-tools/host_haiku_plan_kpi.sh (docker exec in prod).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

ROWS_SQL = """
select todo_id, spec_id, ts, model,
       coalesce(metadata->>'planner_tier', '') tier,
       coalesce(metadata->>'escalation_reason', '') esc,
       coalesce(metadata->>'direct_reason', '') dr,
       coalesce(output_tokens, 0) out_tok,
       coalesce(amount_micros, amount_cents * 10000, 0) micros
from costs
where coalesce(stage, metadata->>'stage') = 'planning' and ts >= %s
order by ts
"""

MERGED_SQL = """
select es.spec_id from epic_specs es
where es.spec_id = any(%s) and es.status = 'merged'
"""


def _med(xs: list) -> float:
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0


def kpi(cur: Any, since: str) -> dict:
    cur.execute(ROWS_SQL, (since,))
    rows = cur.fetchall()
    by_tier: dict = defaultdict(lambda: {"calls": 0, "todos": set(), "usd": 0.0, "out": []})
    todo_tiers: dict = defaultdict(set)
    esc: dict = defaultdict(int)
    direct: dict = defaultdict(int)
    todo_rows: dict = defaultdict(list)
    spec_usd: dict = defaultdict(float)
    spec_haiku: set = set()
    seen_esc: set = set()
    seen_dir: set = set()
    for todo_id, spec_id, ts, _model, tier, e, d, out_tok, micros in rows:
        t = tier or "untagged"
        b = by_tier[t]
        b["calls"] += 1
        b["usd"] += (micros or 0) / 1e6
        b["out"].append(out_tok or 0)
        if todo_id:
            b["todos"].add(todo_id)
            todo_tiers[todo_id].add(t)
            todo_rows[todo_id].append((ts, t))
            if e and (todo_id, e) not in seen_esc:
                seen_esc.add((todo_id, e))
                esc[e] += 1
            if d and (todo_id, d) not in seen_dir:
                seen_dir.add((todo_id, d))
                direct[d] += 1
        if spec_id:
            spec_usd[spec_id] += (micros or 0) / 1e6
            if t in ("haiku", "sonnet_fallback"):
                spec_haiku.add(spec_id)
    haiku_todos = [k for k, v in todo_tiers.items() if "haiku" in v]
    escalated = [k for k in haiku_todos if "sonnet_fallback" in todo_tiers[k]]
    attempts: dict = defaultdict(list)
    for k, lst in todo_rows.items():
        n = 1
        for a, b in zip(lst, lst[1:]):
            if (b[0] - a[0]).total_seconds() > 600:
                n += 1
        first = "haiku" if "haiku" in todo_tiers[k] else sorted(todo_tiers[k])[0]
        attempts[first].append(n)
    merged: set = set()
    if spec_usd:
        cur.execute(MERGED_SQL, (list(spec_usd),))
        merged = {r[0] for r in cur.fetchall()}
    mh = [spec_usd[s] for s in merged if s in spec_haiku]
    mn = [spec_usd[s] for s in merged if s not in spec_haiku]
    return {
        "since": since,
        "tiers": {t: {"calls": b["calls"], "todos": len(b["todos"]), "usd": round(b["usd"], 3),
                      "med_out_tokens": _med(b["out"]), "max_out_tokens": max(b["out"] or [0])}
                  for t, b in by_tier.items()},
        "haiku_todos": len(haiku_todos),
        "first_try_capture_rate": round(1 - len(escalated) / len(haiku_todos), 3) if haiku_todos else None,
        "escalation_rate": round(len(escalated) / len(haiku_todos), 3) if haiku_todos else None,
        "escalation_reasons": dict(sorted(esc.items(), key=lambda kv: -kv[1])),
        "direct_reasons": dict(sorted(direct.items(), key=lambda kv: -kv[1])),
        "attempts_per_todo": {t: {"todos": len(v), "avg": round(sum(v) / len(v), 2), "max": max(v)}
                              for t, v in attempts.items() if v},
        "merged_steps": {"haiku_touched": len(mh), "usd_per_step_haiku": round(sum(mh) / len(mh), 3) if mh else None,
                         "sonnet_only": len(mn), "usd_per_step_sonnet": round(sum(mn) / len(mn), 3) if mn else None},
    }
