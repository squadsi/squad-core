"""Merge-time contract guard (contract-engine P5.2 + P5.3 merge side).

GitHub Free cannot REQUIRE our check on private repos, so a RED PR can be
merged. When that happens we say so immediately, in the request's own thread:

  * a PR whose LATEST contract verdict is RED
    (proven drift) was merged → the requester gets the explanation + the
    suggested follow-up (tech_support gets plain words, no jargon); the
    tenant's technical approvers (owner / super_admin) get the technical text
    as a DM. GREY ("Couldn't verify") never alerts.
  * a consumer PR merged while the producer PR that
    introduces its endpoint is still open → "endpoint not live yet".

Rides the merged_final_state webhook path (one post per event: when the merge
also completes the request, the alert is folded into the same message —
never two posts). Dedup: the merged_final_state claim (per PR event) plus
v2_sessions.data.contract_merge_alerts (per PR, under a row lock). Every merge
of a Squad PR also leaves a stage='merge' receipt; a merged GitHub revert
PR (revert-<N>-...) leaves a stage='revert' receipt.
Never raises.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextvars import ContextVar
from typing import Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger

_log = get_logger("squadcode.contracts.merge_guard")

RED_TECH = {
    "en": "⛔ {pr} was merged with a RED contract check (a proven mismatch):\n{lines}\n"
          "If it stays like this: {impact}.\nNext step: {todo}. Reply here and I'll prepare the fix.",
    "ar": "⛔ انعمل merge لـ {pr} وفحص العقود عليه أحمر (مشكلة مثبتة):\n{lines}\n"
          "إذا ضل هيك: {impact}.\nالخطوة الجاية: {todo}. ردّ هون وبجهّزلك الإصلاح.",
}
RED_PLAIN = {
    "en": "⚠️ A change was published while one part of it still doesn't fit the rest of the system "
          "({label}). That part may not work until it's fixed. {team}",
    "ar": "⚠️ انتشر تعديل فيه جزء لسا مش متوافق مع باقي النظام. ممكن هالجزء ما يشتغل صح "
          "لحتى ينصلح. {team}",
}
ORDER_TECH = {
    "en": "⚠️ {cons} was merged before {prod}: it calls {endpoint}, which only {prod} adds — that "
          "endpoint is not live yet. Merge {prod} as soon as possible (or revert {cons}).",
    "ar": "⚠️ انعمل merge لـ {cons} قبل {prod}: هو بينادي {endpoint}، وهاد الـ endpoint لسا مش شغّال "
          "لحتى ينعمل merge لـ {prod}. اعمل merge لـ {prod} بأسرع وقت (أو رجّع {cons}).",
}
ORDER_PLAIN = {
    "en": "⚠️ One part of this change went live before the part it depends on, so the feature may not "
          "work until the other part is published. {team}",
    "ar": "⚠️ انتشر جزء من التعديل قبل الجزء يلي بيعتمد عليه، فممكن الميزة ما تشتغل لحتى ينتشر "
          "الجزء التاني. {team}",
}
TEAM_TOLD = {"en": "Your technical team has the details.", "ar": "وصلت التفاصيل لفريقكم التقني."}
TEAM_ASK = {"en": "Please let your technical team know.", "ar": "رجاءً خبّر فريقكم التقني."}

# ── sq-merge-safety: «⚠️ انعمل merge لـ acmeapp#153 قبل
# acmev1#156: هو بينادي GET /v1/funnel-coupons، وهاد الـ endpoint …» reached her TOP-LEVEL DM twice (she is the
# requester AND an approver; one DM per session sharing the PR). Now: the requester is never DM'd (her line is in the
# request's own thread), one alert per PR pair across sessions / retries / webhook paths, and every Arabic line is in
# the reader's dialect without English words or raw calls (merge → دمج, endpoint → خدمة بالسيرفر).
ORDER_AR = {
    "levantine": "⚠️ اندمج {cons} قبل {prod}: {cons} بيستعمل خدمة بالسيرفر بيضيفها {prod}، وهالخدمة لسّا مش شغّالة "
                 "لحتى يندمج {prod}. ادمج {prod} بأسرع وقت (أو رجّع {cons}).",
    "msa": "⚠️ دُمج {cons} قبل {prod}: يستخدم {cons} خدمة في الخادم يضيفها {prod}، ولن تعمل هذه الخدمة حتى يُدمج "
           "{prod}. ادمج {prod} في أقرب وقت (أو تراجع عن {cons}).",
}
ORDER_PR_MSA = ("⚠️ دُمج {cons} قبل {prod}: يستدعي {cons} المسار `{endpoint}` الذي يضيفه {prod}، ولن يعمل هذا المسار "
                "حتى يُدمج {prod}. ادمج {prod} في أقرب وقت (أو تراجع عن {cons}).")
RED_AR = {
    "levantine": "⛔ اندمج {pr} وفحص التوافق بين الخدمات عليه أحمر (مشكلة مثبتة) — ممكن هالجزء ما يشتغل صح لحتى "
                 "ينصلح. التفاصيل بطلب الدمج.",
    "msa": "⛔ دُمج {pr} وفحص التوافق بين الخدمات عليه أحمر (مشكلة مثبتة) — قد لا يعمل هذا الجزء كما يجب حتى يُصلح. "
           "التفاصيل في طلب الدمج.",
}
ORDER_OWNER = {
    "en": "⚠️ {cons} was merged before {prod}, which it depends on — the new part may not work until {prod} is "
          "merged too",
    "levantine": "⚠️ {cons} اندمج قبل {prod} يلّي بيعتمد عليه — الجزء الجديد ممكن ما يشتغل لحتى يندمج {prod} كمان",
    "msa": "⚠️ دُمج {cons} قبل {prod} الذي يعتمد عليه — قد لا يعمل الجزء الجديد حتى يُدمج {prod} أيضًا",
}


def thread_on(tenant_id: str = "") -> bool:
    """env > feature_flags row (per tenant) > on; "off" = the previous DMs / wording."""
    return True


def _ar_dialect(dialect: str) -> str:
    return "msa" if dialect == "msa" else "levantine"


def owner_line(p: dict, lang: str = "en", dialect: str = "") -> str:
    """PURE. The requester's ONE plain line in the request thread for a merge-order alert ('' = none / RED only)."""
    o = next((x for x in (p or {}).get("order") or [] if isinstance(x, dict)), None)
    if not o:
        return ""
    ar = str(lang or "").lower().startswith("ar")
    return ORDER_OWNER[_ar_dialect(dialect) if ar else "en"].format(cons=o.get("cons") or "", prod=o.get("prod") or "")


