"""initiatives/transient.py — a project step that failed for a TRANSIENT infra
reason is retried automatically, never "ended without a PR — skip?".

2026-10-29 (Acme Funnels, goal 2): after the 2026-10-28 memory-thrash
worker restarts, every GitHub installation-token fetch of the tenant failed
(a poisoned asyncio lock — fixed in api/github_app.py). Three steps failed the
pre-flight with "GitHub connection is temporarily unavailable — a transient
hiccup", and each became an open question whose card offered only «⏭️ تخطّى»
(= drop the step from the goal) or «✏️ تعديل». Nothing was wrong with the
steps; skipping would have silently dropped real work.

Now (initiatives/execution.ask_about_failed):

  * the step's last pipeline message is classified (PURE, classify):
      preflight    the pre-flight refused to start — nothing ran, nothing was
                   spent (GitHub temporarily unavailable). 3 automatic retries.
      interrupted  the run was cut by the infrastructure (a worker restart /
                   the stuck-spec reaper) before any PR. 1 retry (it costs a run).
    anything else is a real outcome → today's question.
  * a transient step is re-dispatched (fresh spec, same brief) after a backoff
    (BACKOFF_S, measured from the failure); while it waits nothing is sent to
    the owner (progress skips its "⚠️ Stopped" line).
  * only when the retries are used up does the A get a card — kind
    'spec_retry': «🔁 جرّب مرة تانية» first, then skip / change — in his
    language, and Ops Attention lists it (api/ops_v2/attention.py, source
    'project_infra').

Retry bookkeeping lives in epic_events (kind 'transient_retry'); the A pressing
🔁 starts a new round (event 'retry_by_a'), so his retry gets the automatic
retries again.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

PREFLIGHT = "preflight"
INTERRUPTED = "interrupted"
MAX_RETRIES = {PREFLIGHT: 3, INTERRUPTED: 1}
# seconds after the failure before automatic retry n (0-based)
BACKOFF_S = (120, 600, 1800)
EVENT = "transient_retry"
EVENT_A = "retry_by_a"

# lower-case substrings of the step's last pipeline message
_PREFLIGHT_SIGS = (
    "connection is temporarily unavailable",
    "a transient hiccup",
    "github was briefly unavailable",
)
_INTERRUPTED_SIGS = (
    "execution was interrupted",
    "stuck past",
    "worker restarted",
    "interrupted by a restart",
)
# a REAL blocker in the same message wins — never auto-retry a missing install,
# an unreachable repo or a config error (retrying cannot fix those)
_PERMANENT_SIGS = (
    "isn't installed", "is not installed", "isn't connected", "can't reach",
    "no repos configured", "resolved empty", "could not parse repo", "token check crashed",
)


def classify(message: str) -> str:
    """'' | 'preflight' | 'interrupted' for a step's last pipeline message. PURE."""
    low = (message or "").lower()
    if not low or any(s in low for s in _PERMANENT_SIGS):
        return ""
    if any(s in low for s in _PREFLIGHT_SIGS):
        return PREFLIGHT
    if any(s in low for s in _INTERRUPTED_SIGS):
        return INTERRUPTED
    return ""


# 2026-10-29 04:39–05:47: the re-dispatched steps 62/64 were cut by FIVE worker
# deadman restarts; the recovery agent resumed them 3× and then marked their
# milestones failed ("exhausted N recovery attempts") — the step's last message is
# the generic "❌ Couldn't finish … couldn't be completed automatically", so the
# signal is on the milestones (milestones.todo_id → todos.spec_id).
_SQL_RESTART_KILLED = (
    "SELECT 1 FROM milestones m JOIN todos t ON t.id = m.todo_id "
    "WHERE t.spec_id = %s AND m.status = 'failed' "
    "AND m.data->>'last_error' LIKE %s LIMIT 1"
)


def restart_killed(spec_id: str) -> bool:
    """The spec's milestones were failed by the recovery agent after repeated
    worker restarts (stranded resumes), not by the work itself."""
    if not spec_id:
        return False
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(_SQL_RESTART_KILLED, (spec_id, "%recovery attempts%"))
            return bool(cur.fetchone())
    except Exception as e:  # noqa: BLE001
        log.warning("project_transient_restart_probe_failed", spec_id=spec_id[:24],
                    error=str(e)[:200])
        return False


