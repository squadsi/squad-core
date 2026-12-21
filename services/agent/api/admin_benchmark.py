"""api/admin_benchmark.py — Squad Benchmark: ops-only health KPIs.

Mounted at /api/admin/benchmark. Operator-only (verify_super_admin).
This page answers: "Is Squad getting better or worse week-over-week?"

Six metrics, each computed for THREE time windows so the operator can
see daily-vs-weekly trend without hunting:
  today    — last 24 hours
  yday     — the 24-hour window before that (-48h to -24h)
  week     — rolling 7-day average per day

The metrics:

  1. specs_completed     — count of specs with state='completed' in window
  2. approval_rate       — % of terminal specs (completed/failed/cancelled)
                           that reached completed
  3. cost_per_pr_cents   — SUM(costs.amount_cents) / count(merged PRs) in
                           window; cost is across ALL stages, not just
                           planning/analysis
  4. p50_lead_seconds    — median (specs.created_at → first milestone with
                           pr_url) for terminal specs in window
  5. cache_hit_pct       — SUM(cache_read_tokens) / SUM(input_tokens) for
                           planning + analysis stages (the two biggest
                           spend lines, where the cache-prefix fix landed
                           2026-06-06)
  6. contract_fire_rate  — % of multi-project specs that had a non-empty
                           `analysis.contracts` array — measures Phase 8
                           gate uptake

All numbers derive from tables that already exist (`specs`, `milestones`,
`todos`, `costs`). No new collection, no migrations.

This is INTERNAL ops — customers never see this panel. Strict separation
per feedback_dashboard_separation: /app is customer-only, anything with
$ totals or per-tenant failure rates goes here only.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends

import db
from api.admin import verify_super_admin

router = APIRouter(prefix="/api/admin/benchmark", tags=["admin-benchmark"])


# Terminal spec states — used by approval_rate + lead_seconds denominators.
from v2.states import SPEC_TERMINAL as _SPEC_TERMINAL  # was stale: missing generation_failed + no_changes_needed (P0.2)


def _window_clauses() -> dict[str, str]:
    """SQL fragments (no leading AND) that bracket the three windows.

    Each yields a closed [lo, hi) interval against `created_at` or `ts`
    — caller passes the correct column. Returning fragments keeps the
    SQL readable without forcing a CTE on every metric."""
    return {
        "today": "{col} >= NOW() - INTERVAL '24 hours'",
        "yday": (
            "{col} >= NOW() - INTERVAL '48 hours' "
            "AND {col} < NOW() - INTERVAL '24 hours'"
        ),
        "week": "{col} >= NOW() - INTERVAL '7 days'",
    }


# ─────────────────────────────────────────────────────────────────────
# Individual metric computations
# ─────────────────────────────────────────────────────────────────────


def _specs_completed(cur, window_sql: str) -> int:
    cur.execute(
        f"SELECT COUNT(*) AS n FROM specs "
        f"WHERE state = 'completed' AND {window_sql.format(col='updated_at')}",
    )
    r = cur.fetchone()
    return int(r["n"] or 0)


def _approval_rate(cur, window_sql: str) -> Optional[float]:
    """% of terminal specs in window that reached `completed`.
    Returns None when 0 terminal specs (avoid divide-by-zero noise)."""
    cur.execute(
        f"SELECT "
        f"  COUNT(*) AS terminal, "
        f"  SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS completed "
        f"FROM specs "
        f"WHERE state = ANY(%s) AND {window_sql.format(col='updated_at')}",
        (list(_SPEC_TERMINAL),),
    )
    r = cur.fetchone()
    terminal = int(r["terminal"] or 0)
    completed = int(r["completed"] or 0)
    if terminal == 0:
        return None
    return round(100.0 * completed / terminal, 1)


def _cost_per_pr_cents(cur, window_sql: str) -> Optional[float]:
    """Total cost in window ÷ count of distinct merged PRs in window.
    Returns None when no PRs in window (the divide-by-zero case is
    structural — there's no answer, not a 0 answer)."""
    # Costs: sum amount_cents for any row whose ts falls in window.
    cur.execute(
        f"SELECT COALESCE(SUM(amount_cents), 0) AS cents "
        f"FROM costs "
        f"WHERE {window_sql.format(col='ts')}",
    )
    cents = int(cur.fetchone()["cents"] or 0)
    # PRs: count distinct pr_url across milestones whose updated_at
    # in window AND status='complete' AND pr_url IS NOT NULL.
    cur.execute(
        f"SELECT COUNT(DISTINCT pr_url) AS prs "
        f"FROM milestones "
        f"WHERE status = 'complete' "
        f"  AND COALESCE(pr_url, '') != '' "
        f"  AND {window_sql.format(col='updated_at')}",
    )
    prs = int(cur.fetchone()["prs"] or 0)
    if prs == 0:
        return None
    return round(cents / prs, 1)


def _p50_lead_seconds(cur, window_sql: str) -> Optional[int]:
    """Median time from spec.created_at to the FIRST milestone PR
    being merged (pr_url set, status=complete) for terminal specs
    in window. Returns None when fewer than 3 samples (median noisy)."""
    cur.execute(
        f"SELECT "
        f"  PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY lead) AS p50, "
        f"  COUNT(*) AS n "
        f"FROM ("
        f"  SELECT EXTRACT(EPOCH FROM (MIN(m.updated_at) - s.created_at))::int AS lead "
        f"  FROM specs s "
        f"  JOIN todos t ON t.spec_id = s.id "
        f"  JOIN milestones m ON m.todo_id = t.id "
        f"  WHERE s.state = 'completed' "
        f"    AND m.status = 'complete' "
        f"    AND COALESCE(m.pr_url, '') != '' "
        f"    AND {window_sql.format(col='s.updated_at')} "
        f"  GROUP BY s.id, s.created_at "
        f") leads "
        f"WHERE lead IS NOT NULL AND lead > 0",
    )
    r = cur.fetchone()
    n = int(r["n"] or 0)
    if n < 3:
        return None
    p50 = r["p50"]
    return int(p50) if p50 is not None else None


def _cache_hit_pct(cur, window_sql: str) -> Optional[float]:
    """Prompt-cache hit rate (cache_read / full input) on the AGENT-LOOP
    stages — planning, execution, discovery, diagnosis, ask — the ones that
    resend the same tools + system + task prefix every round, so a low number
    means a broken / unstable prefix. Cache audit 2026-10-27: it used to be
    planning + analysis, but "analysis" is mostly one-shot sub-calls (2.6 %
    hit by design) and execution/discovery were missing. Models with no prompt
    cache at all (Bedrock Mantle open-weight) are excluded so a routing change
    can't masquerade as a cache regression. DeepSeek/Grok/GLM/Kimi auto-cache
    hits populate cache_read_tokens via cost.litellm_hook._extract_usage."""
    cur.execute(
        f"SELECT "
        f"  COALESCE(SUM(input_tokens), 0) AS in_total, "
        f"  COALESCE(SUM(cache_read_tokens), 0) AS cache_read "
        f"FROM costs "
        f"WHERE {window_sql.format(col='ts')} "
        f"  AND COALESCE(stage, metadata->>'stage', '') IN "
        f"('planning', 'execution', 'discovery', 'diagnosis', 'ask') "
        f"  AND left(COALESCE(model, ''), 15) <> 'bedrock_mantle/'",
    )
    r = cur.fetchone()
    in_total = int(r["in_total"] or 0)
    cache_read = int(r["cache_read"] or 0)
    if in_total == 0:
        return None
    return round(100.0 * cache_read / in_total, 1)


def _contract_fire_rate(cur, window_sql: str) -> Optional[float]:
    """% of MULTI-project specs (≥2 distinct edit projects across todos)
    in window that have a non-empty `contracts` column.

    Multi-project specs are the only ones Phase 8 enforcement targets —
    single-project specs by definition have no cross-todo HTTP boundary
    to verify. Returns None when no multi-project specs in window."""
    cur.execute(
        f"SELECT s.id, s.contracts "
        f"FROM specs s "
        f"WHERE {window_sql.format(col='s.updated_at')} "
        f"  AND s.state = ANY(%s)",
        (list(_SPEC_TERMINAL),),
    )
    rows = cur.fetchall()
    multi = 0
    with_contracts = 0
    for r in rows:
        sid = r["id"]
        # 2026-06-25 fix: contracts live in their OWN `contracts` column,
        # NOT inside `analysis` — the persisted analysis_blob never
        # includes them (spec_orchestrator builds it without contracts).
        # Reading analysis.contracts here made fire-rate ALWAYS read ~0%
        # even when specs emitted rich contracts. Read the real column.
        contracts = r["contracts"] or []
        if isinstance(contracts, str):
            import json as _j
            try:
                contracts = _j.loads(contracts)
            except Exception:
                contracts = []
        # Distinct edit project count — fetch per-spec via SQL because
        # the data is in todos.data.edit_project_ids (JSONB).
        cur.execute(
            "SELECT data FROM todos WHERE spec_id = %s",
            (sid,),
        )
        todo_rows = cur.fetchall()
        seen_pids: set[str] = set()
        for tr in todo_rows:
            d = tr["data"] or {}
            if isinstance(d, str):
                import json as _j2
                try:
                    d = _j2.loads(d)
                except Exception:
                    d = {}
            pids = d.get("edit_project_ids") or d.get("project_ids") or []
            if isinstance(pids, str):
                import json as _j3
                try:
                    pids = _j3.loads(pids)
                except Exception:
                    pids = []
            for pid in (pids or []):
                if pid:
                    seen_pids.add(pid)
        if len(seen_pids) < 2:
            continue
        multi += 1
        if isinstance(contracts, list) and len(contracts) > 0:
            with_contracts += 1
    if multi == 0:
        return None
    return round(100.0 * with_contracts / multi, 1)


def _contract_richness(cur, window_sql: str) -> Optional[dict]:
    """Of the REAL contracts emitted in window (terminal specs), what
    share are RICH (typed schema + error shapes) vs hollow (type:any /
    no errors)? `contract_fire_rate` only says a contract EXISTS; this
    says whether it's actually VERIFIABLE. Uses the same richness
    classifier the planner/repair use (v2.contracts.richness), and
    EXCLUDES the derived shared_dto floor from the denominator."""
    from v2.contracts.richness import summarize as _summ  # noqa: PLC0415
    cur.execute(
        f"SELECT s.contracts FROM specs s "
        f"WHERE {window_sql.format(col='s.updated_at')} "
        f"  AND s.state = ANY(%s)",
        (list(_SPEC_TERMINAL),),
    )
    real = rich = with_err = 0
    for r in cur.fetchall():
        c = r["contracts"] or []
        if isinstance(c, str):
            import json as _j
            try:
                c = _j.loads(c)
            except Exception:
                c = []
        if not isinstance(c, list) or not c:
            continue
        s = _summ(c)
        real += s.real
        rich += s.typed          # real contracts with a non-any schema
        with_err += s.with_errors
    if real == 0:
        return None
    return {
        "real_contracts": real,
        "rich_pct": round(100.0 * rich / real, 1),
        "with_errors_pct": round(100.0 * with_err / real, 1),
        "hollow": real - rich,
    }


def _contract_adherence(cur, window_sql: str) -> Optional[dict]:
    """Shadow contract-ADHERENCE rate (A+ P0/P2): of the cross-todo
    finalize verdicts (Phase 6, kind='contract_finalize_shadow' in
    llm_decisions), what % had ok=True (producer/consumer actually
    matched the contract in the diff). Read-only over existing audit
    rows — no new instrumentation. Complements fire_rate (does a
    contract exist?) and richness (is it verifiable?) with: does the
    code actually conform? Returns None when no finalize checks ran."""
    cur.execute(
        f"SELECT decision FROM llm_decisions "
        f"WHERE kind = 'contract_finalize_shadow' "
        f"  AND {window_sql.format(col='created_at')}",
    )
    checked = adhered = 0
    for r in cur.fetchall():
        d = r["decision"] or {}
        if isinstance(d, str):
            import json as _j
            try:
                d = _j.loads(d)
            except Exception:
                d = {}
        # Only count runs that actually verified a contract (skip the
        # no-op rows where nothing was checked).
        if not (isinstance(d, dict) and d.get("contract_ids_checked")):
            continue
        checked += 1
        if d.get("ok") is True:
            adhered += 1
    if checked == 0:
        return None
    return {
        "finalize_checks": checked,
        "adhered_pct": round(100.0 * adhered / checked, 1),
        "diverged": checked - adhered,
    }


# ─────────────────────────────────────────────────────────────────────
# Aggregate endpoint
# ─────────────────────────────────────────────────────────────────────


def _compute_metrics(cur, window_sql: str) -> dict[str, Any]:
    """Compute all six metrics for one window. Each metric's SQL is
    independent — if one query errors (e.g. legacy row with malformed
    JSONB), the others still return values."""
    out: dict[str, Any] = {}
    for name, fn in (
        ("specs_completed", _specs_completed),
        ("approval_rate", _approval_rate),
        ("cost_per_pr_cents", _cost_per_pr_cents),
        ("p50_lead_seconds", _p50_lead_seconds),
        ("cache_hit_pct", _cache_hit_pct),
        ("contract_fire_rate", _contract_fire_rate),
        ("contract_richness", _contract_richness),
        ("contract_adherence", _contract_adherence),
    ):
        try:
            out[name] = fn(cur, window_sql)
        except Exception as e:  # noqa: BLE001
            # Best-effort — one broken metric must not kill the page.
            print(
                f"[admin_benchmark] {name} failed (returning null): "
                f"{type(e).__name__}: {str(e)[:200]}",
                flush=True,
            )
            out[name] = None
    return out


@router.get("", dependencies=[Depends(verify_super_admin)])
async def benchmark_summary():
    """Return all 6 metrics across all 3 windows in a single payload.

    Shape:
      {
        ok: true,
        windows: ["today", "yday", "week"],
        metrics: {
          today: { specs_completed: N, approval_rate: float|null, ... },
          yday:  { ... },
          week:  { ... }
        }
      }
    """
    windows = _window_clauses()
    out: dict[str, Any] = {"ok": True, "windows": list(windows.keys()), "metrics": {}}
    try:
        with db.get_cursor() as cur:
            for name, sql in windows.items():
                out["metrics"][name] = _compute_metrics(cur, sql)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:500]}"}
    return out


__all__ = ["router"]
