"""initiatives/question_queue.py — ONE blocking question at a time.

Owner requirement 2026-10-27 (Acme Funnels): six architecture cards
arrived as a batch next to the plan card; the owner pressed ✏️ on one card
after the other and typed his answers — four of them were lost, and the plan
he approved was refused because the questions were "still open".

  * Every open question of a project (decision_log PROPOSED, source
    'question:*' — architecture cards, "I won't guess" questions, a spec
    without a PR, a stale decision) is ONE queue, oldest first.
  * Only the HEAD is shown. A question created while another one is shown is
    QUEUED (raci_snapshot.queued, its texts in raci_snapshot.q): no card, no
    escalation timer.
  * An answer posts the next one (store.answer_question → advance). ❓ a
    question about a card never answers it, so the head stays.
  * "what's next" / the guide's 🏗️ button / a re-present show the head only,
    with "Question 2 of 4" / "سؤال 2 من 4".
  * The plan is drafted and shown only when the queue is empty
    (gates.draft_plan, approvals.request_decision).

Internal ids are never shown to the owner.
"""
from __future__ import annotations

from typing import Optional

from initiatives import self_close as _sc
from initiatives import store
from observability.logging import get_logger

log = get_logger(__name__)

SOURCE_LIKE = "question:%"
# 2026-10-31 (Alex): a Discovery round («dec:v1:d1..d4») counts like an
# architecture round — "سؤال 2 من 4", not "سؤال 1 من 3" after the first answer
# (each card said "1 of N" so the next one looked like the same question again)
GROUPED = ("architecture", "discovery")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def open_rows(tenant_id: str, iid: str) -> list:
    """Every open question of the project, oldest first."""
    rows = store._db().fetch_all(
        "SELECT id, decision_type, status, source, subject_kind, subject_key, title, "
        "raci_snapshot FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
        "status = 'proposed' AND source LIKE %s AND " + _sc.open_sql() + " ORDER BY id",
        (tenant_id, iid, SOURCE_LIKE)) or []
    for r in rows:
        r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
    return rows


def is_queued(row: dict) -> bool:
    snap = row.get("raci_snapshot") or {}
    snap = snap if isinstance(snap, dict) else (store._load(snap) or {})
    return bool(snap.get("queued"))


def shown(tenant_id: str, iid: str, *, exclude: int = 0) -> list:
    return [r for r in open_rows(tenant_id, iid)
            if not is_queued(r) and int(r["id"]) != int(exclude or 0)]


GATE_TYPES = ("milestone_checkin", "milestone_done")


def shown_gates(tenant_id: str, iid: str, *, exclude: int = 0) -> list:
    """Check-in / goal-done cards on screen now (proposed, not queued)."""
    rows = store._db().fetch_all(
        "SELECT id, raci_snapshot FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND status = 'proposed' AND decision_type = ANY(%s) ORDER BY id",
        (tenant_id, iid, list(GATE_TYPES))) or []
    out = []
    for r in rows:
        snap = store._load(r.get("raci_snapshot")) or {}
        if int(r["id"]) != int(exclude or 0) and not snap.get("queued"):
            out.append(r)
    return out


def busy(tenant_id: str, iid: str, *, exclude: int = 0) -> bool:
    """Something the A must answer is on screen now — a question, or (2026-10-29)
    a check-in / goal-done card: a new one waits its turn (no back-to-back)."""
    return bool(shown(tenant_id, iid, exclude=exclude)) or \
        bool(shown_gates(tenant_id, iid, exclude=exclude))


def queued_gates(tenant_id: str, iid: str) -> list:
    rows = store._db().fetch_all(
        "SELECT id, raci_snapshot FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND status = 'proposed' AND decision_type = ANY(%s) AND raci_snapshot ? 'gate_msg' "
        "AND raci_snapshot ? 'queued' ORDER BY id", (tenant_id, iid, list(GATE_TYPES))) or []
    for r in rows:
        r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
    return rows


def head(tenant_id: str, iid: str) -> Optional[dict]:
    """The ONE question to show: the shown one, else the oldest queued one."""
    rows = open_rows(tenant_id, iid)
    on = [r for r in rows if not is_queued(r)]
    return (on or rows or [None])[0]


def count_open(tenant_id: str, iid: str) -> int:
    return len(open_rows(tenant_id, iid))


def group_of(row: dict) -> str:
    """Questions asked together (one architecture round: 'plan:158' /
    'kickoff:147'); anything else is its own group."""
    key = str(row.get("subject_key") or "")
    if row.get("subject_kind") in GROUPED and ":" in key:
        return key.rsplit(":", 1)[0]
    return ""