def last_message(es: dict) -> str:
    """The step's last pipeline message (the epic sink), markdown stripped."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        from v2.epics import driver  # noqa: PLC0415
        phone = driver.epic_phone(es["epic_id"], es["id"])
        msgs = [e for e in plan_store.events_for([es["epic_id"]], "spec_msg")
                if ((e.get("data_json") or {}).get("phone") or "") == phone]
        last = str(((msgs[-1:] or [{}])[0].get("data_json") or {}).get("message") or "")
        return re.sub(r"[*_]", "", last).strip()[:400]
    except Exception as e:  # noqa: BLE001
        log.warning("project_transient_last_message_failed", epic_spec=es.get("id"),
                    error=str(e)[:200])
        return ""


def _mine(rows: list, es_id: Any) -> list:
    out = []
    for e in rows or []:
        d = e.get("data_json") or {}
        try:
            if int(d.get("epic_spec") or 0) == int(es_id):
                out.append(d)
        except (TypeError, ValueError):
            log.debug("project_transient_bad_event", data=str(d)[:120])
            continue
    return out


def _round(es: dict) -> int:
    from initiatives import plan_store  # noqa: PLC0415
    return len(_mine(plan_store.events_for([es["epic_id"]], EVENT_A), es["id"]))


def attempts(es: dict) -> int:
    """Automatic retries already made in the current round (a 🔁 by the A
    starts a new round)."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        rnd = _round(es)
        return sum(1 for d in _mine(plan_store.events_for([es["epic_id"]], EVENT), es["id"])
                   if int(d.get("round") or 0) == rnd)
    except Exception as e:  # noqa: BLE001
        log.warning("project_transient_attempts_failed", epic_spec=es.get("id"),
                    error=str(e)[:200])
        return 0


def _age_s(es: dict, now: Optional[datetime] = None) -> Optional[float]:
    at = es.get("updated_at")
    if not isinstance(at, datetime):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - at).total_seconds()


def decide(kind: str, n_done: int, age_s: Optional[float]) -> tuple:
    """PURE. (action, wait_s): 'retry' now · 'wait' wait_s more · 'ask' (not
    transient, or the automatic retries are used up)."""
    if not kind or n_done >= MAX_RETRIES.get(kind, 0):
        return "ask", 0
    need = BACKOFF_S[min(n_done, len(BACKOFF_S) - 1)]
    if age_s is None or age_s >= need:
        return "retry", 0
    return "wait", max(1, int(need - age_s))


def state(es: dict, message: Optional[str] = None, *, now: Optional[datetime] = None) -> dict:
    """{'kind', 'attempts', 'max', 'action', 'wait_s', 'message'} of a step."""
    msg = last_message(es) if message is None else message
    kind = classify(msg) if es.get("status") == "failed" else ""
    if not kind and es.get("status") == "failed" and not es.get("pr_urls")             and restart_killed(str(es.get("spec_id") or "")):
        kind = INTERRUPTED
    if not kind:
        return {"kind": "", "attempts": 0, "max": 0, "action": "ask", "wait_s": 0,
                "message": msg}
    n = attempts(es)
    action, wait_s = decide(kind, n, _age_s(es, now))
    return {"kind": kind, "attempts": n, "max": MAX_RETRIES[kind], "action": action,
            "wait_s": wait_s, "message": msg}


def retry(tenant_id: str, es: dict, *, kind: str, attempt: int, by: str = "auto") -> None:
    """Re-dispatch: the step back to 'planned' with a FRESH spec (same brief —
    nothing about the work changed). Mutates es so this tick dispatches it."""
    from initiatives import plan_store  # noqa: PLC0415
    rnd = _round(es)
    plan_store.update_epic_spec(tenant_id, int(es["id"]), status="planned", spec_id=None)
    plan_store.event(es["epic_id"], EVENT, {"epic_spec": int(es["id"]), "kind": kind,
                                            "attempt": int(attempt), "round": rnd,
                                            "failed_spec": es.get("spec_id"), "by": by})
    from initiatives import step_bounds  # noqa: PLC0415 — its old PRs are closed later
    step_bounds.record_superseded(es, f"retried ({kind})")
    es.update(status="planned", spec_id=None)
    log.info("project_step_transient_retry", epic_spec=es["id"], kind=kind, attempt=attempt,
             by=by)


def _ids_where(ms: list, pick) -> set:
    out: set = set()
    for m in ms or []:
        for es in m.get("specs") or []:
            if es.get("status") != "failed":
                continue
            try:
                if pick(state(es)):
                    out.add(int(es["id"]))
            except Exception as e:  # noqa: BLE001
                log.debug("project_transient_ids_failed", error=str(e)[:160])
    return out


def quiet_ids(ms: list) -> set:
    """Failed steps being retried automatically — the owner hears nothing
    about them (progress skips '⚠️ Stopped')."""
    return _ids_where(ms, lambda st: st["kind"] and st["action"] in ("retry", "wait"))


