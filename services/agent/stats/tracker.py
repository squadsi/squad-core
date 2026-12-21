"""
stats/tracker.py — Tracks every action in Squad
Foundation of the ROI Dashboard

Token-cost reads were migrated from `token_usage` to `costs`
on 2026-05-01 (Phase A pt2 of the schema cleanup). The `costs`
table is populated automatically by cost/litellm_hook.py for
EVERY successful litellm.completion — no manual track_tokens()
plumbing required.

`track_tokens()` is kept as a no-op for callers that still
import it (will be removed in Phase A pt3 once we confirm zero
external callers in the wild).

Semantics change:
  * Pre-fix `tickets` = COUNT(token_usage rows) — was loosely "an
    aggregate per analysis", but reality varied: sometimes one row
    per LLM call, sometimes one per analysis. Inconsistent.
  * Post-fix `tickets` = COUNT(DISTINCT spec_id) — clean meaning
    "number of distinct specs the customer ran in the period".
    More accurate ROI input.

  * Pre-fix `top_ticket.id` = request_id — V1 WhatsApp request id,
    not always populated.
  * Post-fix `top_ticket.id` = spec_id — V2 spec id, always
    populated by the litellm wrapper.
"""
import os
from datetime import datetime, timedelta, timezone

import db

AVG_DEV_HOURLY = int(os.getenv("DEV_HOURLY_RATE", "50"))  # $ per hour
AVG_MINS_PER_BUG = 45  # Average time (minutes) to solve a bug manually


def track_tokens(project_id: str = "", phone: str = "", request_id: str = "",
                 model: str = "", input_tokens: int = 0, output_tokens: int = 0,
                 rounds: int = 0):
    """No-op stub — kept so legacy callers don't break.

    Token cost is recorded automatically by cost/litellm_hook.py
    on every successful litellm.completion (writes to the `costs`
    table). Calling this function is a no-op; the data still lands
    in `costs` via the wrapper. Returns 0.0 for callers that read
    the return value.

    To be removed in Phase A pt3 once we confirm zero callers.
    """
    return 0.0


def _period_to_days(period: str) -> int:
    return {
        "today": 1, "day": 1,
        "week": 7,
        "month": 30,
        "all": 3650,
    }.get(period, 30)


