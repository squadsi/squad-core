"""scripts/backfill_project_costs.py — attribute PAST planning LLM calls to
their project where it is derivable (alembic 100 follow-up, 2026-10-26).

Before alembic 100 the Squad's planning calls for a project (kickoff turns,
sheet drafts, plan drafts, check-ins …) ran with an empty billing context:
costs rows with tenant_id / spec_id / initiative_id all NULL and stage
'metadata' (quick_llm). Nothing ties them to a project directly — but two
facts do, conservatively:

  1. WHEN: the call happened inside a window that belongs to the project —
     a durable initiative.* job of that project (jobs.started_at →
     completed_at, payload.initiative_id) or a kickoff exchange (customer turn
     → the Squad's reply, charter_json.kickoff.turns[].at);
  2. WHAT: quick_llm logs every call to llm_decisions (same model, same
     tokens, within 3 s) with the first 2000 chars of the answer — that answer
     must mention the project (a distinctive word of its name or goal).

Only rows meeting BOTH are attributed (tenant_id + initiative_id +
project_stage, metadata.attributed_by = "backfill_100" so it can be undone).
Everything else stays unattributed; initiatives.cost_tracked_since keeps
marking "planning before <date> not fully attributed".

Usage (inside the agent container):  python scripts/backfill_project_costs.py [--apply]
Default is a dry run that prints what would change. statement_timeout 5 s.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta
from typing import Any, Iterable

STOP = {"the", "and", "for", "with", "from", "that", "this", "into", "eval", "project",
        "inventory", "using", "build", "builds", "data", "help", "page", "pages", "create",
        "owner", "step", "steps", "wizard", "design"}
JOB_STAGE = {"initiative.plan": "plan", "initiative.inventory": "inventory",
             "initiative.tick": "execution", "initiative.attach_check": "attach",
             "initiative.repo_wait": "greenfield", "initiative.stale_check": "memory",
             "initiative.escalate": "escalation"}
MARGIN = timedelta(seconds=3)
MARK = "backfill_100"


def keywords(name: str, goal: str = "") -> list[str]:
    """Distinctive words (>= 5 letters, not generic) of the project's name and
    goal, lower-cased, plural "s" dropped ("funnels" matches "funnel"); name
    words first."""
    out: list[str] = []
    for w in re.findall(r"[A-Za-z\u0600-\u06FF]{5,}", f"{name or ''} {goal or ''}"):
        w = w.lower()
        if w in STOP:
            continue
        w = w[:-1] if len(w) > 5 and w.endswith("s") else w
        if w not in out:
            out.append(w)
    return out[:12]


def _ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def windows(jobs: Iterable[dict], turns: Iterable[dict]) -> list[tuple]:
    """[(start, end, stage)] for one project."""
    out = []
    for j in jobs:
        a, b = _ts(j.get("started_at")), _ts(j.get("completed_at"))
        st = JOB_STAGE.get(j.get("job_type") or "")
        if a and b and st:
            out.append((a - MARGIN, b + MARGIN, st))
    turns = [t for t in turns if _ts(t.get("at"))]
    i = 0
    while i < len(turns):
        if turns[i].get("role") == "squad":
            i += 1
            continue
        start = _ts(turns[i]["at"])
        j = i + 1
        end = None
        while j < len(turns) and turns[j].get("role") == "squad":
            end = _ts(turns[j]["at"])
            j += 1
        if end:
            out.append((start - MARGIN, end + MARGIN, "kickoff"))
        i = j
    return out


def stage_for(ts: datetime, wins: list[tuple]) -> str | None:
    for a, b, st in wins:
        if a <= ts <= b:
            return st
    return None


def twin_mentions(row: dict, twins: list[dict], kws: list[str]) -> bool:
    """llm_decisions twin of a costs row (same model + tokens, ±3 s) whose
    answer mentions the project."""
    ts = _ts(row["ts"])
    for t in twins:
        tt = _ts(t["created_at"])
        if not tt or abs((tt - ts).total_seconds()) > 3:
            continue
        if int(t.get("input_tokens") or 0) != int(row.get("input_tokens") or 0):
            continue
        if int(t.get("output_tokens") or 0) != int(row.get("output_tokens") or 0):
            continue
        txt = (t.get("response_raw") or "").lower()
        if any(k in txt for k in kws):
            return True
    return False


def plan(ini: dict, jobs: list[dict], rows: list[dict], twins: list[dict]) -> list[tuple]:
    """[(cost_id, stage)] to attribute for one project."""
    cj = ini.get("charter_json") or {}
    if isinstance(cj, str):
        cj = json.loads(cj or "{}")
    turns = ((cj or {}).get("kickoff") or {}).get("turns") or []
    wins = windows(jobs, turns)
    kws = keywords(ini.get("name") or "", ini.get("goal") or "")
    out = []
    for r in rows:
        st = stage_for(_ts(r["ts"]), wins)
        if st and kws and twin_mentions(r, twins, kws):
            out.append((r["id"], st))
    return out


def main(apply: bool) -> int:
    import psycopg2  # noqa: PLC0415
    import psycopg2.extras  # noqa: PLC0415
    c = psycopg2.connect(os.environ["DATABASE_URL"],
                         options="-c statement_timeout=5000 -c lock_timeout=1000")
    c.autocommit = True
    k = c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    k.execute("SELECT id, tenant_id, name, goal, charter_json, created_at, cost_tracked_since "
              "FROM initiatives ORDER BY created_at")
    total = 0
    for ini in k.fetchall():
        end = ini.get("cost_tracked_since") or datetime.now(ini["created_at"].tzinfo)
        k.execute("SELECT job_type, started_at, completed_at FROM jobs "
                  "WHERE payload->>'initiative_id' = %s AND started_at IS NOT NULL "
                  "AND completed_at IS NOT NULL", (ini["id"],))
        jobs = k.fetchall()
        k.execute("SELECT id, ts, model, input_tokens, output_tokens FROM costs "
                  "WHERE ts >= %s AND ts <= %s AND kind = 'tokens' AND tenant_id IS NULL "
                  "AND COALESCE(spec_id, '') = '' AND initiative_id IS NULL "
                  "AND stage = 'metadata' ORDER BY ts", (ini["created_at"], end))
        rows = k.fetchall()
        k.execute("SELECT created_at, input_tokens, output_tokens, response_raw "
                  "FROM llm_decisions WHERE kind = 'quick_llm' AND created_at >= %s "
                  "AND created_at <= %s", (ini["created_at"] - MARGIN, end + MARGIN))
        twins = k.fetchall()
        todo = plan(ini, jobs, rows, twins)
        micros = 0
        if todo:
            k.execute("SELECT COALESCE(SUM(COALESCE(amount_micros, amount_cents::bigint*10000)),0) "
                      "AS m FROM costs WHERE id = ANY(%s)", ([i for i, _ in todo],))
            micros = int(k.fetchone()["m"])
        print(f"{ini['id']} {ini['name']!r}: candidates={len(rows)} windows_jobs={len(jobs)} "
              f"attribute={len(todo)} usd={micros / 1e6:.4f}", flush=True)
        if apply:
            for i in range(0, len(todo), 200):
                part = todo[i:i + 200]
                for st in sorted({s for _, s in part}):
                    ids = [cid for cid, s in part if s == st]
                    k.execute("UPDATE costs SET initiative_id = %s, tenant_id = %s, "
                              "project_stage = %s, metadata = COALESCE(metadata, '{}'::jsonb) "
                              "|| jsonb_build_object('attributed_by', %s) "
                              "WHERE id = ANY(%s) AND initiative_id IS NULL AND tenant_id IS NULL",
                              (ini["id"], ini["tenant_id"], st, MARK, ids))
        total += len(todo)
    print(f"TOTAL attribute={total} applied={apply}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv[1:]))
