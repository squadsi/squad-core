"""initiatives/self_close.py — Squad closes ITS OWN false alarm by itself (2026-11-02,
owner: card #421 «step bounds violated» → Squad's own re-check PASSED, yet the card
waited for his ✅).

The rule:
  * ONLY a card Squad raised as an ALERT from one of its OWN checks on a step —
      bounds_hold      step bounds (initiatives/step_bounds.py: missing endpoint, foreign
                       repo, other step's work …)
      constraint_hold  the decisions check on the step's PR (initiatives/constraints.py)
      reuse            the migration / new-table pre-check of a held step
                       (initiatives/reuse.precheck)
    — and ONLY when Squad re-runs THE SAME check and it PASSES now;
  * NEVER a real owner decision: goal done (+ its hygiene — dead code / zombie PRs live on
    the goal-done card, which only the owner closes; initiatives/done_refresh re-writes
    that card in place), plan / brief / charter approval, check-in, clarification or
    planner questions, merge, budget, step skip / retry choices (infra_retry,
    dependants_hold), architecture / assumption / stale-decision questions, a card the
    owner already pressed or answered. Route-truth violations are PR checks, not owner
    cards — nothing to close.

How — rollback-safe, NO migration: the decision_log row stays 'proposed'. The DB guard
(alembic 105 sq_decision_guard) still refuses the service ('system') any status change
of an owner question, and is not touched. The close is recorded in the row's existing
JSON (raci_snapshot.self_closed = {actor: system, reason: recheck_passed, check,
evidence, at, audit_id}) + one audit_log row 'decision.self_closed'. Every read that asks
"is this decision still open?" (gate_guard, the question queue, step questions,
escalation timers, thread counts, card delivery / clicks, Ops / portal) goes through
open_sql() / is_open() / as_seen(), so a self-closed alert holds nothing. Older code
(a rollback) ignores the JSON key: the row reads as open again and the step waits for
the owner as before (fail closed) — nothing breaks, nothing to downgrade.

On close: every copy of the card is edited in place (shared card layout) to «✅ سكّرتها
لحالي — التنبيه كان غلط» + one line why; the step goes on exactly as after the owner's ✅
continue (bounds / constraints: blocked → pr_open, merge watch completes it; pre-check:
the next dispatch runs the check again and passes); the next queued question is shown;
ONE short line to the project's A in the project thread (step_watch.notice — the
attention pointer keeps its ≤ 1 / 10 min rate limit).

When: the worker cron (job_queue/brain_sweeps, every 10 min) re-checks every open alert
card at most every SQ_SELF_CLOSE_RECHECK_S (default 1800 s); ops can run sweep() once.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EVERY_ENV = "SQ_SELF_CLOSE_RECHECK_S"
KEY = "self_closed"
STAMP = "self_check"
REASON = "recheck_passed"
ACTOR = "system"
AUDIT_ACTION = "decision.self_closed"
CLOSED_BY = "squad:self_close"     # presentation only (as_seen) — never written to decided_by

# Squad's check-based alerts on a step → the check Squad re-runs
ALERTS = {"bounds_hold": "step_bounds", "constraint_hold": "constraints", "reuse": "precheck"}
# snapshot keys that make a step card a REAL owner decision — never self-closed
OWNER_KEYS = ("planner_park", "infra_retry", "dependants_hold", "assumption", "stale_check",
              "arch", "already_decided", "clarify", "clarification", "gate_msg", "plan_msg",
              "checkin", "merge", "budget")

TITLE = ("Closed it myself — the alert was wrong", "سكّرتها لحالي — التنبيه كان غلط")


def open_sql(alias: str = "") -> str:
    """SQL: the row is NOT a self-closed alert (NULL snapshot → open). Pair it with
    status = 'proposed' wherever "still open" is asked."""
    a = f"{alias}." if alias else ""
    return f"NOT COALESCE({a}raci_snapshot ? '{KEY}', false)"


def _snap(dec: Any) -> dict:
    s = (dec or {}).get("raci_snapshot") if isinstance(dec, dict) else None
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError as e:
            log.debug("self_close_snapshot_unreadable", error=str(e)[:120])
            s = {}
    return s if isinstance(s, dict) else {}


def is_self_closed(dec: Any) -> bool:
    return isinstance(_snap(dec).get(KEY), dict)


def is_open(dec: Any) -> bool:
    """status 'proposed' and not closed by Squad's own passing re-check."""
    return bool(dec) and dec.get("status") == "proposed" and not is_self_closed(dec)


