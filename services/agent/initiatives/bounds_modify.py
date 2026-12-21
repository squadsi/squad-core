"""initiatives/bounds_modify.py — a step that CHANGES existing endpoints delivers an endpoint
change (2026-11-03, owner, Acme Funnels step 119 «Return server-computed price from
funnel payment endpoints and ignore client amounts»: its PR acmev1#85 rewired the existing
checkout-intent / upsell-charge / order-bump actions, yet step_bounds said «its PR adds no
endpoint — found: (empty)», the redo hit the same verdict, the brief got the FIX block twice,
the owner got the same card twice (#445 / #446) plus a «⚠️ وقفت» line, and the janitor closed
the redo's PR #85 as "a second PR on the branch" in favour of the superseded #84).

(env, default on; off = the previous behaviour everywhere):
  * missing(): the 'endpoint' kind is satisfied by a change to existing endpoint code (any
    controller / route / handler / DTO file, step_bounds_extend.endpoint_changes) unless the
    step ASKS for a new endpoint (asks_new_endpoint) — only then an ADDED route is required.
    A finding always carries its evidence (the files read); no files read = uncertain = no block;
  * proven(): a violation without evidence is dropped (never «found: (empty)»);
  * base_brief(): a redo's brief carries ONE «FIX REQUIRED» block (the latest), never two;
  * ask_once(): a second «step not done» card for a step while one is open updates the open
    one in place; an identical finding after a retry says «2nd attempt — same as #N»;
  * keep_new_pr(): the janitor never closes a redo's new PR in favour of a superseded one;
  * quiet_blocked(): a step blocked by a check card gets no extra «⚠️ وقفت» progress line;
  * false_alarm_recovery(): ops / Squad recovery of a live false alarm (actor=system): reopen
    the step's PR our janitor closed (branch still there), re-run the bounds check on the open
    card, close every bounds card of the step in place with «إنذار غلط — الخطوة كملت».
Reads only PR metadata / the diff Squad already fetches — never the customer's code."""
from __future__ import annotations

import json
import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV_REOPENED = "zombie_pr_reopened"
FALSE_ALARM = ("False alarm — the step is done", "إنذار غلط — الخطوة كملت")


def enabled() -> bool:
    return True


# ── PURE: does the step ask for a NEW endpoint? ──────────────────────────

_METHOD = r"(GET|POST|PUT|PATCH|DELETE)"
_NEW_RXS = (
    re.compile(r"\bnew\s+(?:[\w-]+\s+){0,2}(endpoints?|routes?)\b", re.I),
    re.compile(r"^\s*(add|create|implement|expose|build|introduce)\s+(?:an?\s+|the\s+)?"
               r"(?:[\w{}/:.-]+\s+){0,4}(endpoints?|routes?)\b", re.I),
    re.compile(r"^\s*(add|create|implement|expose|build|introduce)\s+(?:an?\s+)?" + _METHOD
               + r"\s+/", re.I),
    re.compile(r"(نقطة|endpoint|مسار|اندبوينت)\s+(API\s+)?جديد", re.I),
)
_NEG_RX = re.compile(r"(\b(no|not|never|without|avoid)\b|\bdon'?t\b|\bdo not\b|\bnor\b|"
                     r"(^|\s)(لا|ما|بدون|دون|ولا)(\s|$))[^.\n]{0,40}$", re.I)
_CTRL_FILE_RX = re.compile(r"(controller|routes?\b|router|endpoint|handler|(^|/)program\.cs$|"
                           r"(^|/)startup\.cs$|urls\.py$|views?\.py$|(^|/)api/)", re.I)


def _lead(brief: str) -> str:
    brief = base_brief(brief or "")
    parts = re.split(r"(?<=[.!?؟])\s|\n", brief.strip())
    return " ".join(p for p in parts[:2] if p)


def _asks(text: str) -> bool:
    for rx in _NEW_RXS:
        for m in rx.finditer(text or ""):
            if not _NEG_RX.search((text or "")[max(0, m.start() - 40):m.start()]):
                return True
    return False