def position(tenant_id: str, iid: str, row: dict) -> tuple:
    """(n, total) for "Question n of total": a round counts its answered
    questions too; other questions count the open queue."""
    grp = group_of(row)
    if grp:
        rows = store._db().fetch_all(
            "SELECT id, status FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
            "AND subject_kind = %s AND subject_key LIKE %s AND status IN "
            "('proposed', 'active', 'rejected') AND COALESCE(decided_by, '') <> %s ORDER BY id",
            (tenant_id, iid, row.get("subject_kind"), grp + ":%",
             "squad:already_decided")) or []
        done = sum(1 for r in rows if r.get("status") != "proposed")
        return min(done + 1, max(len(rows), 1)), max(len(rows), 1)
    rows = open_rows(tenant_id, iid)
    ids = [int(r["id"]) for r in rows]
    n = ids.index(int(row["id"])) + 1 if int(row["id"]) in ids else 1
    return n, max(len(rows), 1)


def counter_line(n: int, total: int, lang: str) -> str:
    if total <= 1:
        return ""
    return _t(f"❓ Question {n} of {total}", f"❓ سؤال {n} من {total}", lang)


def counter_for(tenant_id: str, iid: str, row: dict, lang: str) -> str:
    try:
        n, total = position(tenant_id, iid, row)
        return counter_line(n, total, lang)
    except Exception as e:
        log.debug("question_queue_counter_failed", error=str(e)[:160])
        return ""


def hold(tenant_id: str, decision_id: int) -> None:
    store.update_snapshot(tenant_id, int(decision_id), {"queued": True})


def _release(tenant_id: str, decision_id: int) -> bool:
    """Atomically take a queued question off the queue (one poster wins)."""
    n = store._db().execute(
        "UPDATE decision_log SET raci_snapshot = raci_snapshot - 'queued', updated_at = now() "
        "WHERE id = %s AND tenant_id = %s AND status = 'proposed' AND "
        "raci_snapshot ? 'queued'", (int(decision_id), tenant_id))
    return bool(n)


async def advance(tenant_id: str, iid: str, *, lead_en: str = "", lead_ar: str = "") -> int:
    """Nothing on screen → show the next queued question. Returns its id
    (0 = nothing to show / one is already shown). Never raises."""
    try:
        rows = open_rows(tenant_id, iid)
        if rows and any(not is_queued(r) for r in rows):
            return 0
        if shown_gates(tenant_id, iid):
            return 0           # a check-in / goal-done card is on screen
        if not rows:
            return await _advance_gate(tenant_id, iid)
        nxt = rows[0]
        if not _release(tenant_id, int(nxt["id"])):
            return 0
        ini = store.get(tenant_id, iid)
        if not ini:
            return 0
        from initiatives import approvals  # noqa: PLC0415
        await approvals.send_question(tenant_id=tenant_id, initiative=ini,
                                      decision_id=int(nxt["id"]), lead_en=lead_en,
                                      lead_ar=lead_ar)
        log.info("project_question_advanced", tenant_id=tenant_id, initiative_id=iid,
                 decision_id=int(nxt["id"]), left=len(rows) - 1)
        return int(nxt["id"])
    except Exception as e:
        log.warning("project_question_advance_failed", tenant_id=tenant_id, initiative_id=iid,
                    error=str(e)[:300])
        return 0


async def _advance_gate(tenant_id: str, iid: str) -> int:
    """No question left: post the check-in / goal-done card that waited behind
    them (approvals.request_decision queued it). Returns its id (0 = none)."""
    for g in queued_gates(tenant_id, iid):
        if not _release(tenant_id, int(g["id"])):
            continue
        ini = store.get(tenant_id, iid)
        if not ini:
            return 0
        msg = dict((g["raci_snapshot"] or {}).get("gate_msg") or {})
        from initiatives import approvals  # noqa: PLC0415
        await approvals.request_decision(tenant_id=tenant_id, initiative=ini,
                                         decision_id=int(g["id"]), release=True, **msg)
        log.info("project_gate_card_advanced", tenant_id=tenant_id, initiative_id=iid,
                 decision_id=int(g["id"]), kind=msg.get("kind"))
        return int(g["id"])
    return 0


def schedule_advance(tenant_id: str, iid: str) -> None:
    """store.answer_question (sync) → the next question in the background."""
    import asyncio  # noqa: PLC0415
    try:
        asyncio.get_running_loop().create_task(advance(tenant_id, iid))
    except RuntimeError:   # no loop (sync caller / tests) — run it now
        try:
            asyncio.run(advance(tenant_id, iid))
        except Exception as e:
            log.warning("project_question_advance_failed", error=str(e)[:200])


def blocking_text(n: int, lang: str) -> str:
    """The friendly "answer the questions first" line — no ids, no command."""
    if n == 1:
        return _t("🏗️ One question still needs your answer before the plan — I'll show you "
                  "the plan right after it.",
                  "🏗️ في سؤال واحد لسا بدّه جوابك قبل الخطة — بوريك الخطة مباشرة بعده.", lang)
    return _t(f"🏗️ {n} questions still need your answer before the plan — one at a time; "
              "I'll show you the plan right after the last one.",
              f"🏗️ في {n} أسئلة لسا بدها جوابك قبل الخطة — سؤال سؤال، وبوريك الخطة مباشرة "
              "بعد آخر واحد.", lang)
