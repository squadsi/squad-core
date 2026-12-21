"""initiatives/step_watch.py — a project step never waits in silence.

Incident 2026-10-31 (Alex, ini_677e5dfb8a, step es84 / spec_f495ad1e7eac409c):
step 2/2 of a project spec parked on a planner question at 11:35 (session state
spec_awaiting_planner_answer). Project steps run in headless 'epic:' sessions,
so the question went to the epic_events sink (shared.wa_send); the epics driver
mapped the unknown state to "wait"; the recovery reaper exempts human-wait
states and planner_park released the milestone claim (no heartbeat). The step
sat "executing" for 60+ minutes and the owner heard nothing after "Started".
The question itself was false: step 1 of the SAME spec had just ADDED the file
the planner "could not find" (the code index predates the step's branch).

Rules (idempotent: every action is one epic_events row, kind 'step_watch',
with a unique 'key'):

1. Planner park in a project step (on_planner_park):
   a. Squad answers itself when the question names a file an earlier step of
      the same spec changed in that repo (a grounding note, once per
      milestone); the step resumes in the SAME session / branch;
   b. otherwise the question goes to the project's A as a project question
      (one open question per step: the normal card / thread / escalation);
      the A's answer (planner_answer, from execution.on_answer) resumes the
      SAME session at the parked step: no new spec, earlier steps' work kept.
2. Stall (check_stall): an in-flight step whose spec, session, milestones and
   durable jobs show no progress for SQ_STEP_STALL_MIN (15) minutes, with no
   live durable job and not waiting on a person -> the current todo is resumed
   once (durable spec.todo) + Ops Attention + one thread line. A second stall
   of the same spec (or a session that vanished under a non-terminal spec) ->
   Ops Attention (error) + one thread line, no more automatic action.

3. Squad decides (2026-11-05, Alex ini_ecbe33aaaa es162): when the plain-question pass
   says nothing in a planner question needs the owner (owner_clarity: a code-level point),
   Squad settles it itself — ONE decision per park and per step milestone (key
   decided:<park>), the SAME session resumes at the parked step with a grounding note built
   from the decision, and the owner gets ONE plain line in the project thread («قررت كذا،
   قلّي إذا بدك غير», owner_clarity phrasing + validation). An empty decision, a failed
   resume or a second park of the same milestone → the normal card. Flag
   stepwatch-decide (flag store tenant > global, then env; default on; off = no
   self-decision, the card goes out as before).

.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV = "step_watch"
WORK_STATES = frozenset({"spec_executing_parallel", "executing"})
PLANNER_STATE = "spec_awaiting_planner_answer"
_MIN_STEM = 6


def enabled() -> bool:
    return True


def decide_enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("step_watch_decide_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def stall_minutes() -> int:
    try:
        return max(5, min(int(os.getenv("SQ_STEP_STALL_MIN", "15")), 240))
    except ValueError as e:
        log.debug("step_watch_bad_stall_min", error=str(e)[:80])
        return 15


# ── pure helpers ────────────────────────────────────────────────────────

def _data(sess: Optional[dict]) -> dict:
    raw = (sess or {}).get("data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            log.debug("step_watch_session_data_bad", error=str(e)[:80])
            raw = {}
    return raw if isinstance(raw, dict) else {}


def pending_question(sess: Optional[dict]) -> dict:
    p = _data(sess).get("pending_planner_question")
    return p if isinstance(p, dict) and p.get("question") else {}


def park_key(es_id: Any, pend: dict) -> str:
    return f"{int(es_id)}:{pend.get('milestone_id') or ''}:{pend.get('asked_at') or ''}"


def earlier_work(sess: Optional[dict], project_id: str, before_idx: int) -> dict:
    """{files, branch} that an earlier, successful todo of this spec changed in
    project_id (metadata only: paths + branch name)."""
    v2 = _data(sess).get("todo_pipeline_v2") or {}
    files: list = []
    branch = ""
    for t in v2.get("completed_todos") or []:
        if not isinstance(t, dict) or not t.get("ok"):
            continue
        idx = t.get("idx")
        if not isinstance(idx, int) or idx >= int(before_idx):
            continue
        for m in t.get("milestones") or []:
            if not isinstance(m, dict) or not m.get("ok") or m.get("project_id") != project_id:
                continue
            for f in m.get("files_changed") or []:
                if isinstance(f, str) and f and f not in files:
                    files.append(f)
            branch = m.get("branch") or branch
    return {"files": files, "branch": branch}


def named_files(question: str, files: list) -> list:
    """Earlier-step files the question names (path, basename, or a distinctive
    stem such as AiFunnelGenerator)."""
    q = question or ""
    out = []
    for f in files or []:
        base = f.rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0]
        if f in q or base in q or (len(stem) >= _MIN_STEM
                                   and re.search(r"(?<!\w)" + re.escape(stem) + r"(?!\w)", q)):
            out.append(f)
    return out


def self_answer_note(question: str, work: dict, project_name: str) -> str:
    """The grounding note Squad gives its own planner, or "" (ask a person)."""
    hit = named_files(question, work.get("files") or [])
    if not hit:
        return ""
    others = [f for f in work.get("files") or [] if f not in hit][:6]
    return (
        "[Squad note, not from the customer] "
        + ", ".join(hit[:6])
        + f" exist(s) in THIS repo ({project_name or 'this project'}): an earlier step of this "
        "same task created or changed it on branch "
        + (work.get("branch") or "this task's branch")
        + (f" (together with {', '.join(others)})" if others else "")
        + ". The code index predates that branch; read the file in your working tree. "
        "Keep to the approved plan for this step and repo. If the step truly cannot be done "
        "here, stop and explain instead of changing another repo."
    )


def _age_min(ts: Any, now: datetime) -> float:
    if not isinstance(ts, datetime):
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() / 60.0


def stall_decision(*, sess_state: str, age_min: float, live_job: bool, attempts: int,
                   escalated: bool, limit: int) -> str:
    """PURE: 'none' | 'resume' | 'escalate'."""
    if live_job or age_min < limit:
        return "none"
    if sess_state and sess_state not in WORK_STATES:
        return "none"          # a person / gate owns it (planner park handled apart)
    if not sess_state:
        return "none" if escalated else "escalate"   # session vanished
    if attempts < 1:
        return "resume"
    return "none" if escalated else "escalate"


# ── store (epic_events) ─────────────────────────────────────────────────

def _rows(epic_id: int) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    out = []
    for r in plan_store.events_for([int(epic_id)], EV):
        d = r.get("data_json") or {}
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError as e:
                log.debug("step_watch_event_bad", error=str(e)[:80])
                d = {}
        out.append(d if isinstance(d, dict) else {})
    return out


def _has(epic_id: int, key: str) -> bool:
    return any(d.get("key") == key for d in _rows(epic_id))


def _record(epic_id: int, key: str, **data) -> None:
    from initiatives import plan_store  # noqa: PLC0415
    plan_store.event(int(epic_id), EV, {"key": key, **data,
                                        "at": datetime.now(timezone.utc).isoformat()})


# ── side effects ────────────────────────────────────────────────────────

def ops_attention(tenant_id: str, *, fp: str, title: str, sample: str,
                  level: str = "warning") -> None:
    try:
        from v2.live_logs.incidents import upsert_incident  # noqa: PLC0415
        upsert_incident(tenant_id or "_platform", "_platform",
                        {"pattern": fp, "level": level, "count": 1, "sample": sample[:2000]},
                        source="app", fingerprint=fp, title=title[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("step_watch_ops_failed", error=type(e).__name__)


async def notice(tenant_id: str, ini: dict, text_en: str, text_ar: str) -> int:
    """One plain line to the project's A, in the project thread — every notice
    here is a stalled / stuck / blocked step, so it is an ATTENTION event
    (top-level pointer, 2026-11-01). Returns the number of deliveries."""
    n = 0
    try:
        from initiatives import progress, threads  # noqa: PLC0415
        for user, letter in progress.recipients(tenant_id, ini["id"]):
            if letter != "A":
                continue
            lang = progress._user_lang(tenant_id, user, ini)
            tok = threads.enter(tenant_id, ini, user=user)
            try:
                with threads.attention(kind="step_blocked"):
                    await progress.deliver(tenant_id, user,
                                           text_ar if lang == "ar" else text_en, lang=lang)
                n += 1
            finally:
                threads.leave(tok)
    except Exception as e:  # noqa: BLE001
        log.warning("step_watch_notice_failed", error=str(e)[:200])
    return n


class _Orch:
    """The minimal orchestrator surface planner_park.handle_planner_answer uses."""

    def __init__(self, orch: Any):
        self._o = orch
        ws = getattr(orch, "wa_send", None)
        if ws is None:
            from shared import wa_send as ws  # noqa: PLC0415
        self.wa_send = ws

    def _cancel_execution(self, session: dict):
        if self._o is not None and hasattr(self._o, "_cancel_execution"):
            return self._o._cancel_execution(session)
        raise RuntimeError("cancel unavailable")


async def _resume_with(sess: dict, text: str, orch: Any) -> str:
    from v2.orchestration import planner_park  # noqa: PLC0415
    phone = sess.get("phone") or ""
    return await planner_park.handle_planner_answer(_Orch(orch), sess, text, "epic",
                                                    sess.get("chat_id") or phone)


# ── 1b. cross-repo lookup / one card per question (2026-11-01, es94) ──────
#
# Alex, ini_677e5dfb8a es94: the Main App planner parked 3× on «the exact field
# name / value of capability type in the V1 generate request — I can't see V1
# code from here». (1) Nobody looked in V1. (2) Each answer («skip») went to the
# planner verbatim, it re-planned the SAME milestone, re-asked (new asked_at ->
# new park key -> new card): 3 cards for one question.

_SKIP_WORDS = frozenset({"skip", "later", "idk", "i don't know", "dont know", "تخطي", "تخطى",
                         "تخطّى", "بعدين", "ما بعرف", "مش عارف", "لا أعرف", "لا اعرف"})
REASK_CAP = 1
_XREPO_STALE_MIN = 20


def answer_text(answer: str) -> str:
    """The text the parked planner resumes with: a 'skip' is not an answer."""
    a = (answer or "").strip()
    if a.lower().strip(" .!?؟") not in _SKIP_WORDS:
        return a
    return ("[Squad note, not from the customer] The decision-maker skipped this question "
            "(no answer). Do not ask it again. Look the fact up yourself in this repo and in "
            "the project's other repos (list_project_repos / search_project_repo / "
            "read_project_repo_file); if it is truly in no code, continue with the most "
            "conservative choice that matches the existing code and the approved plan, and "
            "state that assumption in the PR description.")


def prior_answer(rows: list, es_id: Any, pend: dict) -> dict:
    """PURE: the last answer the A gave (and Squad delivered) to a question of the
    SAME step milestone, {} when none."""
    pre = f"{int(es_id)}:{pend.get('milestone_id') or ''}:"
    done = {str(d.get("key"))[len("delivered:"):] for d in rows
            if str(d.get("key") or "").startswith("delivered:" + pre)}
    best: dict = {}
    for d in rows:
        k = str(d.get("key") or "")
        if k.startswith("answer:" + pre) and k[len("answer:"):] in done:
            best = d
    return best


async def _cross_repo(tenant_id: str, ini: dict, es: dict, pend: dict, pk: str,
                      epic_id: int, rows: list) -> dict:
    """Squad's own read of the project's other repos, once per park."""
    from initiatives import cross_repo  # noqa: PLC0415
    done = next((d for d in rows if d.get("key") == f"xrepo:{pk}"), None)
    if done is not None:
        return done
    started = next((d for d in rows if d.get("key") == f"xrepo_started:{pk}"), None)
    if started is not None:
        try:
            age = _age_min(datetime.fromisoformat(str(started.get("at"))), datetime.now(timezone.utc))
        except ValueError as e:
            log.debug("step_watch_xrepo_started_bad_at", error=str(e)[:80])
            age = _XREPO_STALE_MIN
        if age < _XREPO_STALE_MIN:
            return {"pending": True}
    _record(epic_id, f"xrepo_started:{pk}", epic_spec=int(es["id"]))
    res = await cross_repo.lookup(
        tenant_id, project_id=str(pend.get("project_id") or ""),
        question=str(pend.get("question") or ""), asking_project=str(pend.get("project_name") or ""),
        step_title=str(es.get("title") or ""), initiative_id=str(ini.get("id") or ""))
    _record(epic_id, f"xrepo:{pk}", epic_spec=int(es["id"]), found=bool(res.get("found")),
            project=res.get("project") or "", answer=str(res.get("answer") or "")[:1500],
            evidence=(res.get("evidence") or [])[:6], searched=(res.get("searched") or [])[:8],
            findings=(res.get("findings") or [])[:4])
    return res


def step_questions(tenant_id: str, initiative_id: str, es_id: Any) -> list:
    """The planner-park question decisions of one step, oldest first."""
    from initiatives import store  # noqa: PLC0415
    out = []
    for r in sorted(store.decision_log_rows(tenant_id, initiative_id) or [],
                    key=lambda x: int(x.get("id") or 0)):
        if (r.get("subject_kind"), str(r.get("subject_key") or ""), r.get("decision_type")) != \
                ("epic_spec", str(int(es_id)), "open_question"):
            continue
        snap = store._load(r.get("raci_snapshot")) or {}
        pp = snap.get("planner_park") if isinstance(snap, dict) else None
        if isinstance(pp, dict):
            out.append({"id": int(r["id"]), "status": r.get("status"),
                        "milestone_id": pp.get("milestone_id") or ""})
    return out


async def close_cards(tenant_id: str, decision_ids: list, line_en: str, line_ar: str) -> int:
    """Close the CARDS of these decisions in place (every copy, every channel) with
    one line. #copies edited. The decision row itself is never touched: an owner's
    question is closed only by the owner or under his signed ticket (alembic 105
    sq_decision_guard / security/owner_override) — ops use that for a still-open one."""
    from chat import actions, cards, repo  # noqa: PLC0415
    n = 0
    for did in decision_ids:
        acts = repo.for_decision(tenant_id, int(did))
        for a in acts:
            repo.supersede(a["id"])
        n += await actions.update_copies(
            tenant_id, [repo.get_action(a["id"]) or dict(a) for a in acts],
            outcome=lambda a: cards.t(line_en, line_ar, actions._lang(a)))
    return n


async def close_duplicates(tenant_id: str, initiative_id: str, es_id: Any) -> dict:
    """Every question card of a step after the first one of its milestone ->
    «🔁 مكرر» in place. {first: {milestone: id}, closed: [ids], copies: n}."""
    first: dict = {}
    dups: list = []
    for q in step_questions(tenant_id, initiative_id, es_id):
        if q["milestone_id"] in first:
            dups.append((q["id"], first[q["milestone_id"]]))
        else:
            first[q["milestone_id"]] = q["id"]
    n = 0
    for did, orig in dups:
        n += await close_cards(tenant_id, [did], f"🔁 Duplicate — same question as #{orig}.",
                               f"🔁 مكرر — نفس سؤال البطاقة #{orig}.")
    return {"first": first, "closed": [d for d, _ in dups], "copies": n}


async def _xrepo_answered(tenant_id: str, ini: dict, es: dict, sess: dict, orch: Any,
                          pk: str, epic_id: int, xr: dict) -> dict:
    from initiatives import cross_repo  # noqa: PLC0415
    es_id = int(es["id"])
    _record(epic_id, f"xself:{pk}", epic_spec=es_id, project=xr.get("project") or "",
            files=[e.get("file") for e in xr.get("evidence") or []][:6])
    await _resume_with(sess, cross_repo.note(xr), orch)
    proj = xr.get("project") or "the project"
    ops_attention(tenant_id, fp=f"step_xrepo_answer:{es_id}",
                  title=f"Project step answered its own code question from a sibling repo (es{es_id})",
                  sample=(f"{ini.get('id')} es{es_id}: answered from {proj} "
                          f"({', '.join(e.get('file', '') for e in xr.get('evidence') or [])[:400]})"),
                  level="info")
    log.info("step_watch_planner_xrepo_answered", epic_spec=es_id, project=proj)
    return {"action": "planner_self_answered", "via": "cross_repo"}


async def _reask(tenant_id: str, ini: dict, es: dict, sess: dict, orch: Any, pk: str,
                 epic_id: int, rows: list, pend: dict, prior: dict, xr: dict) -> dict:
    from initiatives import cross_repo  # noqa: PLC0415
    es_id = int(es["id"])
    pre = f"reask:{es_id}:{pend.get('milestone_id') or ''}:"
    title = str(es.get("title") or "")
    if sum(1 for d in rows if str(d.get("key") or "").startswith(pre)) >= REASK_CAP:
        _record(epic_id, f"reask:{pk}", epic_spec=es_id, stopped=True)
        ops_attention(tenant_id, fp=f"step_reask:{es_id}",
                      title=f"Project step keeps re-asking an answered question (es{es_id})",
                      sample=f"{ini.get('id')} es{es_id}: {str(pend.get('question') or '')[:600]}",
                      level="error")
        await notice(tenant_id, ini,
                     f"⚠️ Step «{title}» keeps asking the question you already answered — "
                     "I did not ask you again; the Squad team has been alerted.",
                     f"⚠️ الخطوة «{title}» عم تعيد نفس السؤال يلي جاوبته — ما رح إسألك مرة "
                     "تانية، وبلّغت فريق Squad.")
        return {"action": "planner_reask_stopped"}
    _record(epic_id, f"reask:{pk}", epic_spec=es_id, question_id=prior.get("question_id"))
    ans = str(prior.get("answer") or "")
    txt = (f"[Squad note, not from the customer] This question was already asked (decision "
           f"#{prior.get('question_id')}) and answered: «{ans[:1500]}». Do not ask it again.\n"
           + (answer_text(ans) if answer_text(ans) != ans.strip() else
              "Continue with that answer.")
           + cross_repo.searched_line(xr, "en"))
    await _resume_with(sess, txt, orch)
    log.info("step_watch_planner_reask_answered", epic_spec=es_id)
    return {"action": "planner_reask_answered"}


# ── 1c. Squad decides a code-level planner question itself (2026-11-05) ────

# planner_park.handle_planner_answer's reply when the session stayed parked (DB error)
_UNRECORDED = "⚠️ I couldn't record your answer"


def decide_note(question: str, dec: dict) -> str:
    """The grounding note the parked planner resumes with when Squad settled its
    question itself (owner_clarity.brief_line, the same planner wording as a plan point
    Squad decided). PURE."""
    from initiatives import owner_clarity as oc  # noqa: PLC0415
    what = str(dec.get("answer") or dec.get("en") or "").strip()
    return ("[Squad note, not from the customer] Squad settled this question itself — it is "
            "a technical detail, not an owner question, so nobody was asked."
            + (f" Decision: {what}" if what else "")
            + oc.brief_line(oc.CODE, " ".join(str(question or "").split())[:600], [])
            + "\nPlan and build this step now. Where a detail is in no code, take the most "
              "conservative choice that matches the existing code and the approved plan, and "
              "state that assumption in the PR description. Do not ask this question again.")


def decide_lines(es: dict, question: str, dec: dict, *, phrase_call=None) -> tuple:
    """(en, ar) — the ONE plain line for the owner: the decision's own words when they pass
    owner_clarity.phrase_ok, else one owner_clarity rephrase, else its fixed line."""
    from initiatives import owner_clarity as oc  # noqa: PLC0415
    said = {"en": dec.get("en") or "", "ar": dec.get("ar") or ""}
    if not oc.phrase_ok(said):
        said = oc.phrase(oc.CODE, " ".join(str(question or "").split())[:600], [],
                         call=phrase_call)
    return oc.decision_lines(oc.CODE, str(es.get("title") or ""), None, said or None)


async def _squad_decides(tenant_id: str, ini: dict, es: dict, sess: dict, orch: Any, pk: str,
                         epic_id: int, pend: dict, question: str, dec: dict) -> dict:
    """Record the decision (once), resume the SAME session at the parked step with it,
    tell the owner in one line. {} = it did not resume (the caller sends the card)."""
    import asyncio  # noqa: PLC0415

    from initiatives import owner_clarity as oc  # noqa: PLC0415
    es_id = int(es["id"])
    try:
        from cost.context import project_scope  # noqa: PLC0415 — the line's LLM cost
        with project_scope(tenant_id=tenant_id, initiative_id=str(ini.get("id") or ""),
                           project_stage="execution", milestone_id=es.get("phase_id")):
            en, ar = await asyncio.to_thread(decide_lines, es, question, dec)
    except Exception as e:  # noqa: BLE001 — the fixed line
        log.info("step_watch_decide_line_fallback", error=str(e)[:160])
        en, ar = oc.decision_lines(oc.CODE, str(es.get("title") or ""))
    _record(epic_id, f"decided:{pk}", epic_spec=es_id, milestone_id=pend.get("milestone_id"),
            todo_idx=pend.get("todo_idx"), decision={k: str(dec.get(k) or "")[:600]
                                                     for k in ("en", "ar", "answer")},
            line_en=en, line_ar=ar)
    _record(epic_id, f"decidedms:{es_id}:{pend.get('milestone_id') or ''}", epic_spec=es_id)
    try:
        reply = await _resume_with(sess, decide_note(question, dec), orch)
        if str(reply or "").startswith(_UNRECORDED):
            raise RuntimeError("planner answer not recorded (session still parked)")
    except Exception as e:  # noqa: BLE001 — never a silent park: ask the owner instead
        _record(epic_id, f"decide_failed:{pk}", epic_spec=es_id, error=str(e)[:300])
        log.warning("step_watch_planner_decide_resume_failed", epic_spec=es_id,
                    error=str(e)[:300])
        return {}
    told = await oc.tell(tenant_id, ini, [{"line_en": en, "line_ar": ar}])
    ops_attention(tenant_id, fp=f"step_squad_decided:{es_id}",
                  title=f"Project step: Squad decided a code-level planner question (es{es_id})",
                  sample=(f"{ini.get('id')} es{es_id} todo {int(pend.get('todo_idx') or 0) + 1}: "
                          f"{str(dec.get('answer') or dec.get('en') or '')[:600]}"),
                  level="info")
    log.info("step_watch_planner_squad_decided", tenant_id=tenant_id, epic_spec=es_id,
             milestone_id=pend.get("milestone_id"), told=told)
    return {"action": "planner_squad_decided", "told": told}


# ── 1. planner park ─────────────────────────────────────────────────────

async def on_planner_park(tenant_id: str, ini: dict, es: dict, sess: dict,
                          orch: Any) -> dict:
    out: dict = {"action": "planner_wait"}
    try:
        pend = pending_question(sess)
        if not pend:
            return out
        epic_id, es_id = int(es["epic_id"]), int(es["id"])
        pk = park_key(es_id, pend)
        rows = _rows(epic_id)
        keys = {d.get("key") for d in rows}
        # b) the A answered -> resume the SAME session at the parked step
        for d in rows:
            if d.get("key") == f"answer:{pk}" and f"delivered:{pk}" not in keys:
                _record(epic_id, f"delivered:{pk}", epic_spec=es_id,
                        question_id=d.get("question_id"))
                await _resume_with(sess, answer_text(str(d.get("answer") or "")), orch)
                log.info("step_watch_planner_answer_delivered", epic_spec=es_id)
                return {"action": "planner_answered"}
        if keys & {f"asked:{pk}", f"self:{pk}", f"xself:{pk}", f"reask:{pk}"}:
            return out
        if f"decided:{pk}" in keys and f"decide_failed:{pk}" not in keys:
            return out
        # a) Squad can answer itself (an earlier step of this spec made the file)
        question = str(pend.get("question") or "")
        work = earlier_work(sess, str(pend.get("project_id") or ""), int(pend.get("todo_idx") or 0))
        note = self_answer_note(question, work, str(pend.get("project_name") or ""))
        mkey = f"selfms:{es_id}:{pend.get('milestone_id') or ''}"
        if note and mkey not in keys:
            _record(epic_id, f"self:{pk}", epic_spec=es_id,
                    files=named_files(question, work.get("files") or [])[:6])
            _record(epic_id, mkey, epic_spec=es_id)
            await _resume_with(sess, note, orch)
            ops_attention(tenant_id, fp=f"step_self_answer:{es_id}",
                          title=f"Project step self-answered a false planner question (es{es_id})",
                          sample=(f"{ini.get('id')} es{es_id} todo {int(pend.get('todo_idx') or 0) + 1}: "
                                  "the planner asked about a file an earlier step of the same spec "
                                  "changed; Squad answered with a grounding note and resumed."),
                          level="info")
            log.info("step_watch_planner_self_answered", epic_spec=es_id)
            return {"action": "planner_self_answered"}
        # a2) 2026-11-01: look in the project's OTHER repos before asking a person
        xr = await _cross_repo(tenant_id, ini, es, pend, pk, epic_id, rows)
        if xr.get("pending"):
            return out
        if xr.get("found"):
            return await _xrepo_answered(tenant_id, ini, es, sess, orch, pk, epic_id, xr)
        # a3) 2026-11-01: ONE card per step question — the planner re-asking the
        # same milestone after the A answered gets that answer back, not a new card
        prior = prior_answer(rows, es_id, pend)
        if prior:
            return await _reask(tenant_id, ini, es, sess, orch, pk, epic_id, rows, pend, prior, xr)
        # c) ask the A: a project question, one per step
        from initiatives import approvals, cross_repo  # noqa: PLC0415
        title = str(es.get("title") or "")
        q = question[:1800]
        q_en = (f"Step «{title}» needs your answer before it can continue: {q}"
                + cross_repo.searched_line(xr, "en"))
        q_ar = (f"الخطوة «{title}» بحاجة جوابك قبل ما تكمّل: {q}"
                + cross_repo.searched_line(xr, "ar"))
        extra = {"planner_park": {"key": pk, "epic_id": epic_id, "epic_spec": es_id,
                                  "session_id": sess.get("id"),
                                  "milestone_id": pend.get("milestone_id"),
                                  "todo_idx": pend.get("todo_idx")}}
        # 2026-11-03 (owner, card #442): plain words + concrete option buttons
        from initiatives import plain_question  # noqa: PLC0415
        pq = await plain_question.rewrite(
            tenant_id, ini, es, raw=(f"The step's builder asks, before it can continue:\n{q}"
                                     + cross_repo.searched_line(xr, "en")),
            source="step_question", topic=q)
        # 2026-11-05: rewrite() may say Squad settles it itself ({decide, snap}) — decide,
        # resume, one line; an empty decide / a repeat / a failed resume → the card below
        dec = plain_question.decision(pq) if decide_enabled(tenant_id) else {}
        if dec and f"decidedms:{es_id}:{pend.get('milestone_id') or ''}" not in keys \
                and f"decide_failed:{pk}" not in keys:
            done = await _squad_decides(tenant_id, ini, es, sess, orch, pk, epic_id, pend,
                                        question, dec)
            if done:
                return done
        c = plain_question.card(pq, q_en, q_ar)
        q_en, q_ar = c["en"], c["ar"]
        extra.update(c["snap"])
        did = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=q_en, question_ar=q_ar,
            asked_by="squad", subject_kind="epic_spec", subject_key=str(es_id),
            snapshot_extra=extra)
        _record(epic_id, f"asked:{pk}", epic_spec=es_id, decision_id=did)
        log.info("step_watch_planner_asked", epic_spec=es_id, decision_id=did)
        return {"action": "planner_asked", "decision_id": did}
    except Exception as e:  # noqa: BLE001
        log.warning("step_watch_planner_failed", error=str(e)[:300])
        return {"action": "error"}


def planner_answer(tenant_id: str, initiative_id: str, question: dict, answer: str) -> dict:
    """execution.on_answer hook: the A answered a step's planner question ->
    record it; the next tick resumes the parked session with it. {} = not ours."""
    try:
        from initiatives import store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        pp = snap.get("planner_park") if isinstance(snap, dict) else None
        if not isinstance(pp, dict) or not pp.get("key"):
            return {}
        epic_id = int(pp.get("epic_id") or 0)
        key = f"answer:{pp['key']}"
        if epic_id and not _has(epic_id, key):
            _record(epic_id, key, epic_spec=pp.get("epic_spec"),
                    question_id=question.get("id"), answer=str(answer or "")[:4000])
        return {"planner_answer_epic_spec": pp.get("epic_spec")}
    except Exception as e:  # noqa: BLE001
        log.warning("step_watch_planner_answer_failed", error=str(e)[:200])
        return {}


# ── 2. stall ────────────────────────────────────────────────────────────

_SQL_PROGRESS = """
SELECT GREATEST(
    (SELECT updated_at FROM specs WHERE id = %(spec)s),
    (SELECT updated_at FROM v2_sessions WHERE id = %(sid)s),
    (SELECT MAX(GREATEST(m.updated_at, COALESCE(m.heartbeat_at, m.updated_at)))
       FROM milestones m JOIN todos t ON t.id = m.todo_id WHERE t.spec_id = %(spec)s),
    (SELECT MAX(GREATEST(j.updated_at, COALESCE(j.heartbeat_at, j.updated_at)))
       FROM jobs j WHERE j.queue = 'agent' AND j.payload->>'sid' = %(sid)s),
    -- live work that writes none of the rows above (2026-10-31, es84):
    -- the spec's own LLM calls, and the finalize lock a live finalizer
    -- bumps every 30s (push / CodeBuild preflight / PR can take many minutes)
    (SELECT MAX(c.ts) FROM costs c WHERE c.spec_id = %(spec)s),
    (SELECT CASE WHEN s.data->>'finalize_started_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                 THEN (s.data->>'finalize_started_at')::timestamptz END
       FROM v2_sessions s WHERE s.id = %(sid)s
        AND COALESCE(s.data->>'finalize_in_progress', '') <> '')
) AS last_ts,
EXISTS (SELECT 1 FROM jobs j WHERE j.queue = 'agent' AND j.payload->>'sid' = %(sid)s
        AND (j.status = 'queued'
             OR (j.status = 'leased' AND j.lease_expires_at > NOW()))) AS live_job