def asks_new_endpoint(es: dict) -> bool:
    """PURE. The step asks for a NEW endpoint / route («Add POST /x», «a new endpoint …»);
    «wire / change / return … in the existing endpoints» does not."""
    from initiatives.step_bounds_extend import extends_existing  # noqa: PLC0415
    if extends_existing(es):
        return False
    return _asks(es.get("title") or "") or _asks(_lead(es.get("brief") or ""))


def _names(files: list) -> str:
    return ", ".join(f.rsplit("/", 1)[-1] for f in files[:3]) + (
        f" (+{len(files) - 3})" if len(files) > 3 else "")


def missing(es: dict, b: dict, changes: list) -> list:
    """PURE. step_bounds.missing_deliverable under the flag."""
    from initiatives import step_bounds as sb  # noqa: PLC0415
    from initiatives.step_bounds_extend import endpoint_changes, extends_existing  # noqa: PLC0415
    kinds = b.get("kinds") or []
    if "endpoint" not in kinds or "delete" in kinds:
        return []
    files = [str(c.get("filename")) for c in changes or [] if c.get("filename")]
    if not files or sb.endpoints_in(changes):
        return []        # nothing read = uncertain (never a block) / a route was added
    src = [f for f in files if not sb.is_test(f)]
    if not (asks_new_endpoint(es) and not (b.get("extends") or extends_existing(es))):
        if endpoint_changes(changes) or any(_CTRL_FILE_RX.search(f) for f in src):
            return []
        return [{"check": "missing", "pr": "", "extends": True, "evidence": files[:6],
                 "en": "the step is to change its endpoints, but its PR changes no endpoint "
                       f"code (handler, DTO, response or query) — changed: {_names(files)}",
                 "ar": "الخطوة لازم تعدّل الـendpoints تبعها، بس الـPR ما غيّر ولا كود endpoint "
                       f"(handler أو DTO أو response أو query) — التعديل بـ: {_names(files)}"}]
    want = ", ".join(f"{m} {p}".strip() for m, p in (b.get("routes") or [])[:2])
    return [{"check": "missing", "pr": "", "evidence": files[:6],
             "en": "the step asks for a NEW endpoint" + (f" ({want})" if want else "")
                   + f", but its PR adds no route — changed: {_names(files)}",
             "ar": "الخطوة مطلوب منها endpoint جديد" + (f" ({want})" if want else "")
                   + f" — الـroute المطلوب مش موجود فيه، التعديل بـ: {_names(files)}"}]


def proven(viol: list) -> list:
    """PURE. Only violations with evidence block a step (flag on)."""
    out = []
    for v in viol or []:
        if v.get("evidence") or v.get("pr") or v.get("repo") or v.get("endpoint") or \
                v.get("other") or v.get("check") == "delete":
            out.append(v)
        else:
            log.warning("step_bounds_unproven_dropped", check=v.get("check"))
    return out


_FIX_SPLIT = re.compile(r"\n\nFIX REQUIRED — ")


def base_brief(brief: str) -> str:
    """PURE. The brief without any FIX REQUIRED block."""
    return _FIX_SPLIT.split(brief or "", maxsplit=1)[0]


def fix_base(brief: str) -> str:
    """constraints.fix_brief: the brief a new FIX block is appended to (flag on: the
    previous FIX block is replaced, never stacked)."""
    return base_brief(brief)


def quiet_blocked(es: dict) -> bool:
    """PURE. progress.detect: a step blocked by a check (it has its PR and ONE card) gets no
    extra «⚠️ وقفت — خلصت بدون PR» line."""
    return es.get("status") == "blocked" and bool(es.get("pr_urls"))


_IN_FLIGHT = ("planned", "dispatched", "executing")


def keep_new_pr(s: dict, p: dict) -> bool:
    """PURE. supersede_plan: never close a PR as «a second PR on the step's branch» when the
    step is being redone (in flight) or its recorded PRs are all superseded — that PR is the
    redo's result, not a zombie."""
    cur = list(s.get("pr_urls") or [])
    sup = set(s.get("_superseded") or [])
    return s.get("status") in _IN_FLIGHT or (bool(cur) and all(u in sup for u in cur))


