"""
quality/evaluator.py — Auto-evaluates agent responses

After each response, evaluates:
- Did it use too many tools without reason?
- Did the response answer the question?
- Are there repeated errors?

Stores evaluation in events.score + events.notes
"""

import time

import db
from quality.logger import get_stats

# ── Rule-based scoring ──────────────────────────────────────────────

def score_tool_efficiency(tool_count: int) -> tuple[float, str]:
    """
    How many tool calls were used?
    0-3  = Excellent (1.0)
    4-6  = Good (0.8)
    7-12 = Acceptable (0.6)
    13+  = Too many (0.3)
    """
    if tool_count <= 3:
        return 1.0, f"Efficient: {tool_count} tool calls"
    elif tool_count <= 6:
        return 0.8, f"Acceptable: {tool_count} tool calls"
    elif tool_count <= 12:
        return 0.6, f"Heavy: {tool_count} tool calls - consider fast path"
    else:
        return 0.3, f"Too many: {tool_count} tool calls - agent is over-exploring"


def score_response_quality(response: str, msg_type: str) -> tuple[float, str]:
    """
    Is the response logical? Rule-based only (no LLM here).
    """
    if not response:
        return 0.0, "Empty response"

    r = response.lower()

    # Wrong response to code request
    if msg_type == "code_request":
        bad_signals = [
            "i'm specialized in code",
            "try breaking it into smaller",
            "request too complex",
        ]
        for sig in bad_signals:
            if sig in r:
                return 0.0, "Wrong routing: returned meta-message instead of fixing"

    # Code request response should have content
    if msg_type == "code_request" and len(response) < 50:
        return 0.4, "Response too short for code request"

    return 1.0, "Response looks appropriate"


def evaluate_response_event(event_id: int) -> tuple[float, str, dict]:
    """
    Evaluates a specific 'response' event and updates the score.
    Returns (score, notes, data) for alert.
    """
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM quality_events WHERE id = %s", (event_id,))
        row = cur.fetchone()
        if not row:
            return 1.0, "", {}

        row = dict(row)
        data = row.get("data") or {}
        if isinstance(data, str):
            import json
            data = json.loads(data)

        tool_count = data.get("tool_count", 0)
        response = data.get("response_preview", "")

        cur.execute(
            """SELECT data FROM quality_events
               WHERE phone = %s AND event_type = 'message' AND ts <= %s
               ORDER BY ts DESC LIMIT 1""",
            (row["phone"], row["ts"])
        )
        prev = cur.fetchone()
        msg_type = "code_request"
        if prev:
            prev_data = dict(prev).get("data") or {}
            if isinstance(prev_data, str):
                import json
                prev_data = json.loads(prev_data)
            msg_type = prev_data.get("msg_type", "code_request")

        tool_score, tool_note = score_tool_efficiency(tool_count)
        resp_score, resp_note = score_response_quality(response, msg_type)

        final_score = round((tool_score * 0.4 + resp_score * 0.6), 2)
        notes = f"{resp_note} | {tool_note}"

        cur.execute(
            "UPDATE quality_events SET score = %s, notes = %s WHERE id = %s",
            (final_score, notes, event_id)
        )
        return final_score, notes, data


async def evaluate_and_alert(event_id: int):
    """Evaluates then alerts immediately if there's a problem.
    Also feeds back to learning system — low scores decrease pattern confidence."""
    try:
        score, notes, data = evaluate_response_event(event_id)
        await alert_if_bad(event_id, score, notes, data)

        # Feed back to learning: low quality → penalize related patterns
        if score is not None and score < 0.4 and data:
            try:
                _phone = data.get("phone", "")
                if _phone:
                    from identity.resolver import get_user_tenant_id
                    _tid = get_user_tenant_id(_phone)
                    if _tid:
                        from memory.learn_hooks import on_fix_rejected
                        on_fix_rejected(_tid, "", f"Low quality score: {score}", [])
                        print(f"[evaluator] Fed back low score {score} to learning system", flush=True)
            except Exception:
                pass
    except Exception as e:
        print(f"[evaluator] evaluate_and_alert error: {e}")


def evaluate_latest(n: int = 20):
    """Evaluates last N response events without score (sync fallback)."""
    with db.get_cursor() as cur:
        cur.execute(
            """SELECT id FROM quality_events
               WHERE event_type = 'response' AND score IS NULL
               ORDER BY ts DESC LIMIT %s""",
            (n,)
        )
        rows = cur.fetchall()
        for row in rows:
            try:
                evaluate_response_event(row["id"])
            except Exception as e:
                print(f"[evaluator] error on event {row['id']}: {e}")