def get_usage_stats(project_id: str = None, period: str = "month") -> dict:
    """Returns usage statistics. Reads from the `costs` table.

    period: "today" | "week" | "month" | "all"
    """
    days = _period_to_days(period)

    pid_filter = " AND project_id=%s" if project_id else ""
    params = (project_id,) if project_id else ()

    with db.get_cursor() as cur:
        # Headline aggregates — over LLM calls, not "tickets".
        # Tickets is COUNT(DISTINCT spec_id) below.
        cur.execute(f"""
            SELECT COUNT(*)                                AS calls,
                   COUNT(DISTINCT spec_id) FILTER (
                       WHERE spec_id IS NOT NULL AND spec_id <> '')  AS tickets,
                   COALESCE(SUM(input_tokens), 0)          AS total_input,
                   COALESCE(SUM(output_tokens), 0)         AS total_output,
                   COALESCE(SUM(input_tokens) + SUM(output_tokens), 0) AS total_tokens,
                   COALESCE(SUM(amount_cents), 0)::numeric / 100      AS total_cost,
                   COALESCE(AVG(input_tokens) + AVG(output_tokens), 0) AS avg_tokens,
                   COALESCE(AVG(amount_cents), 0)::numeric / 100      AS avg_cost
              FROM costs
             WHERE kind = 'tokens'
               AND ts >= NOW() - (%s || ' days')::interval
               {pid_filter}
        """, (str(days),) + params)
        row = cur.fetchone()

        # Top spec by total cost (was "top_ticket" by request_id).
        cur.execute(f"""
            SELECT spec_id,
                   SUM(input_tokens) + SUM(output_tokens) AS total_tokens,
                   SUM(amount_cents)::numeric / 100        AS total_cost,
                   -- pick the dominant model (most-used) for that spec
                   (
                     SELECT model FROM costs c2
                      WHERE c2.spec_id = c.spec_id
                        AND c2.kind = 'tokens'
                      GROUP BY model
                      ORDER BY COUNT(*) DESC LIMIT 1
                   ) AS model
              FROM costs c
             WHERE kind = 'tokens'
               AND spec_id IS NOT NULL AND spec_id <> ''
               AND ts >= NOW() - (%s || ' days')::interval
               {pid_filter}
             GROUP BY spec_id
             ORDER BY total_cost DESC NULLS LAST
             LIMIT 1
        """, (str(days),) + params)
        top = cur.fetchone()

        # Per-project rollup.
        cur.execute("""
            SELECT project_id,
                   SUM(amount_cents)::numeric / 100             AS total_cost,
                   SUM(input_tokens) + SUM(output_tokens)       AS total_tokens,
                   COUNT(DISTINCT spec_id) FILTER (
                       WHERE spec_id IS NOT NULL AND spec_id <> '')  AS tickets
              FROM costs
             WHERE kind = 'tokens'
               AND project_id IS NOT NULL AND project_id <> ''
               AND ts >= NOW() - (%s || ' days')::interval
             GROUP BY project_id
             ORDER BY SUM(amount_cents) DESC
             LIMIT 5
        """, (str(days),))
        projects_rows = cur.fetchall()

    r = dict(row) if row else {}
    return {
        "period":        period,
        "tickets":       int(r.get("tickets") or 0),
        "input_tokens":  int(r.get("total_input") or 0),
        "output_tokens": int(r.get("total_output") or 0),
        "total_tokens":  int(r.get("total_tokens") or 0),
        "total_cost":    round(float(r.get("total_cost") or 0), 4),
        "avg_tokens":    int(r.get("avg_tokens") or 0),
        "avg_cost":      round(float(r.get("avg_cost") or 0), 4),
        "top_ticket":    {"id": top["spec_id"],
                          "tokens": int(top["total_tokens"] or 0),
                          "cost": round(float(top["total_cost"] or 0), 4),
                          "model": top.get("model") or ""} if top else None,
        "by_project":    [{"project": p["project_id"],
                           "cost":    round(float(p["total_cost"] or 0), 4),
                           "tokens":  int(p["total_tokens"] or 0),
                           "tickets": int(p["tickets"] or 0)}
                          for p in projects_rows],
    }


def format_usage_report(project_id: str = None, period: str = "month") -> str:
    """Usage report formatted for WhatsApp"""
    s = get_usage_stats(project_id, period)
    period_labels = {"today": "Today", "week": "Week", "month": "Month", "all": "All"}
    label = period_labels.get(period, period)

    lines = [
        f"*AI Usage - {label}*",
        f"{'─'*28}",
        f"Tickets processed: {s['tickets']}",
        f"Input tokens:      {s['input_tokens']:,}",
        f"Output tokens:     {s['output_tokens']:,}",
        f"Total tokens:      {s['total_tokens']:,}",
        f"{'─'*28}",
        f"Total cost:        ${s['total_cost']:.4f}",
        f"Avg per ticket:    ${s['avg_cost']:.4f}",
        f"Avg tokens:        {s['avg_tokens']:,}",
    ]

    if s["top_ticket"]:
        t = s["top_ticket"]
        lines += [
            f"{'─'*28}",
            f"Most expensive: ${t['cost']:.4f}",
            f"   {t['tokens']:,} tokens ({t['model']})",
        ]

    if s["by_project"] and len(s["by_project"]) > 1:
        lines.append(f"{'─'*28}")
        lines.append("By project:")
        for p in s["by_project"]:
            lines.append(f"  * {p['project']}: ${p['cost']:.4f} ({p['tickets']} tickets)")

    lines += [
        f"{'─'*28}",
        "_Squad Token Tracker_ ⚡",
    ]
    return "\n".join(lines)