def closed_by_squad(payload: dict) -> bool:
    """PURE. merged_final_state: a PR closed (unmerged) by Squad's own app (the janitor) —
    no «⚠️ PR #N انسكّر بلا merge» line to the requester."""
    pr = (payload or {}).get("pull_request") or {}
    login = str(((payload or {}).get("sender") or {}).get("login") or "").lower()
    return not pr.get("merged") and login.endswith("[bot]") and \
        "squadcode" in login


# ── cards: ONE per step while open ───────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def _cards(tenant_id: str, es_id: int, snap_key: str) -> list:
    return _db().fetch_all(
        "SELECT id, status, decided_by, raci_snapshot FROM decision_log WHERE tenant_id = %s "
        "AND subject_kind = 'epic_spec' AND subject_key = %s AND raci_snapshot ? %s "
        "ORDER BY id", (tenant_id, str(int(es_id)), snap_key)) or []


def _snap(row: dict) -> dict:
    s = row.get("raci_snapshot") or {}
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError as e:
            log.debug("step_card_snapshot_unreadable", error=str(e)[:120])
            s = {}
    return s if isinstance(s, dict) else {}


def _sig(viol: list) -> list:
    return sorted(str(v.get("en") or v.get("text") or v.get("check") or "")[:200]
                  for v in viol or [])


def same_card(rows: list, snap_key: str, viol: list) -> tuple:
    """PURE. (open card id | 0, previous answered card id with the SAME finding | 0)."""
    from initiatives import self_close  # noqa: PLC0415
    open_id, prev = 0, 0
    for r in rows or []:
        snap = _snap(r)
        if r.get("status") == "proposed" and not self_close.is_self_closed({**r,
                                                                          "raci_snapshot": snap}):
            open_id = int(r["id"])
        elif _sig((snap.get(snap_key) or {}).get("violations")) == _sig(viol):
            prev = int(r["id"])
    return open_id, prev


async def ask_once(*, tenant_id: str, initiative: dict, question: str, question_ar: str,
                   subject_key: str, snapshot_extra: dict) -> Optional[int]:
    """approvals.ask_open_question for a step-check card, at most ONE open per step."""
    from initiatives import approvals  # noqa: PLC0415
    snap_key = next(iter(snapshot_extra or {}), "")
    if snap_key:
        try:
            viol = (snapshot_extra[snap_key] or {}).get("violations") or []
            open_id, prev = same_card(_cards(tenant_id, int(subject_key), snap_key), snap_key,
                                      viol)
            if open_id:
                from initiatives import store  # noqa: PLC0415
                row = store.get_decision(tenant_id, open_id) or {}
                q = dict((row.get("raci_snapshot") or {}).get("q") or {})
                store.update_snapshot(tenant_id, open_id, {
                    **snapshot_extra, "q": {**q, "en": question, "ar": question_ar}})
                from chat import actions  # noqa: PLC0415
                await actions.relayout_open(tenant_id, decision_id=open_id)
                log.info("step_card_updated_in_place", tenant_id=tenant_id, decision_id=open_id,
                         epic_spec=subject_key)
                return open_id
            if prev:
                from chat import card_layout as cl  # noqa: PLC0415
                question = cl.insert_notes(question, [
                    f"🔁 2nd attempt — same finding as card #{prev}."], "en")
                question_ar = cl.insert_notes(question_ar, [
                    f"🔁 المحاولة التانية — نفس ملاحظة البطاقة #{prev}."], "ar")
        except Exception as e:  # noqa: BLE001 — the card still goes out
            log.warning("step_card_dedupe_failed", epic_spec=subject_key, error=str(e)[:200])
    return await approvals.ask_open_question(
        tenant_id=tenant_id, initiative=initiative, question=question, question_ar=question_ar,
        asked_by="squad", subject_kind="epic_spec", subject_key=str(subject_key),
        snapshot_extra=snapshot_extra)