def get_quality_report(hours: int = 24) -> dict:
    """Comprehensive quality report for the last N hours."""
    stats = get_stats(hours)

    with db.get_cursor() as cur:
        # Average score
        cur.execute("""
            SELECT AVG(score) FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours'
            AND event_type = 'response' AND score IS NOT NULL
        """, (hours,))
        avg_result = cur.fetchone()
        avg_score = avg_result[0] if avg_result else None

        # Worst interactions
        cur.execute("""
            SELECT id, ts, phone, score, notes, data FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours'
            AND event_type = 'response' AND score IS NOT NULL
            ORDER BY score ASC LIMIT 5
        """, (hours,))
        worst = cur.fetchall()

        # Repeated errors
        cur.execute("""
            SELECT data->>'error_type' as et, COUNT(*) cnt
            FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours' AND event_type = 'error'
            GROUP BY data->>'error_type' ORDER BY cnt DESC
        """, (hours,))
        errors = cur.fetchall()

        # fix success rate
        cur.execute("""
            SELECT COUNT(*) FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours' AND event_type = 'fix'
        """, (hours,))
        total_fixes = cur.fetchone()[0]

        cur.execute("""
            SELECT COUNT(*) FROM quality_events
            WHERE ts > NOW() - INTERVAL '%s hours' AND event_type = 'fix'
            AND (data->>'ci_passed')::boolean = true
        """, (hours,))
        ci_passed = cur.fetchone()[0]

    worst_list = []
    for w in worst:
        w = dict(w)
        d = w.get("data") or {}
        if isinstance(d, str):
            import json
            d = json.loads(d)
        worst_list.append({
            "id": w["id"],
            "score": w["score"],
            "notes": w["notes"],
            "tool_count": d.get("tool_count", "?"),
            "preview": d.get("response_preview", "")[:100],
        })

    return {
        **stats,
        "avg_quality_score": round(avg_score or 0, 2),
        "fix_success_rate": f"{ci_passed}/{total_fixes}" if total_fixes else "n/a",
        "worst_interactions": worst_list,
        "frequent_errors": [dict(e) for e in errors],
        "grade": _grade(avg_score or 0),
    }


def _grade(score: float) -> str:
    if score >= 0.9: return "A"
    if score >= 0.75: return "B"
    if score >= 0.6: return "C"
    return "D"


# ── Real-time alerts ────────────────────────────────────────────────

ALEX_PHONE = "905348707240"
ALERT_SCORE = 0.5   # Below this threshold -> alert immediately
_last_alerts: dict = {}   # event_id -> ts (prevent duplicates)

async def alert_if_bad(event_id: int, score: float, notes: str, data: dict):
    """If score is below threshold -> alert via WhatsApp immediately."""
    if score >= ALERT_SCORE:
        return
    if event_id in _last_alerts:
        return
    _last_alerts[event_id] = time.time()

    tool_count = data.get("tool_count", "?")
    preview = data.get("response_preview", "")[:120]

    msg = (
        f"*Squad Quality Alert*\n\n"
        f"Score: `{score}` ({_grade(score)})\n"
        f"Tool calls: `{tool_count}`\n"
        f"Issue: {notes}\n\n"
        f"Preview:\n_{preview}_"
    )
    try:
        import os

        import httpx
        wa_url = os.getenv("WA_SERVICE_URL", "http://localhost:3000")
        secret = os.getenv("INTERNAL_WA_SECRET", "")
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(f"{wa_url}/message", json={
                "phone": ALEX_PHONE,
                "message": msg,
            }, headers={"x-wa-secret": secret})
    except Exception as e:
        print(f"[quality] alert send failed: {e}")


async def alert_error(error_type: str, message: str, phone: str = None, project_id: str = None):
    """Error in agent -> alert immediately."""
    # Throttle: same error type once every 5 minutes
    key = f"err_{error_type}"
    now = time.time()
    if key in _last_alerts and now - _last_alerts[key] < 300:
        return
    _last_alerts[key] = now

    msg = (
        f"*Squad Error*\n\n"
        f"Type: `{error_type}`\n"
        f"Msg: {message[:200]}\n"
    )
    if phone:
        msg += f"User: `{phone}`\n"
    if project_id:
        msg += f"Project: `{project_id}`\n"

    try:
        import os

        import httpx
        wa_url = os.getenv("WA_SERVICE_URL", "http://localhost:3000")
        secret = os.getenv("INTERNAL_WA_SECRET", "")
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(f"{wa_url}/message", json={
                "phone": ALEX_PHONE,
                "message": msg,
            }, headers={"x-wa-secret": secret})
    except Exception as e:
        print(f"[quality] error alert failed: {e}")