def requester_ids(session: Optional[dict]) -> set:
    """The ids that ARE the request's requester (phone / users.id forms): their alert is the thread line, no DM."""
    s = session or {}
    ids = {str(s.get(k) or "").strip() for k in ("phone", "owner_phone")}
    ids |= {str(x or "").strip() for x in (s.get("contributors") or []) if isinstance(x, str)}
    return {i for i in ids if i}


def alert_enabled() -> bool:
    return True


def _l(tpl: dict, lang: str) -> str:
    return tpl.get((lang or "en")[:2].lower(), tpl["en"])


def norm(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _data(session: Optional[dict]) -> dict:
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            _log.debug("merge_guard.bad_session_data")
            d = {}
    return d if isinstance(d, dict) else {}


# ── finalize side ─────────────────────────────────────────────────────────

def _set_key(session_id: str, key: str, value) -> None:
    import db
    db.execute("UPDATE v2_sessions SET data = jsonb_set(COALESCE(data, '{}'::jsonb), %s::text[], "
               "%s::jsonb) WHERE id = %s", ([key], json.dumps(value, default=str), session_id))


def _compact(items: list) -> list[dict]:
    from . import drift_i18n as _di  # noqa: PLC0415
    out = []
    for it in items or []:
        if not isinstance(it, dict) or it.get("kind") != "mismatch":
            continue
        iss = [i for i in it.get("issues") or [] if isinstance(i, dict)]
        out.append({"label": it.get("label"), "endpoint": it.get("endpoint"),
                    "project_ids": list(it.get("project_ids") or []),
                    "producer": (it.get("producer") or {}).get("name"),
                    "consumers": [c.get("name") for c in it.get("consumers") or [] if isinstance(c, dict)],
                    "tech": "; ".join(dict.fromkeys(str(i.get("tech")) for i in iss if i.get("tech"))),
                    "todo": "; ".join(dict.fromkeys(str(i.get("todo")) for i in iss if i.get("todo"))),
                    "impact": it.get("impact") or "", "field_only": list(it.get("field_only") or []),
                    **_di.compact_extra(it)})   # + structured facts
    return out


def remember(session: Optional[dict], spec_id: str, box: dict, *, contracts: list,
             todo_diffs: dict, todo_projects: dict) -> None:
    """After the finalize verdict: compute the merge-order pairs onto the box
    and persist the LATEST verdict on the session for the merge webhook.
    Never raises."""
    try:
        from . import contract_status as cs  # noqa: PLC0415
        from . import merge_order as mo  # noqa: PLC0415
        if not isinstance(box, dict):
            return
        if mo.enabled():
            box["merge_order"] = mo.pairs(contracts, todo_diffs, todo_projects)
        sid = (session or {}).get("id") if isinstance(session, dict) else None
        if not sid:
            return
        import datetime as _dt  # noqa: PLC0415
        v = cs.contract_verdict(box.get("enforce_result") or {}, box.get("audit_catches") or [],
                                bool(box.get("finalize_diverged")))
        _set_key(sid, "contract_verdict", {
            "spec_id": spec_id, "verdict": v, "items": _compact(box.get("drift_explained") or []),
            "at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_guard.remember_failed", error=str(e)[:200])


async def store_merge_order(session: Optional[dict], rows: list) -> None:
    sid = (session or {}).get("id") if isinstance(session, dict) else None
    if not sid:
        return
    try:
        keep = [{k: r.get(k) for k in ("endpoint", "producer_pid", "consumer_pid", "producer_pr",
                                       "consumer_pr")} for r in rows or []]
        await asyncio.to_thread(_set_key, sid, "contract_merge_order", keep)
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_guard.store_order_failed", error=str(e)[:200])


# ── merge side ────────────────────────────────────────────────────────────

def _pr_project(url: str) -> str:
    import db
    row = db.fetch_one("SELECT project_id FROM milestones WHERE lower(rtrim(pr_url, '/')) = %s "
                       "AND project_id IS NOT NULL LIMIT 1", (norm(url),))
    return str((row or {}).get("project_id") or "")


def plan(session: dict, url: str, project_id: str) -> dict:
    """PURE: what the merge of url means for this session.
    {verdict, red: [items], order: [{prod, cons, endpoint}]}"""
    d = _data(session)
    cv = d.get("contract_verdict") or {}
    prs = (d.get("merge_final") or {}).get("prs") or {}
    red = []
    if cv.get("verdict") == "violated":
        items = list(cv.get("items") or [])
        mine = [i for i in items if project_id and project_id in (i.get("project_ids") or [])]
        red = mine or items or [{"label": "cross-service contract", "endpoint": "", "tech": "", "todo": "",
                                 "impact": ""}]
    order = []
    from . import merge_order as mo  # noqa: PLC0415
    if mo.enabled():
        for r in d.get("contract_merge_order") or []:
            if norm(r.get("consumer_pr")) != norm(url):
                continue
            if not (prs.get(norm(r.get("producer_pr"))) or {}).get("merged"):
                order.append({"prod": mo.pr_label(r.get("producer_pr") or ""),
                              "cons": mo.pr_label(r.get("consumer_pr") or ""),
                              "endpoint": r.get("endpoint") or ""})
    return {"verdict": cv.get("verdict") or "", "spec_id": cv.get("spec_id") or "", "red": red,
            "order": order}


def render(p: dict, pr: str, lang: str, *, technical: bool, team_told: bool = False, dialect: str = "",
           on_pr: bool = False) -> str:
    """The alert text for one reader. Pure (+flag). Arabic in the reader's dialect without
    English words or raw calls (on_pr: the PR's Modern Standard Arabic, the call in a code span)."""
    from . import drift_i18n as _di  # noqa: PLC0415
    ar_new = str(lang or "").lower().startswith("ar") and technical and thread_on()
    if ar_new and not on_pr:      # a chat line (the request thread / an approver's DM): plain, no jargon
        parts_ar = []
        if p.get("red"):
            parts_ar.append(RED_AR[_ar_dialect(dialect)].format(pr=pr))
        for o in p.get("order") or []:
            parts_ar.append(ORDER_AR[_ar_dialect(dialect)].format(**o))
        return "\n\n".join(dict.fromkeys(parts_ar))
    if ar_new and on_pr and not p.get("red"):   # the PR: MSA, the call in a code span
        return "\n\n".join(dict.fromkeys(ORDER_PR_MSA.format(**o) if o.get("endpoint")
                                           else ORDER_AR["msa"].format(**o) for o in p.get("order") or []))
    p = _di.localize_plan(p, lang)   # drift lines in the reader's language
    parts = []
    team = _l(TEAM_TOLD if team_told else TEAM_ASK, lang)
    if p.get("red"):
        items = p["red"]
        if technical:
            lines = "\n".join(f"• {i.get('endpoint') or i.get('label')}"
                              + (f" — {i['tech']}" if i.get("tech") else "") for i in items[:4])
            parts.append(_l(RED_TECH, lang).format(
                pr=pr, lines=lines,
                impact="; ".join(dict.fromkeys(i.get("impact") for i in items if i.get("impact")))
                or "the feature can fail between the two services",
                todo="; ".join(dict.fromkeys(i.get("todo") for i in items if i.get("todo")))
                or "align both sides with the agreed contract"))
        else:
            parts.append(_l(RED_PLAIN, lang).format(
                label=", ".join(dict.fromkeys(str(i.get("label") or "") for i in items[:3])) or "—",
                team=team))
    for o in p.get("order") or []:
        if technical:
            parts.append(_l(ORDER_TECH, lang).format(**o))
        elif not p.get("red"):
            parts.append(_l(ORDER_PLAIN, lang).format(team=team))
            break
    return "\n\n".join(parts)


def claim_alert(session_id: str, key: str) -> bool:
    """At-most-once per PR: record key under a row lock. True = first time."""
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT data FROM v2_sessions WHERE id = %s FOR UPDATE", (session_id,))
        row = cur.fetchone()
        if not row:
            return False
        seen = list(_data(row).get("contract_merge_alerts") or [])
        if key in seen:
            return False
        seen.append(key)
        cur.execute("UPDATE v2_sessions SET data = jsonb_set(COALESCE(data, '{}'::jsonb), "
                    "'{contract_merge_alerts}', %s::jsonb) WHERE id = %s",
                    (json.dumps(seen[-50:]), session_id))
        return True


def _lang(approver, session) -> str:
    """users.lang when explicitly non-default, else the request's language
    (the approver writes to Squad in it), else en. Never raises."""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT lang FROM users WHERE id = %s", (approver.user_id,))
            lang = ((cur.fetchone() or {}).get("lang") or "").strip().lower()
        if lang and lang != "en":
            return lang[:2]
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_guard.lang_lookup_failed", error=str(e)[:120])
    if isinstance(session, dict):
        try:
            from v2.customer_outbound import session_lang  # noqa: PLC0415
            return session_lang(session)[:2]
        except Exception as e:  # noqa: BLE001
            _log.debug("merge_guard.session_lang_failed", error=str(e)[:120])
    return "en"


async def _tech_approvers(session: dict) -> list:
    from identity.approvers import list_approvers  # noqa: PLC0415
    from v2 import audience as _aud  # noqa: PLC0415
    tenant = session.get("tenant_id") or ""
    req = re.sub(r"\D", "", str(session.get("phone") or ""))
    out = []
    for a in await asyncio.to_thread(list_approvers, tenant):
        if req and re.sub(r"\D", "", a.phone or "") == req:
            continue
        lvl = await asyncio.to_thread(_aud.level_for, a.phone or "", tenant or None) if a.phone \
            else _aud.TECHNICAL
        if lvl != _aud.NON_TECHNICAL:
            out.append(a)
    return out


def _approver_dialect(a, session: dict) -> str:
    try:
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        return _rs._dialect({"phone": a.user_id, "tenant_id": session.get("tenant_id") or ""})
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_guard.dialect_failed", error=type(e).__name__)
        return "levantine"


async def notify_approvers(session: dict, p: dict, pr: str) -> int:
    """DM the technical text to the tenant's technical approvers (not the
    requester). LOCAL_SHADOW_MODE → logged only. Returns # reached.
    the requester (by users.id / phone, not only by phone digits) is never DM'd — her line is
    in the request's thread —, one DM per approver, Arabic in the approver's dialect without jargon."""
    from v2 import approver_delivery as _ad  # noqa: PLC0415
    n = 0
    thread = thread_on(str(session.get("tenant_id") or ""))
    me = requester_ids(session) if thread else set()
    seen: set = set()
    for a in await _tech_approvers(session):
        try:
            if thread and (a.user_id in me or (a.phone and a.phone in me) or a.user_id in seen):
                _log.info("merge_guard.approver_skipped", user_id=a.user_id,
                          why="requester" if a.user_id not in seen else "duplicate")
                continue
            seen.add(a.user_id)
            text = render(p, pr, _lang(a, session), technical=True,
                          dialect=_approver_dialect(a, session) if thread else "")
            if (os.getenv("LOCAL_SHADOW_MODE", "") or "").strip().lower() == "true":
                _log.info("merge_guard.shadow_would_dm", user_id=a.user_id, **text_meta(text))
                continue
            await _ad.deliver(a, text=text)
            n += 1
        except Exception as e:  # noqa: BLE001
            _log.warning("merge_guard.approver_dm_failed", user_id=a.user_id, error=str(e)[:160])
    return n


async def on_merged(session: dict, url: str, rec: dict) -> dict:
    """Webhook hook for a merged Squad PR (after the merged_final_state
    claim). Records the merge receipt; returns {"plan", "pr", "approvers"}
    when an alert is due (claimed, at-most-once), else {}. Never raises."""
    try:
        if not rec.get("merged") or not isinstance(session, dict):
            return {}
        pid = await asyncio.to_thread(_pr_project, url)
        p = plan(session, url, pid)
        from . import contract_receipts as _rc  # noqa: PLC0415
        from . import merge_order as mo  # noqa: PLC0415
        await asyncio.to_thread(
            _rc.record_merge, tenant_id=session.get("tenant_id") or "", spec_id=p.get("spec_id") or "",
            session_id=session.get("id") or "", pr={**rec, "url": url}, verdict=p.get("verdict") or "",
            merged_before_producer=[o["prod"] for o in p["order"]],
            red_endpoints=[i.get("endpoint") for i in p["red"] if i.get("endpoint")])
        if not (p["red"] or p["order"]):
            return {}
        if not await asyncio.to_thread(claim_alert, session["id"], norm(url) + ":merged"):
            return {}
        seen = EVENT_SEEN.get()
        if seen is not None and thread_on(str(session.get("tenant_id") or "")):
            # the same PR event reaches every session sharing the PR (a same-PR follow-up and
            # its parent) — ONE alert (one approver DM round, one warning line) for the pair, not one per session
            k = pair_key(url, p)
            if k in seen:
                _log.info("merge_guard.alert_duplicate", session_id=str(session.get("id"))[:12], pr=mo.pr_label(url))
                return {}
            seen.add(k)
        label = mo.pr_label(url)
        n = await notify_approvers(session, p, label)
        _log.info("merge_guard.alert", session_id=str(session.get("id"))[:12], pr=label,
                  red=len(p["red"]), order=[o["prod"] for o in p["order"]], approvers=n)
        return {"plan": p, "pr": label, "approvers": n}
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_guard.on_merged_failed", error=str(e)[:200])
        return {}


# merged_final_state binds ONE set per PR event (every session sharing the PR sees it): one alert per pair
EVENT_SEEN: ContextVar[Optional[set]] = ContextVar("sq_merge_guard_event_seen", default=None)


def pair_key(url: str, p: dict) -> str:
    """PURE. The merged PR + what it was merged before (+ red): one alert per such pair."""
    prods = ",".join(sorted({str(o.get("prod") or "") for o in (p or {}).get("order") or []}))
    return f"{norm(url)}:{prods}:{'red' if (p or {}).get('red') else ''}"


def note_revert(payload: dict) -> bool:
    """A merged GitHub revert PR (head ref revert-<N>-...) → stage='revert'
    receipt for PR #N. Returns True when recorded. Never raises."""
    try:
        pr = (payload or {}).get("pull_request") or {}
        if not pr.get("merged"):
            return False
        m = re.match(r"revert-(\d+)-", str((pr.get("head") or {}).get("ref") or ""))
        if not m:
            return False
        repo = ((payload or {}).get("repository") or {}).get("full_name") or ""
        from . import contract_receipts as _rc  # noqa: PLC0415
        _rc.record_revert(repo=repo, reverted_number=int(m.group(1)), pr=pr)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_guard.note_revert_failed", error=str(e)[:160])
        return False


__all__ = ["alert_enabled", "claim_alert", "note_revert", "notify_approvers", "on_merged",
           "owner_line", "pair_key", "plan", "remember", "render", "requester_ids", "store_merge_order", "thread_on"]