def step_no(tenant_id: str, es: dict, ini: Optional[dict] = None) -> Optional[int]:
    """The step's number inside its goal (the «الخطوة N» of an Arabic card). Never raises."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        iid = (ini or {}).get("id") or es.get("initiative_id") or ""
        for m in plan_store.tree(es.get("tenant_id") or tenant_id, iid) or [] if iid else []:
            ids = [int(s.get("id") or 0) for s in m.get("specs") or []]
            if int(es.get("id") or 0) in ids:
                return ids.index(int(es["id"])) + 1
    except Exception as e:  # noqa: BLE001
        log.debug("step_no_failed", error=str(e)[:120])
    return None


# ── live recovery of a false alarm (actor = system) ──────────────────────

def _gh(tenant_id: str, full: str):
    import httpx  # noqa: PLC0415

    from identity.github_token import get_github_token  # noqa: PLC0415
    tok = get_github_token(tenant_id, full) or ""
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    return httpx, h, bool(tok)


def reopen_pr(tenant_id: str, url: str, why: str) -> dict:
    """Reopen OUR PR that Squad closed by mistake — only when it is ours, closed, not merged and
    its branch still exists (nothing re-created, the delivered work is kept). Never raises."""
    from initiatives import step_bounds as sb  # noqa: PLC0415
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", url or "")
    if not m:
        return {"reopened": False, "why": "not a PR url"}
    full, num = m.group(1), int(m.group(2))
    try:
        httpx, h, ok = _gh(tenant_id, full)
        if not ok:
            return {"reopened": False, "why": "no token"}
        pj = httpx.get(f"https://api.github.com/repos/{full}/pulls/{num}", headers=h,
                       timeout=15).json()
        ref = (pj.get("head") or {}).get("ref") or ""
        if pj.get("state") == "open":
            return {"reopened": False, "why": "already open", "open": True}
        if pj.get("merged") or not sb.is_ours({"user": (pj.get("user") or {}).get("login"),
                                               "head": ref}):
            return {"reopened": False, "why": "merged or not ours"}
        br = httpx.get(f"https://api.github.com/repos/{full}/branches/{ref}", headers=h, timeout=15)
        if br.status_code != 200:
            return {"reopened": False, "why": "branch gone"}
        r = httpx.patch(f"https://api.github.com/repos/{full}/pulls/{num}", headers=h,
                        json={"state": "open"}, timeout=15)
        if r.status_code >= 300:
            return {"reopened": False, "why": f"github {r.status_code}"}
        httpx.post(f"https://api.github.com/repos/{full}/issues/{num}/comments", headers=h,
                   json={"body": f"_Squad: reopening this PR — {why}. It is the step's "
                                 "current delivery._"}, timeout=15)
        return {"reopened": True, "branch": ref}
    except Exception as e:  # noqa: BLE001
        log.warning("bounds_reopen_failed", pr=url[:120], error=str(e)[:200])
        return {"reopened": False, "why": str(e)[:120]}


async def close_cards(tenant_id: str, es: dict, dids: list, why_en: str, why_ar: str) -> int:
    """Every copy of these step cards, re-written in place: ✅ «إنذار غلط — الخطوة كملت» +
    project · goal · step, one short why line, no buttons. The decision rows are resolved as a
    false alarm (self_close.resolve_false_alarm)."""
    from chat import actions, repo  # noqa: PLC0415
    from chat import card_layout as cl  # noqa: PLC0415
    from initiatives import self_close  # noqa: PLC0415
    from initiatives import step_bounds_recheck as sbr  # noqa: PLC0415
    # 2026-11-03 (decision 446): the decision rows are resolved too («false alarm»), so nothing
    # reads as awaiting an answer (self_close.resolve_false_alarm — status column untouched)
    self_close.resolve_false_alarm(tenant_id, [int(d) for d in dids], why=why_en,
                                   epic_spec=int(es.get("id") or 0))
    proj, goal = sbr.card_ctx(tenant_id, es)
    n_step = step_no(tenant_id, es)
    fresh = []
    for did in dids:
        for a in repo.for_decision(tenant_id, int(did)):
            repo.supersede(a["id"])
            a2 = dict(repo.get_action(a["id"]) or a)
            subj = dict(a2.get("subject_json") or {})
            lang = subj.get("lang") or "en"
            ar = cl.is_ar(lang)
            subj["body"] = cl.compose(cl.Layout(
                emoji="✅", title=FALSE_ALARM[1 if ar else 0], lang=lang, project=proj, goal=goal,
                step=str(es.get("title") or ""), step_n=n_step))
            subj["closed_why"] = why_ar if ar else why_en
            a2["subject_json"] = subj
            repo._exec("UPDATE ui_actions SET subject_json = %s::jsonb, updated_at = now() "
                       "WHERE id = %s", (json.dumps(subj, ensure_ascii=False), a["id"]))
            fresh.append(a2)
    if not fresh:
        return 0
    return await actions.update_copies(
        tenant_id, fresh, outcome=lambda a: (a.get("subject_json") or {}).get("closed_why") or "")


async def false_alarm_recovery(tenant_id: str, es_id: int, *, reason: str) -> dict:
    """actor=system: reopen the step's PR(s) our janitor closed, re-run Squad's own bounds
    check through the open card (self_close: the step goes on as after ✅), close every bounds
    card of the step in place. No other message. {reopened, recheck, cards, status}."""
    from initiatives import plan_store, self_close  # noqa: PLC0415
    from initiatives import step_bounds as sb  # noqa: PLC0415
    es = plan_store.epic_spec(tenant_id, int(es_id)) or {}
    out: dict = {"epic_spec": int(es_id), "reopened": [], "recheck": [], "cards": 0}
    if not es:
        return {**out, "why": "step gone"}
    closed = {str(ev.get("url")) for ev in sb._events([es["epic_id"]], sb.EV_CLOSED)}
    for u in es.get("pr_urls") or []:
        if u in closed:
            r = reopen_pr(tenant_id, u, f"it was closed by mistake ({reason})")
            out["reopened"].append({"url": u, **r})
            if r.get("reopened"):
                plan_store.event(es["epic_id"], EV_REOPENED, {"epic_spec": int(es_id), "url": u,
                                                              "actor": "system", "why": reason})
    rows = _cards(tenant_id, int(es_id), sb.SNAP_KEY)
    for r in rows:
        if r.get("status") == "proposed":
            out["recheck"].append(await self_close.recheck_and_close(tenant_id, int(r["id"]),
                                                                     send=False))
    es = plan_store.epic_spec(tenant_id, int(es_id)) or es
    out["status"] = es.get("status")
    if any(x.get("closed") for x in out["recheck"]):
        prs = ", ".join(self_close._pr_ref(u) for u in es.get("pr_urls") or [])
        out["cards"] = await close_cards(
            tenant_id, es, [int(r["id"]) for r in rows],
            f"I re-checked {prs}: it changes the existing endpoints — the step is done.",
            f"رجعت فحصت {prs}: بيعدّل الـendpoints الموجودة — الخطوة كملت.")
        from security import audit  # noqa: PLC0415
        audit.record("step.false_alarm_recovered", tenant_id=tenant_id, actor="system",
                     actor_name="squad", target=str(es_id), project_id=es.get("initiative_id") or "",
                     details={"reason": reason, "cards": [int(r["id"]) for r in rows],
                              "reopened": [x["url"] for x in out["reopened"]
                                           if x.get("reopened")]})
    log.info("step_false_alarm_recovered", tenant_id=tenant_id, epic_spec=int(es_id),
             status=out["status"], cards=out["cards"], reopened=len(out["reopened"]))
    return out


def _num(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url or "")
    return int(m.group(1)) if m else 0


def _repo(url: str) -> str:
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/", url or "")
    return m.group(1).lower() if m else ""


_DONE = ("merged", "done", "completed")


def safe_plan(plan: list, open_prs: list, steps: Optional[list] = None) -> list:
    """PURE. supersede_plan's last word (every janitor rule agrees): for a step that is not
    merged yet, a PR is closed only when its replacement is OPEN (a step never loses its last
    open PR) and NEWER than it (the latest attempt is kept). A merged step's leftovers and a
    re-plan drop (no replacement) are unchanged."""
    open_urls = {p.get("html_url") for p in open_prs or []}
    done = {int(s.get("id") or 0) for s in steps or [] if s.get("status") in _DONE}
    out = []
    for it in plan or []:
        rep = it.get("replacement") or ""
        if rep and int(it.get("step") or 0) not in done and (rep not in open_urls or (_repo(rep) == _repo(it.get("url"))
                                             and _num(rep) < _num(it.get("url")))):
            log.info("janitor_close_skipped", pr=str(it.get("url"))[-60:], replacement=rep[-60:],
                     why="replacement closed" if rep not in open_urls else "newer than replacement")
            continue
        out.append(it)
    return out