def infra_ids(ms: list) -> set:
    """Failed steps whose automatic retries on an infra failure are used up."""
    return _ids_where(ms, lambda st: st["kind"] and st["action"] == "ask")


# ── the card after the retries are used up ───────────────────────────────

_REASON_EN = {PREFLIGHT: "GitHub was unreachable from Squad's servers (a temporary infrastructure "
                         "problem, not your repo)",
              INTERRUPTED: "Squad's server restarted in the middle of the run (a temporary "
                           "infrastructure problem, nothing in your code)"}
_REASON_AR = {PREFLIGHT: "سيرفرات Squad ما قدرت توصل لـGitHub (مشكلة مؤقتة بـ Squad، مش بالريبو تبعك)",
              INTERRUPTED: "سيرفر Squad رجع اشتغل من أول بنص التنفيذ (مشكلة مؤقتة بـ Squad، مش "
                           "بالكود تبعك)"}


def _times_ar(n: int) -> str:
    return {1: "مرة وحدة", 2: "مرتين"}.get(n, f"{n} مرات")


def question_texts(title: str, kind: str, n: int) -> tuple:
    """(en, ar) of the 🔁 card. The Arabic text carries no English sentence. PURE."""
    en = (f"'{title}' couldn't start: {_REASON_EN.get(kind, _REASON_EN[PREFLIGHT])}. "
          f"I retried it automatically {n} time{'s' if n != 1 else ''} and it still failed; "
          "it has been reported for a fix. Press 🔁 Try again to run it now — nothing in the "
          "step changes. ⏭️ Skip would drop it from the goal.")
    ar = (f"«{title}» ما قدرت تبلّش: {_REASON_AR.get(kind, _REASON_AR[PREFLIGHT])}. "
          f"جرّبتها تلقائياً {_times_ar(n)} وما زبطت، والمشكلة انبلّغت لتنصلح. "
          "اكبس «🔁 جرّب مرة تانية» لتشتغل هلّق — ما في شي بيتغيّر بالخطوة. "
          "«⏭️ تخطّى» بتشيلها من الهدف.")
    return en, ar


# the WHOLE answer is a retry word (the 🔁 button sends "retry"); "again but use
# X" is a change request and keeps today's path (brief += the answer)
_RETRY_RE = re.compile(r"^\s*(?:🔁\s*)?(?:|retry|try again|again|re-?run|retry it|try it again|"
                       r"جرّب مرة تانية|جرب مرة تانية|جرّب مرة ثانية|جرب مرة ثانية|جرّب|جرب|"
                       r"عيد|أعد|اعد|عيدها|أعدها)\s*[.!؟?]*\s*$", re.I)


def retry_answer(answer: str) -> bool:
    return bool((answer or "").strip()) and bool(_RETRY_RE.match(answer or ""))


async def ask_exhausted(tenant_id: str, ini: dict, es: dict, st: dict) -> Optional[int]:
    """The 🔁 card to the A + Ops Attention (the open question carries the
    snapshot key 'infra_retry' — api/ops_v2/attention.py lists it). Returns
    the decision id."""
    from initiatives import approvals, plan_store  # noqa: PLC0415
    en, ar = question_texts(str(es.get("title") or ""), st["kind"], int(st["attempts"]))
    did = await approvals.ask_open_question(
        tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar, asked_by="squad",
        subject_kind="epic_spec", subject_key=str(es["id"]),
        snapshot_extra={"infra_retry": {"kind": st["kind"], "attempts": int(st["attempts"]),
                                        "last": str(st.get("message") or "")[:300]}})
    plan_store.event(es["epic_id"], "a_question", {"epic_spec": es["id"],
                                                   "text": "infra retries used up"})
    log.warning("project_step_infra_retries_exhausted", tenant_id=tenant_id,
                initiative_id=ini.get("id"), epic_spec=es["id"], kind=st["kind"],
                attempts=st["attempts"], decision_id=did)
    return did


def retry_by_a(tenant_id: str, es: dict, *, question_id: Any, user_id: str) -> None:
    """The A pressed 🔁: a new round (the automatic retries are available
    again) + re-dispatch with a fresh spec, brief unchanged."""
    from initiatives import plan_store  # noqa: PLC0415
    plan_store.event(es["epic_id"], EVENT_A, {"epic_spec": int(es["id"]),
                                              "question_id": question_id, "by": user_id})
    from initiatives import step_bounds  # noqa: PLC0415 — its old PRs are closed later
    step_bounds.record_superseded(es, "redone by the decision-maker")
    plan_store.update_epic_spec(tenant_id, int(es["id"]), status="planned", spec_id=None)