def as_seen(rows: Any) -> Any:
    """Display rows (timeline / portal / decision log): a self-closed alert reads as
    closed (status 'superseded', why in outcome). Presentation only — the row in the DB
    is unchanged. Mutates and returns rows."""
    for r in rows or []:
        if isinstance(r, dict) and r.get("status") == "proposed" and is_self_closed(r):
            sc = _snap(r)[KEY]
            r["status"] = "superseded"
            r["self_closed"] = True
            r["outcome"] = r.get("outcome") or f"self-closed by Squad: {sc.get('reason') or REASON}"
            if "decided_at" in r and not r.get("decided_at"):
                r["decided_at"] = sc.get("at")
            if "decided_by" in r and not r.get("decided_by"):
                r["decided_by"] = CLOSED_BY
    return rows


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("self_close_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def recheck_every_s() -> int:
    try:
        return max(60, int(os.getenv(EVERY_ENV, "1800") or 1800))
    except ValueError:
        log.warning("self_close_env_invalid", name=EVERY_ENV)
        return 1800


# ── PURE: may Squad close this card itself? ─────────────────────────────

def qualifies(dec: Optional[dict], actions: Optional[list] = None) -> tuple:
    """(check, '') — a Squad alert Squad may close after its re-check passes;
    ('', why) — not one (a real owner decision, answered, …). PURE."""
    if not dec:
        return "", "no decision"
    if dec.get("status") != "proposed":
        return "", f"not open ({dec.get('status')})"
    snap = _snap(dec)
    if is_self_closed(dec):
        return "", "already self-closed"
    if dec.get("decision_type") != "open_question":
        return "", f"owner decision ({dec.get('decision_type')})"
    if not str(dec.get("source") or "").startswith("question:squad"):
        return "", "not raised by Squad"
    if dec.get("subject_kind") != "epic_spec" or not str(dec.get("subject_key") or "").isdigit():
        return "", "not a step alert"
    if dec.get("decided_by") or dec.get("decided_at"):
        return "", "answered"
    owner = [k for k in OWNER_KEYS if snap.get(k)]
    if owner:
        return "", f"owner decision ({owner[0]})"
    alerts = [k for k in ALERTS if snap.get(k)]
    if len(alerts) != 1 or not isinstance(snap.get(alerts[0]), dict):
        return "", "not a check alert" if not alerts else "more than one alert on the card"
    k = alerts[0]
    hold = snap[k]
    if k == "bounds_hold" and hold.get("finalize_sid"):
        return "", "held PR of a running step"
    if k == "reuse" and str(hold.get("epic_spec") or "") != str(dec.get("subject_key")):
        return "", "plan-stage choice"
    if any((a or {}).get("state") == "used" for a in actions or []):
        return "", "owner pressed a button"
    return ALERTS[k], ""


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _pr_ref(u: str) -> str:
    m = re.search(r"github\.com/[^/]+/([^/]+)/pull/(\d+)", u or "")
    return f"{m.group(1)}#{m.group(2)}" if m else ""


def why_line(check: str, ev: dict, lang: str) -> str:
    """The ONE line under the closed card. PURE."""
    prs = ", ".join(r for r in (_pr_ref(u) for u in ev.get("prs") or []) if r)
    files = ", ".join(str(f).rsplit("/", 1)[-1] for f in (ev.get("files") or [])[:2])
    if check == "step_bounds":
        tail = _t(f" — changed: {files}", f" — التعديل بـ: {files}", lang) if files else ""
        return _t(f"I re-ran the same bounds check on the PR ({prs or 'the PR'}) and it passes{tail}.",
                  f"رجعت عملت نفس فحص الحدود على الـPR ({prs or 'الـPR'}) وطلع سليم{tail}.", lang)
    if check == "constraints":
        return _t(f"I re-ran the decisions check on the PR ({prs or 'the PR'}) — nothing breaks them.",
                  f"رجعت فحصت الـPR ({prs or 'الـPR'}) مقابل القرارات — ما في شي مخالف.", lang)
    if ev.get("ui_only"):
        return _t("I re-checked: this step only touches the UI — no new table or migration.",
                  "رجعت فحصت: هالخطوة بس واجهة — لا جدول جديد ولا مايغريشن.", lang)
    return _t("I re-checked: the step no longer creates a table that already exists.",
              "رجعت فحصت: الخطوة ما عاد بتعمل جدول موجود أصلاً.", lang)


def closed_card(check: str, ev: dict, *, lang: str, project: str = "",
                goal: Optional[int] = None, step: str = "") -> tuple:
    """(body, why) — the card re-written in place in the shared layout: ✅ title +
    project · goal · step; the why line is the closed card's outcome line. PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    ar = (lang or "en").startswith("ar")
    body = cl.compose(cl.Layout(emoji="✅", title=TITLE[1 if ar else 0], lang=lang,
                                project=project, goal=goal, step=step))
    return body, why_line(check, ev, lang)


def thread_line(did: int, step: str, lang: str) -> str:
    """ONE short line for the project thread. PURE."""
    s = (step or "")[:70]
    return _t(f"✅ Closed alert #{did} myself — re-checked «{s}», the alert was wrong; the step "
              "goes on.",
              f"✅ سكّرت التنبيه #{did} لحالي — رجعت فحصت «{s}» وطلع التنبيه غلط، والخطوة مكمّلة.",
              lang)


# ── the re-checks (Squad's OWN checks — the PR diff via constraints.pr_changes) ──

def _db():
    import db  # noqa: PLC0415
    return db


def _strip_fix(brief: str) -> str:
    return re.split(r"\n\nFIX REQUIRED — ", brief or "", maxsplit=1)[0]


async def _recheck_bounds(tenant_id: str, dec: dict, fetch=None) -> dict:
    from initiatives import step_bounds_recheck as sbr  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    r = await sbr.recheck(tenant_id, int(dec["id"]), fetch=fetch, send=False)
    hold = (_snap(store.get_decision(tenant_id, int(dec["id"])) or {}).get("bounds_hold") or {})
    rc = hold.get("recheck") or {}
    return {"verdict": r.get("verdict") or "skipped", "why": r.get("why") or "",
            "prs": list(hold.get("prs") or []), "files": list(rc.get("files") or []),
            "before": [str(v.get("en") or "")[:160] for v in hold.get("violations") or []][:3],
            "after": r.get("violations") or []}


async def _recheck_constraints(tenant_id: str, dec: dict, fetch=None) -> dict:
    from initiatives import constraints, plan_store  # noqa: PLC0415
    hold = _snap(dec).get("constraint_hold") or {}
    es = plan_store.epic_spec(tenant_id, int(dec["subject_key"])) or {}
    if not es:
        return {"verdict": "skipped", "why": "step gone"}
    iid = es.get("initiative_id") or dec.get("initiative_id") or ""
    me = {**es, "pr_urls": list(es.get("pr_urls") or hold.get("prs") or [])}
    res = await asyncio.to_thread(constraints.check_step, tenant_id, iid, me, fetch=fetch)
    ev = {"prs": me["pr_urls"], "before": [str(v.get("label") or v.get("id") or "")[:160]
                                           for v in hold.get("violations") or []][:3]}
    if res.get("unverified") or not res.get("checked"):
        return {**ev, "verdict": "unverified"}
    if res.get("violations"):
        return {**ev, "verdict": "fail", "after": [str(v.get("id")) for v in res["violations"]][:5]}
    plan_store.event(es["epic_id"], constraints.EVENT, {
        "epic_spec": int(es["id"]), "prs": sorted(me["pr_urls"]), "violations": [],
        "unverified": [], "recheck": int(dec["id"])})
    _db().execute("UPDATE epic_specs SET status = 'pr_open', brief = %s, updated_at = now() "
                  "WHERE id = %s AND status = 'blocked'",
                  (_strip_fix(es.get("brief") or ""), int(es["id"])))
    return {**ev, "verdict": "pass"}


async def _recheck_precheck(tenant_id: str, dec: dict, fetch=None) -> dict:
    from initiatives import entities as ent  # noqa: PLC0415
    from initiatives import plan_store, step_bounds  # noqa: PLC0415
    hold = _snap(dec).get("reuse") or {}
    es = plan_store.epic_spec(tenant_id, int(dec["subject_key"])) or {}
    if not es:
        return {"verdict": "skipped", "why": "step gone"}
    if es.get("status") not in ("planned", "blocked"):
        return {"verdict": "skipped", "why": f"step {es.get('status')}"}
    iid = es.get("initiative_id") or dec.get("initiative_id") or ""
    ev = {"noun": hold.get("noun"), "before": [str(hold.get("reason") or "")[:160]]}
    b = (await asyncio.to_thread(step_bounds.recorded_bounds, [es])).get(int(es["id"]))
    if step_bounds.ui_only(es, b):
        return {**ev, "verdict": "pass", "ui_only": True}
    ents = await asyncio.to_thread(ent.load, tenant_id, iid)
    ru = await asyncio.to_thread(ent.reuse_for, tenant_id, iid)
    chk = ent.migration_check(es, ents, ru)
    if chk.get("hold"):
        return {**ev, "verdict": "fail", "after": [str(chk.get("reason") or "")[:160]]}
    return {**ev, "verdict": "pass"}


RECHECKS = {"step_bounds": _recheck_bounds, "constraints": _recheck_constraints,
            "precheck": _recheck_precheck}


# ── the close ────────────────────────────────────────────────────────────

_CLOSE_SQL = (
    "UPDATE decision_log SET raci_snapshot = (COALESCE(raci_snapshot, '{}'::jsonb) - 'queued') "
    "|| jsonb_build_object('" + KEY + "', %s::jsonb), "
    # 2026-11-03: the row reads resolved everywhere (outcome), not only through as_seen()
    "outcome = COALESCE(NULLIF(outcome, ''), 'false alarm — closed by Squad (its re-check "
    "passed)'), updated_at = now() "
    "WHERE id = %s AND tenant_id = %s AND status = 'proposed' AND decided_by IS NULL "
    "AND " + open_sql() + " RETURNING id, initiative_id"
)


async def _close_cards(tenant_id: str, did: int, check: str, ev: dict, es: dict) -> int:
    """Every copy of the card, every channel, re-written in place: closed, no buttons."""
    from chat import actions, repo  # noqa: PLC0415
    from initiatives import step_bounds_recheck as sbr  # noqa: PLC0415
    proj, goal = sbr.card_ctx(tenant_id, es)
    fresh = []
    for a in repo.for_decision(tenant_id, did):
        repo.supersede(a["id"])
        a2 = dict(repo.get_action(a["id"]) or a)
        subj = dict(a2.get("subject_json") or {})
        body, why = closed_card(check, ev, lang=subj.get("lang") or "en", project=proj,
                                goal=goal, step=str(es.get("title") or ""))
        subj.update(body=body, closed_why=why)
        a2["subject_json"] = subj
        try:
            repo._exec("UPDATE ui_actions SET subject_json = %s::jsonb, updated_at = now() "
                       "WHERE id = %s", (json.dumps(subj, ensure_ascii=False), a["id"]))
        except Exception as e:  # noqa: BLE001 — the copies below are what the owner sees
            log.warning("self_close_card_store_failed", action=a.get("id"), error=str(e)[:160])
        fresh.append(a2)
    if not fresh:
        return 0
    return await actions.update_copies(
        tenant_id, fresh, outcome=lambda a: (a.get("subject_json") or {}).get("closed_why") or "")


async def close(tenant_id: str, dec: dict, check: str, ev: dict, *, send: bool = True) -> dict:
    """Record the self-close (JSON + audit), close the cards, let the step go on, tell the
    project thread once. {closed, decision_id, audit_id, copies, told}."""
    from initiatives import plan_store, store  # noqa: PLC0415
    did = int(dec["id"])
    es = plan_store.epic_spec(tenant_id, int(dec.get("subject_key") or 0)) or {}
    evidence = {k: ev.get(k) for k in ("prs", "files", "before", "noun", "ui_only") if ev.get(k)}
    payload = {"actor": ACTOR, "reason": REASON, "check": check, "evidence": evidence,
               "epic_spec": int(es.get("id") or dec.get("subject_key") or 0),
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    row = _db().fetch_one(_CLOSE_SQL, (json.dumps(payload, ensure_ascii=False), did, tenant_id))
    if not row:
        return {"closed": False, "decision_id": did, "why": "answered or closed meanwhile"}
    iid = row.get("initiative_id") or dec.get("initiative_id") or ""
    from security import audit  # noqa: PLC0415
    aid = audit.record(AUDIT_ACTION, tenant_id=tenant_id, actor=ACTOR, actor_name="squad",
                       target=str(did), project_id=iid, channel="system",
                       details={"reason": REASON, "check": check, "evidence": evidence,
                                "epic_spec": payload["epic_spec"],
                                "decision_type": dec.get("decision_type"),
                                "title": str(dec.get("title") or "")[:200]})
    if aid:
        store.update_snapshot(tenant_id, did, {KEY: {**payload, "audit_id": aid}})
    out = {"closed": True, "decision_id": did, "audit_id": aid, "check": check,
           "copies": 0, "told": 0}
    try:
        from initiatives import escalation  # noqa: PLC0415
        escalation.cancel_for_decision(tenant_id, did, reason=f"self-closed: {REASON}")
    except Exception as e:  # noqa: BLE001
        log.warning("self_close_escalation_cancel_failed", decision_id=did, error=str(e)[:160])
    if send:
        out["copies"] = await _close_cards(tenant_id, did, check, ev, es)
        ini = store.get(tenant_id, iid) or {}
        if ini:
            from initiatives import step_watch  # noqa: PLC0415
            step = str(es.get("title") or "")
            out["told"] = await step_watch.notice(tenant_id, ini, thread_line(did, step, "en"),
                                                  thread_line(did, step, "ar"))
            try:
                from initiatives import question_queue  # noqa: PLC0415
                await question_queue.advance(tenant_id, iid)
            except Exception as e:  # noqa: BLE001 — the tick advances it later
                log.warning("self_close_queue_advance_failed", decision_id=did, error=str(e)[:160])
    if iid:
        from initiatives import merge_sync  # noqa: PLC0415
        merge_sync.kick(tenant_id, iid, why=f"selfclose:{did}")
    log.info("project_alert_self_closed", tenant_id=tenant_id, initiative_id=iid,
             decision_id=did, check=check, epic_spec=payload["epic_spec"], audit_id=aid,
             copies=out["copies"], told=out["told"])
    return out


# 2026-11-03 (Alex 11:16, decision 446): a step card closed in place as a FALSE ALARM
# (bounds_modify.close_cards) also resolves its decision row, so nothing reads as «awaiting
# answer». The status column stays 'proposed' — the owner-decision DB guard (alembic 105) never
# lets the service change an owner question's status, and code-only is the rule — the row is
# resolved the same way as every self-close: raci_snapshot.self_closed (is_open() → False,
# as_seen() → 'superseded') + outcome «false alarm …» + audit 'decision.self_closed'.
FALSE_ALARM_REASON = "false_alarm"
FALSE_ALARM_OUTCOME = "false alarm — the step is done (closed by Squad)"
_RESOLVE_SQL = (
    "UPDATE decision_log SET raci_snapshot = (COALESCE(raci_snapshot, '{}'::jsonb) - 'queued') "
    "|| CASE WHEN COALESCE(raci_snapshot ? '" + KEY + "', false) THEN '{}'::jsonb "
    "ELSE jsonb_build_object('" + KEY + "', %s::jsonb) END, "
    "outcome = COALESCE(NULLIF(outcome, ''), %s), updated_at = now() "
    "WHERE id = %s AND tenant_id = %s AND status = 'proposed' AND decided_by IS NULL "
    "AND COALESCE(outcome, '') = '' RETURNING id, initiative_id"
)


def resolve_false_alarm(tenant_id: str, dids: list, *, why: str = "", epic_spec: int = 0) -> list:
    """Resolve the decision rows of cards closed as a false alarm. Returns the ids resolved
    now (already-resolved / answered rows are left alone). Never raises."""
    done: list = []
    if not enabled(tenant_id):
        return done
    from security.secret_redactor import redact_text  # noqa: PLC0415 — decision_log text columns
    why = redact_text(str(why or ""))[:300]
    for did in dids or []:
        try:
            payload = {"actor": ACTOR, "reason": FALSE_ALARM_REASON, "check": "step_bounds",
                       "why": why, "epic_spec": int(epic_spec or 0),
                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            row = _db().fetch_one(_RESOLVE_SQL, (json.dumps(payload, ensure_ascii=False),
                                                 redact_text(FALSE_ALARM_OUTCOME), int(did),
                                                 tenant_id))
            if not row:
                continue
            from security import audit  # noqa: PLC0415
            audit.record(AUDIT_ACTION, tenant_id=tenant_id, actor=ACTOR, actor_name="squad",
                         target=str(did), project_id=row.get("initiative_id") or "",
                         channel="system", details={"reason": FALSE_ALARM_REASON,
                                                    "why": str(why or "")[:300],
                                                    "epic_spec": int(epic_spec or 0)})
            try:
                from initiatives import escalation  # noqa: PLC0415
                escalation.cancel_for_decision(tenant_id, int(did), reason="false alarm")
            except Exception as e:  # noqa: BLE001
                log.debug("self_close_fa_escalation_failed", error=str(e)[:120])
            done.append(int(did))
        except Exception as e:  # noqa: BLE001
            log.warning("self_close_false_alarm_resolve_failed", decision_id=did,
                        error=str(e)[:200])
    if done:
        log.info("project_false_alarm_rows_resolved", tenant_id=tenant_id, decisions=done)
    return done


async def recheck_and_close(tenant_id: str, decision_id: int, *, fetch=None,
                            send: bool = True) -> dict:
    """Squad re-runs the check behind ONE open alert card; PASS → close(). Never raises.
    {decision_id, verdict: pass|fail|unverified|skipped|error, closed?, why?}."""
    did = int(decision_id)
    out: dict = {"decision_id": did, "verdict": "skipped"}
    try:
        from chat import repo  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        dec = store.get_decision(tenant_id, did) or {}
        check, why = qualifies(dec, repo.for_decision(tenant_id, did) if dec else [])
        if not check:
            out["why"] = why
            return out
        if not enabled(tenant_id):
            out["why"] = "flag off"
            return out
        out["check"] = check
        store.update_snapshot(tenant_id, did, {STAMP: {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "n": int((_snap(dec).get(STAMP) or {}).get("n") or 0) + 1}})
        ev = await RECHECKS[check](tenant_id, dec, fetch)
        out["verdict"] = ev.get("verdict") or "skipped"
        if out["verdict"] != "pass":
            out.update({k: ev[k] for k in ("why", "after") if ev.get(k)})
            log.info("project_alert_recheck", tenant_id=tenant_id, decision_id=did, check=check,
                     verdict=out["verdict"])
            return out
        out.update(await close(tenant_id, dec, check, ev, send=send))
    except Exception as e:  # noqa: BLE001 — one card never breaks the sweep
        log.warning("self_close_failed", decision_id=did, error=str(e)[:300])
        out.update(verdict="error", why=str(e)[:200])
    return out


_CANDIDATES_SQL = (
    "SELECT id, tenant_id, initiative_id, created_at, raci_snapshot FROM decision_log "
    "WHERE status = 'proposed' AND decision_type = 'open_question' AND subject_kind = 'epic_spec' "
    "AND source LIKE 'question:squad%%' AND decided_by IS NULL "
    "AND raci_snapshot ?| array['bounds_hold', 'constraint_hold', 'reuse'] AND " + open_sql()
)


def _due(row: dict, now: datetime, every_s: int) -> bool:
    at = (_snap(row).get(STAMP) or {}).get("at")
    if at:
        try:
            return now - datetime.fromisoformat(str(at)) >= timedelta(seconds=every_s)
        except ValueError as e:
            log.debug("self_close_stamp_unreadable", error=str(e)[:120])
            return True
    c = row.get("created_at")
    if isinstance(c, datetime):
        c = c if c.tzinfo else c.replace(tzinfo=timezone.utc)
        return now - c >= timedelta(seconds=min(every_s, 600))
    return True


async def sweep(ctx=None, *, tenant_id: str = "", force: bool = False, send: bool = True,
                limit: int = 8, fetch=None) -> dict:
    """Worker cron (every 10 min): re-check the open Squad alert cards that are due.
    force (ops, after a deploy) = every open one now. {checked, closed, results}."""
    if ctx is not None:
        from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
        if not try_acquire_cron_lock("self_close_sweep", ttl_seconds=540):
            return {"skipped": "leader_lock"}
    sql, params = _CANDIDATES_SQL, []
    if tenant_id:
        sql += " AND tenant_id = %s"
        params.append(tenant_id)
    try:
        rows = await asyncio.to_thread(_db().fetch_all, sql + " ORDER BY id", tuple(params))
    except Exception as e:  # noqa: BLE001
        log.warning("self_close_sweep_read_failed", error=str(e)[:200])
        return {"checked": 0, "closed": 0, "results": [], "error": str(e)[:200]}
    now, every = datetime.now(timezone.utc), recheck_every_s()
    results = []
    for r in rows or []:
        if len(results) >= limit:
            break
        if not force and not _due(r, now, every):
            continue
        if not enabled(r["tenant_id"]):
            continue
        results.append(await recheck_and_close(r["tenant_id"], int(r["id"]), fetch=fetch,
                                               send=send))
    closed = sum(1 for x in results if x.get("closed"))
    if results:
        log.info("project_alert_self_close_sweep", checked=len(results), closed=closed)
    return {"checked": len(results), "closed": closed, "results": results}