def track(project_id: str, phone: str, event_type: str, request_id: str = "", minutes: int = 0):
    try:
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO stats_events
                    (project_id, phone, event_type, request_id, minutes_to_resolve)
                VALUES (%s,%s,%s,%s,%s)
            """, (project_id, phone, event_type, request_id, minutes))
    except Exception as e:
        print(f"[tracker] track error: {e}")

def get_monthly_stats(project_id: str = None, month: str = None) -> dict:
    """
    Returns statistics for a specific month
    month: "2026-02" format — if None, uses current month
    """
    if not month:
        month = datetime.now(timezone.utc).strftime("%Y-%m")

    pid_filter = " AND project_id=%s" if project_id else ""
    params = [f"{month}-%"] + ([project_id] if project_id else [])

    with db.get_cursor() as cur:
        cur.execute(f"""
            SELECT event_type, COUNT(*), SUM(minutes_to_resolve)
            FROM stats_events
            WHERE created_at::text LIKE %s {pid_filter}
            GROUP BY event_type
        """, params)
        rows = cur.fetchall()

    counts = {r["event_type"]: {"count": r["count"], "minutes": r["sum"] or 0} for r in rows}

    issues    = counts.get("issue_reported", {}).get("count", 0)
    fixes     = counts.get("approved",       {}).get("count", 0)
    merged    = counts.get("merged",         {}).get("count", 0)
    rejected  = counts.get("rejected",       {}).get("count", 0)
    proactive = counts.get("proactive_fix",  {}).get("count", 0)

    total_fixed = fixes + proactive
    hours_saved = round((total_fixed * AVG_MINS_PER_BUG) / 60, 1)
    money_saved = int(hours_saved * AVG_DEV_HOURLY)

    return {
        "month":       month,
        "issues":      issues,
        "fixes":       fixes,
        "merged":      merged,
        "rejected":    rejected,
        "proactive":   proactive,
        "hours_saved": hours_saved,
        "money_saved": money_saved,
    }

def get_period_stats(
    project_id: str = None,
    period: str = "week",
    tenant_id: str = None,
) -> dict:
    """
    Returns ROI stats for the given period (day / week / month).
    Reads directly from v2_sessions PostgreSQL table.

    ── 2026-06-03 tenant scoping ──
    Pre-fix this function unconditionally counted ALL completed
    sessions across every tenant. The customer dashboard at
    /api/stats/roi calls this; without scoping every tenant would
    have seen every other tenant's session count + hours saved.
    The completed_at=NULL bug (fixed in db.update_v2_session) masked
    this cross-tenant leak but didn't excuse it. Pass `tenant_id`
    from the session cookie and filter here. Admin-token callers
    (ops) pass tenant_id=None to keep the global view they need.

    Shape matches what ROIDashboard.tsx expects from /api/stats/roi.
    """
    import db

    now = datetime.now(timezone.utc)
    if period == "day":
        since = now - timedelta(days=1)
    elif period == "week":
        since = now - timedelta(days=7)
    else:  # month
        since = now - timedelta(days=30)

    extra: list[str] = []
    params: list = [since]
    if project_id:
        extra.append("AND project_id=%s")
        params.append(project_id)
    if tenant_id:
        extra.append("AND tenant_id=%s")
        params.append(tenant_id)
    extra_filter = " ".join(extra)

    with db.get_cursor() as cur:
        # All completed sessions in the period (tenant- + project-scoped)
        cur.execute(f"""
            SELECT
                id,
                project_id,
                completed_at,
                COALESCE((roi_data->>'duration_minutes')::float, 0)  AS duration_minutes,
                COALESCE((roi_data->>'time_saved_hours')::float, {AVG_MINS_PER_BUG}/60.0) AS hours_saved,
                COALESCE((roi_data->>'task_title')::text, '')         AS task_title
            FROM v2_sessions
            WHERE state = 'completed'
              AND completed_at >= %s
              {extra_filter}
            ORDER BY completed_at DESC
        """, params)
        sessions = [dict(r) for r in cur.fetchall()]

    total       = len(sessions)
    hours_saved = round(sum(s["hours_saved"] for s in sessions), 1)
    cost_saved  = int(hours_saved * AVG_DEV_HOURLY)
    avg_task_time = round(
        sum(s["duration_minutes"] for s in sessions) / total if total else 0, 1
    )

    recent_tasks = [
        {
            "id":               s["id"],
            "project_id":       s["project_id"] or "",
            "type":             "approved",
            "duration_minutes": round(s["duration_minutes"], 1),
            "task_title":       s["task_title"],
            "created_at":       s["completed_at"].isoformat() if s["completed_at"] else "",
        }
        for s in sessions[:10]
    ]

    return {
        "tasks_completed": total,
        "hours_saved":     hours_saved,
        "cost_saved":      cost_saved,
        "avg_task_time":   avg_task_time,
        "prs_created":     total,
        "bugs_fixed":      total,
        "code_reviews":    0,
        "breakdown":       [{"type": "completed", "count": total, "avg_time": avg_task_time}],
        "recent_tasks":    recent_tasks,
        "period":          period,
    }


def get_all_time_stats(project_id: str = None) -> dict:
    pid_filter = " AND project_id=%s" if project_id else ""
    params = ([project_id] if project_id else [])
    with db.get_cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) AS total FROM stats_events WHERE event_type='approved' {pid_filter}",
            params
        )
        row = cur.fetchone()
    total = row["total"] if row else 0
    return {"total_fixes": total, "hours_saved": round(total * AVG_MINS_PER_BUG / 60, 1)}

def get_trend_data(project_id: str = None, months: int = 6) -> list:
    """
    Returns statistics for the last X months as a list
    [{month: "2026-02", fixes: 5, hours_saved: 3.75}, ...]
    """
    result = []
    now = datetime.now(timezone.utc)
    for i in range(months - 1, -1, -1):
        # Calculate year and month
        # Correct calculation for past months
        _m = now.month - i
        _y = now.year + (_m - 1) // 12
        _m = ((_m - 1) % 12) + 1
        target = now.replace(year=_y, month=_m, day=1)
        month_str = target.strftime("%Y-%m")
        s = get_monthly_stats(project_id, month_str)
        result.append({
            "month": month_str,
            "fixes": s["fixes"] + s["proactive"],
            "issues": s["issues"],
            "hours_saved": s["hours_saved"],
            "money_saved": s["money_saved"],
        })
    return result

def get_recent_fixes(project_id: str = None, limit: int = 20) -> list:
    """
    Returns the last X completed sessions with their details.
    """
    import db

    pid_filter = " AND project_id=%s" if project_id else ""
    params = ([project_id] if project_id else []) + [limit]

    with db.get_cursor() as cur:
        cur.execute(f"""
            SELECT id, project_id, phone,
                   roi_data->>'task_title'    AS description,
                   completed_at
            FROM v2_sessions
            WHERE state = 'completed' {pid_filter}
            ORDER BY completed_at DESC LIMIT %s
        """, params)
        rows = cur.fetchall()

    return [
        {
            "id":          r["id"],
            "project_id":  r["project_id"] or "",
            "requester":   r["phone"],
            "action":      "code_change",
            "description": r["description"] or "—",
            "pr_url":      "",
            "branch":      "",
            "files":       [],
            "created_at":  r["completed_at"].isoformat() if r["completed_at"] else "",
        }
        for r in rows
    ]

def format_monthly_report(project_id: str = None, month: str = None) -> str:
    s = get_monthly_stats(project_id, month)
    m = s["month"]
    # Month name in English
    months_en = {
        "01":"January","02":"February","03":"March","04":"April",
        "05":"May","06":"June","07":"July","08":"August",
        "09":"September","10":"October","11":"November","12":"December",
    }
    month_name = months_en.get(m.split("-")[1], m)
    year       = m.split("-")[0]

    lines = [
        f"*Report {month_name} {year}*",
        f"{'─'*28}",
        f"Issues reported:     {s['issues']}",
        f"Fixes completed:     {s['fixes']}",
        f"PRs merged:          {s['merged']}",
        f"Proactive fixes:     {s['proactive']}",
    ]
    if s["rejected"]:
        lines.append(f"Requests rejected:   {s['rejected']}")
    lines += [
        f"{'─'*28}",
        f"Dev time saved:      {s['hours_saved']} hours",
        f"Est. savings:        ${s['money_saved']:,}",
        f"{'─'*28}",
        "_Squad - Power your team with AI_",
    ]
    return "\n".join(lines)