"""


async def check_stall(tenant_id: str, ini: dict, es: dict, sess: Optional[dict],
                      spec_id: str, orch: Any, *, now: Optional[datetime] = None) -> dict:
    out: dict = {"action": "wait"}
    if not spec_id:
        return out
    try:
        import db  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        from v2.states import SPEC_TERMINAL  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not spec or (spec.get("state") or "") in SPEC_TERMINAL:
            return out
        sid = str((sess or {}).get("id") or spec.get("session_id") or "")
        row = db.fetch_one(_SQL_PROGRESS, {"spec": spec_id, "sid": sid}) or {}
        now = now or datetime.now(timezone.utc)
        last = row.get("last_ts")
        age = _age_min(last, now)
        epic_id, es_id = int(es["epic_id"]), int(es["id"])
        rows = _rows(epic_id)
        attempts = sum(1 for d in rows if str(d.get("key", "")).startswith(f"stall_resume:{spec_id}:"))
        escalated = any(d.get("key") == f"stall_escalate:{spec_id}:{attempts}" for d in rows)
        state = str((sess or {}).get("state") or "")
        act = stall_decision(sess_state=state, age_min=age, live_job=bool(row.get("live_job")),
                             attempts=attempts, escalated=escalated, limit=stall_minutes())
        if act == "none":
            return out
        title = str(es.get("title") or "")
        since = last.strftime("%H:%M") if isinstance(last, datetime) else ""
        detail = (f"{ini.get('id')} es{es_id} {spec_id} session {sid[:12]} state={state or 'gone'} "
                  f"no progress for {int(age)} min (since {since} UTC)")
        if act == "resume":
            from job_queue.durable_hooks import _v2_data  # noqa: PLC0415
            from v2.orchestration.spec_pipeline_v2 import _safe_kickoff_task  # noqa: PLC0415
            v2 = _v2_data(sess or {})
            idx = v2.get("todo_idx")
            if not isinstance(idx, int):
                idx = len([t for t in v2.get("completed_todos") or []
                           if isinstance(t, dict) and t.get("ok")])
            _record(epic_id, f"stall_resume:{spec_id}:{attempts + 1}", epic_spec=es_id,
                    todo_idx=idx, age_min=int(age))
            _safe_kickoff_task(session=sess, spec=spec, idx=idx, feedback="",
                               wa_send=_Orch(orch).wa_send, sid=sid, label="step_watch_resume")
            ops_attention(tenant_id, fp=f"step_stall:{spec_id}",
                          title=f"Project step stalled, auto-resumed (es{es_id})",
                          sample=detail + f"; resumed todo {idx + 1}")
            await notice(tenant_id, ini,
                         f"⚠️ Step «{title}» made no progress since {since} UTC — "
                         "I restarted it automatically. Nothing needed from you.",
                         f"⚠️ الخطوة «{title}» ما تقدّمت من {since} — "
                         "رجّعت شغّلتها تلقائياً، ما في شي مطلوب منك.")
            log.warning("step_watch_stall_resumed", epic_spec=es_id, spec_id=spec_id,
                        age_min=int(age), todo_idx=idx)
            return {"action": "stall_resumed", "todo_idx": idx}
        _record(epic_id, f"stall_escalate:{spec_id}:{attempts}", epic_spec=es_id, age_min=int(age))
        ops_attention(tenant_id, fp=f"step_stall:{spec_id}",
                      title=f"Project step STILL stalled, needs ops (es{es_id})",
                      sample=detail + f"; {attempts} automatic resume(s) already used", level="error")
        await notice(tenant_id, ini,
                     f"⚠️ Step «{title}» is stuck again (no progress since {since} UTC) — "
                     "the Squad team has been alerted and is on it.",
                     f"⚠️ الخطوة «{title}» علقت مرة تانية (ما في تقدّم من {since}) — "
                     "بلّغت فريق Squad وعم يتابعوها.")
        log.error("step_watch_stall_escalated", epic_spec=es_id, spec_id=spec_id, age_min=int(age))
        return {"action": "stall_escalated"}
    except Exception as e:  # noqa: BLE001
        log.warning("step_watch_stall_failed", error=str(e)[:300])
        return out
