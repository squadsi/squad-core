"""initiatives/decision_change.py — the decision-maker changes an APPROVED decision mid-project.

Owner run 2026-10-27 16:33 UTC (Acme Funnels, "option b"): after the
architecture answers (own database, no access to Backend V1) and the sheet
rule "parent projects stay read-only" were approved and the first goal's steps
were merged (FunnelsBack: own DbContext + Funnels table migration), the owner
decided FunnelsBack must REUSE Backend V1's existing funnels engine through
V1's API. The product had no path for that: approved decision cards had no
change button, nothing paused dispatch while he rethought, and a re-plan did
not know which merged work to remove or replace.

  🔁 Change decision  — on every decided architecture card, and via the
                        project status card (🔁 Change a decision → pick one);
  /project change <project> <topic>  — typed (topic = database, data access,
                        read-only, قاعدة البيانات, …; several matches → a pick card)
      → reopen(): recorded as the person who pressed it (never as Squad);
        the project is PAUSED (dispatch stops, in-flight work wound down, open
        PRs untouched); the decision comes back as ONE question card (the
        current decision shown; ✅ keep it · ✏️ change it · ❓ · 🔎).
  the answer         — supersedes the old decision (supersedes_id; the old row
                        'superseded'); one question at a time.
  last answer        — nothing changed → the project resumes as it was;
                        changed → a NEW plan (control._replan) whose draft gets
                        the CHANGE CONTEXT (charter_json.decision_change): the
                        changed decisions (old → new — they override the sheet)
                        and every merged step; the plan must list rework
                        (remove / change / keep) — Squad's own diff fills what
                        the draft missed — and the card shows «رح نشيل: …» /
                        «رح نغيّر: …». Nothing runs before the owner approves it.

No ids and no typed commands in the cards; Arabic for an Arabic owner.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from initiatives import store
from observability.logging import get_logger

log = get_logger(__name__)

STATE_KEY = "decision_change"           # charter_json key
CHARTER_CAT = "scope_rule"
KEY_PREFIX = "change:"
DTYPE_ARCH = "technical_approach"
DTYPE_RULE = "scope_change"
MAX_PICK = 14          # 6 architecture topics + the sheet rules (Slack: ≤ 25 buttons)
DECISION_WORDS = ("decision", "decisions", "قرار", "القرار", "قرارات", "القرارات")

_AR_TOPICS = (
    (r"قاعد[ةه] (ال)?بيانات|الداتا ?بيس|داتابيز|database", "database"),
    (r"الوصول|البيانات الموجودة|الأنظمة الموجودة|data ?access|api", "data_access"),
    (r"اللغة|الفريم ?ورك|framework|اللغه|الستاك|stack", "language_framework"),
    (r"الاستضافة|النشر|hosting|deploy", "hosting"),
    (r"الدخول|الصلاحيات|التوثيق|auth|login", "auth"),
    (r"الدمج|الربط|integration", "integration"),
)
_READ_ONLY_Q = re.compile(r"(read[- ]?only|readonly|للقراءة|قراءة فقط|المشاريع الأم|الأم|parent)",
                          re.I)
_CAT_RX = {
    "database": re.compile(r"(\bdb\b|database|dbcontext|ef ?core|entity framework|migration|"
                           r"\btables?\b|schema|sql|قاعدة بيانات|قاعدة البيانات|جدول|بيانات خاصة)",
                           re.I),
    "data_access": re.compile(r"(dbcontext|database|repository|ef ?core|connection string|"
                              r"migration|\btables?\b|قاعدة بيانات|قاعدة البيانات|جدول)", re.I),
    "integration": re.compile(r"(integrat|module|embed|دمج|وحدة)", re.I),
    "auth": re.compile(r"(auth|token|login|توكن|تسجيل|دخول)", re.I),
    "hosting": re.compile(r"(deploy|docker|hosting|\bci\b|pipeline|نشر|استضافة)", re.I),
    "language_framework": re.compile(r".", re.S),
}
_REWORK_SPEC_RX = re.compile(
    r"(\b(remov\w*|delet\w*|drop\w*|revert\w*|replac\w*|switch\w*|migrat\w* (away|off)|"
    r"rewrit\w*|swap\w*)\b|شيل|نشيل|احذف|حذف|إزالة|ازالة|استبدال|استبدل|بدّل|تبديل|"
    r"تغيير|إعادة كتابة)", re.I)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(s: str, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# ── what can be changed ─────────────────────────────────────────────────

def label_of(item: dict, lang: str) -> str:
    from initiatives import architecture  # noqa: PLC0415
    if item.get("kind") == "charter":
        return _t("Rule: ", "قاعدة: ", lang) + _clip(item.get("text") or "", 40)
    return architecture.label(item.get("cat") or "", lang)


def items_from_rows(rows: list) -> list:
    """Active decision rows → changeable items [{id, kind, cat, text}]. PURE."""
    from initiatives import architecture  # noqa: PLC0415
    out = []
    for r in rows or []:
        snap = r.get("raci_snapshot") or {}
        snap = snap if isinstance(snap, dict) else (store._load(snap) or {})
        if r.get("subject_kind") == "architecture":
            cat, _ok, text = architecture.decision_text({**r, "raci_snapshot": snap})
            if not cat:
                continue
            out.append({"id": int(r["id"]), "kind": "arch", "cat": cat, "text": text[:600]})
        elif r.get("decision_type") == "charter_item":
            out.append({"id": int(r["id"]), "kind": "charter", "cat": CHARTER_CAT,
                        "text": str(r.get("title") or "")[:600]})
    return out


def changeable(tenant_id: str, iid: str) -> list:
    rows = store._db().fetch_all(
        "SELECT id, decision_type, subject_kind, subject_key, title, outcome, raci_snapshot "
        "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND status = 'active' "
        "AND (subject_kind = 'architecture' OR decision_type = 'charter_item') ORDER BY id",
        (tenant_id, iid)) or []
    return items_from_rows(rows)


def _toks(s: str) -> set:
    out = set()
    for w in re.findall(r"[A-Za-z0-9\u0600-\u06ff]{3,}", (s or "").lower()):
        out.add(w[2:] if w.startswith("ال") and len(w) > 4 else w)
    return out


def match(items: list, query: str) -> list:
    """The changeable items a typed topic names (best first). PURE."""
    from initiatives import architecture  # noqa: PLC0415
    q = " ".join((query or "").split()).strip()
    if not q:
        return []
    m = re.search(r"#\s*(\d{1,9})\b", q) or re.fullmatch(r"(\d{1,9})", q)
    if m:
        hit = [i for i in items if i["id"] == int(m.group(1))]
        if hit:
            return hit
    cats = set()
    t = architecture.topic_of(q, "")
    if t:
        cats.add(t)
    for rx, cat in _AR_TOPICS:
        if re.search(rx, q, re.I):
            cats.add(cat)
    scored = []
    qt = _toks(q)
    for it in items:
        s = 0.0
        if it["cat"] in cats:
            s += 3
        if it["kind"] == "charter" and _READ_ONLY_Q.search(q) and \
                ent_read_only(it["text"]):
            s += 3
        shared = qt & _toks(it["text"] + " " + label_of(it, "en") + " " + label_of(it, "ar"))
        s += len(shared) * 0.6 + sum(0.4 for w in shared if len(w) >= 5)
        if s >= 1.2:
            scored.append((s, it))
    scored.sort(key=lambda x: (-x[0], x[1]["id"]))
    if scored and len(scored) > 1 and scored[0][0] >= scored[1][0] + 2:
        return [scored[0][1]]
    return [it for _s, it in scored]


def ent_read_only(text: str) -> bool:
    from initiatives import entities as ent  # noqa: PLC0415
    return bool(ent._READ_ONLY_RX.search(text or ""))


def wants_decision(note: str) -> tuple:
    """'/project change <project> قرار قاعدة البيانات' → (True, 'قاعدة البيانات')."""
    s = (note or "").strip()
    first, _, rest = s.partition(" ")
    if first.lower().strip(":،,") in DECISION_WORDS:
        return True, rest.strip()
    return False, s


# ── reopen ───────────────────────────────────────────────────────────────

def _state(ini: dict) -> dict:
    cj = ini.get("charter_json") or {}
    cj = cj if isinstance(cj, dict) else (store._load(cj) or {})
    st = cj.get(STATE_KEY)
    return dict(st) if isinstance(st, dict) else {}


def _save_state(tenant_id: str, iid: str, st: dict) -> None:
    store.save_charter_key(tenant_id, iid, STATE_KEY, st)


def open_change(tenant_id: str, iid: str, decision_id: int) -> Optional[dict]:
    return store._db().fetch_one(
        "SELECT id FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
        "status = 'proposed' AND subject_kind = 'architecture' AND subject_key LIKE %s LIMIT 1",
        (tenant_id, iid, f"{KEY_PREFIX}{int(decision_id)}:%"))


def card_texts(item: dict, *, paused: bool, lang: str) -> dict:
    """The reopened decision's short card (≤ 6 lines). PURE."""
    cur = _clip(item.get("text") or "", 300)
    en = "\n".join(x for x in (
        f"You asked to change this decision. Now: «{cur}»",
        "What should it be now? ✏️ Change it and write the new decision — or ✅ OK keeps it "
        "as it is.",
        ("⏸️ I paused the project until you answer. Right after the last answer I prepare a "
         "new plan that says what will be removed and what will change in the work already "
         "done." if paused else "")) if x)
    ar = "\n".join(x for x in (
        f"طلبت تغيّر هالقرار. هلّق هو: «{cur}»",
        "شو بدك يكون هلّق؟ ✏️ غيّر واكتب القرار الجديد — أو ✅ موافق ليضل متل ما هو.",
        ("⏸️ وقّفت المشروع لحتى تجاوب. بعد آخر جواب مباشرة بجهّزلك خطة جديدة بتقلّك شو رح "
         "ينشال وشو رح يتغيّر من الشغل اللي خلص." if paused else "")) if x)
    return {"en": en, "ar": ar,
            "label_en": "🔁 " + label_of(item, "en"), "label_ar": "🔁 " + label_of(item, "ar"),
            "details_en": f"🔁 {label_of(item, 'en')}\n\nCurrent decision:\n{item.get('text')}",
            "details_ar": f"🔁 {label_of(item, 'ar')}\n\nالقرار الحالي:\n{item.get('text')}"}


async def reopen(tenant_id: str, ini: dict, decision_id: int, actor: dict, *,
                 source: str = "command", lang: str = "") -> dict:
    """Reopen ONE approved decision (see module doc). Raises store.StoreError
    (project_archived / not_changeable:<status> / not_accountable /
    decision_not_changeable). {question_id, paused, already}."""
    from initiatives import approvals, architecture, control  # noqa: PLC0415
    iid = ini["id"]
    status = ini.get("status") or ""
    if control.is_archived(ini):
        raise store.StoreError("project_archived")
    if control.is_ended(ini) or status == "done":
        raise store.StoreError(f"not_changeable:{status}")
    if not control.may_control(tenant_id, ini, actor):
        raise store.StoreError("not_accountable")
    item = next((i for i in changeable(tenant_id, iid) if i["id"] == int(decision_id)), None)
    if not item:
        raise store.StoreError("decision_not_changeable")
    lang = lang or architecture.project_lang(ini)
    already = open_change(tenant_id, iid, item["id"])
    if already:
        return {"already": True, "question_id": int(already["id"]), "paused": status == "paused",
                "label": label_of(item, lang)}
    paused_now = False
    if status != "paused" and status in control.LIVE:
        await control.pause(tenant_id=tenant_id, initiative_id=iid, actor=actor,
                            reason=f"changing a decision: {label_of(item, 'en')}",
                            source="decision_change", notify=False)
        paused_now = True
    with store._db().get_cursor() as cur:
        rid = store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=iid, decision_type="decision_reopen",
            title=f"Decision reopened: {label_of(item, 'en')}"[:300],
            body={"reopened": item["id"], "kind": item["kind"], "cat": item["cat"],
                  "old": item["text"], "source": source, "paused": paused_now},
            source=f"decision_change:{source}",
            snapshot={"actor": actor.get("id"), "role": actor.get("role") or "",
                      "system": bool(actor.get("system")),
                      "on_behalf_of": actor.get("on_behalf_of") or ""},
            status="active", decided_by=actor.get("id"), outcome=f"reopened #{item['id']}")
    c = card_texts(item, paused=True, lang=lang)
    snap = {"arch": {"cat": item["cat"], "texts": [item["text"]], "evidence": [], "idx": [],
                     "forced": False, "stage": "change", "recommended": item["text"][:600],
                     "reopened": item["id"], "reopen_decision": rid, "kind": item["kind"]},
            "q": {"en": c["en"], "ar": c["ar"], "lang": lang, "v": 2,
                  "label_en": c["label_en"], "label_ar": c["label_ar"],
                  "details_en": c["details_en"][:12000], "details_ar": c["details_ar"][:12000]}}
    fresh = store.get(tenant_id, iid) or ini
    st = _state(fresh)
    if not st.get("active"):
        st = {"active": True, "started_at": _now(), "by": actor.get("id"), "items": []}
    qid = await approvals.ask_open_question(
        tenant_id=tenant_id, initiative=fresh, question=c["en"],
        decision_type=DTYPE_RULE if item["kind"] == "charter" else DTYPE_ARCH,
        asked_by="owner_change", lang=lang, subject_kind="architecture",
        subject_key=f"{KEY_PREFIX}{item['id']}:{item['cat']}", question_ar=c["ar"],
        snapshot_extra=snap)
    st["items"] = [i for i in st.get("items") or [] if i.get("old") != item["id"]] + [{
        "old": item["id"], "question": qid, "kind": item["kind"], "cat": item["cat"],
        "label_en": label_of(item, "en"), "label_ar": label_of(item, "ar"),
        "old_text": item["text"][:600], "answered": False}]
    _save_state(tenant_id, iid, st)
    log.info("project_decision_reopened", tenant_id=tenant_id, initiative_id=iid,
             decision_id=item["id"], question_id=qid, actor=actor.get("id"),
             paused=paused_now, source=source)
    return {"question_id": qid, "paused": paused_now or status == "paused", "already": False,
            "label": label_of(item, lang), "reopen_id": rid}


def reopened_text(ini: dict, res: dict, lang: str) -> str:
    name = ini.get("name") or ""
    lab = res.get("label") or ""
    if res.get("already"):
        return _t(f"🔁 «{lab}» is already open for your new answer — it's the card above.",
                  f"🔁 «{lab}» مفتوح أصلاً لجوابك الجديد — هو البطاقة اللي فوق.", lang)
    return _t(f"🔁 «{lab}» is open again and '{name}' is paused. Answer on the card — one "
              "question at a time.",
              f"🔁 فتحت «{lab}» من جديد ووقّفت «{name}». جاوب عالبطاقة — سؤال واحد كل مرة.",
              lang)


def refusal_text(err: str, lang: str) -> str:
    if err == "decision_not_changeable":
        return _t("🔁 I couldn't find that decision among the approved ones.",
                  "🔁 ما لقيت هالقرار بين القرارات المعتمدة.", lang)
    if err.startswith("not_changeable:"):
        return _t("🔁 This project has ended — its decisions can't change any more.",
                  "🔁 هالمشروع انتهى — ما عاد في مجال تتغيّر قراراته.", lang)
    return ""


# ── the answer ───────────────────────────────────────────────────────────

def on_answered(*, tenant_id: str, initiative_id: str, question: dict, answer: str,
                accepted: bool) -> dict:
    """architecture.on_answer for a 'change:' card: the old decision is
    superseded by this one. Never raises."""
    try:
        from security.secret_redactor import redact_text  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        arch = snap.get("arch") or {}
        old = int(arch.get("reopened") or str(question.get("subject_key") or "").split(":")[1])
        qid = int(question["id"])
        verb = "kept" if accepted else "changed"
        store._db().execute("UPDATE decision_log SET supersedes_id = %s, updated_at = now() "
                            "WHERE id = %s AND tenant_id = %s", (old, qid, tenant_id))
        store._db().execute(
            "UPDATE decision_log SET status = 'superseded', outcome = %s, updated_at = now() "
            "WHERE id = %s AND tenant_id = %s AND initiative_id = %s AND status = 'active'",
            (redact_text(f"superseded by #{qid} — {verb} by the decision-maker")[:300], old,
             tenant_id, initiative_id))
        ini = store.get(tenant_id, initiative_id) or {}
        st = _state(ini)
        for it in st.get("items") or []:
            if int(it.get("old") or 0) == old:
                it.update(answered=True, changed=not accepted, new_id=qid,
                          new_text=(it.get("old_text") if accepted else answer.strip())[:600])
        if st:
            _save_state(tenant_id, initiative_id, st)
        log.info("project_decision_changed", tenant_id=tenant_id, initiative_id=initiative_id,
                 old=old, new=qid, changed=not accepted)
        return {"superseded": old, "changed": not accepted}
    except Exception as e:
        log.warning("project_decision_change_answer_failed", initiative_id=initiative_id,
                    error=str(e)[:300])
        return {}


def merged_work(tenant_id: str, iid: str) -> list:
    """Every merged step of the project's CURRENT plan (before a replan
    abandons it): [{title, repo, brief, prs}]."""
    from initiatives import plan_store  # noqa: PLC0415
    out = []
    for m in plan_store.tree(tenant_id, iid):
        for s in m.get("specs") or []:
            if s.get("status") == "merged":
                out.append({"title": s.get("title") or "", "repo": s.get("repo") or "",
                            "brief": _clip(s.get("brief") or "", 600),
                            "prs": [str(u).rsplit("/", 1)[-1] for u in s.get("pr_urls") or []]})
    return out


def rework_candidates(changed: list, merged: list) -> list:
    """Squad's own diff: the merged steps a changed decision touches (titles,
    work order). PURE."""
    from initiatives import entities as ent  # noqa: PLC0415
    rxs = [_CAT_RX[c["cat"]] for c in changed if c.get("cat") in _CAT_RX]
    words: set = set()
    repos_named: list = []
    for c in changed:
        txt = f"{c.get('old_text') or ''} {c.get('new_text') or ''}"
        if c.get("cat") == CHARTER_CAT or str(c.get("cat") or "").startswith(ent.REUSE_PREFIX):
            words |= set(ent.nouns(txt))
            repos_named += [m.get("repo") for m in merged if m.get("repo")
                            and ent.repo_mentioned(txt, m["repo"])]
    out = []
    for m in merged:
        blob = f"{m.get('title')} {m.get('brief')}"
        # a repo's own name is no evidence ('FunnelsBack' names every step there)
        own = set(ent.nouns(ent.strip_repo(blob, m.get("repo") or "")))
        if any(rx.search(blob) for rx in rxs) or (words and own & words) \
                or m.get("repo") in repos_named:
            out.append(m["title"])
    return out


def _referenced(title: str, blob: str) -> bool:
    t = _toks(title)
    if not t:
        return False
    if title.strip() and title.strip() in blob:
        return True
    return len(t & _toks(blob)) >= max(1, round(0.6 * len(t)))


def rework_problems(plan: dict, candidates: list) -> list:
    """Plan errors when merged work affected by a changed decision is not
    accounted for. PURE."""
    if not candidates:
        return []
    rw = plan.get("rework") or {}
    blob = " ".join(str(x) for k in ("remove", "change", "keep") for x in rw.get(k) or [])
    errs = []
    missing = [c for c in candidates if not _referenced(c, blob)]
    if missing:
        errs.append("rework must say what happens to each merged step the changed decisions "
                    "affect (remove / change / keep): " + "; ".join(missing[:8]))
    if rw.get("remove") or rw.get("change"):
        first = next((m for f in plan.get("features") or [] for m in f.get("milestones") or []
                      if m.get("specs")), None)
        specs = (first or {}).get("specs") or []
        if not any(_REWORK_SPEC_RX.search(f"{s.get('title')} {s.get('brief')}") for s in specs):
            errs.append("milestone 1 must start with the specs that remove / replace the merged "
                        "work listed in rework")
    return errs


def apply_rework(plan: dict, candidates: list) -> list:
    """Whatever the draft still misses goes to rework.change (Squad's diff —
    the owner always sees it on the card). Mutates plan; returns the added. PURE."""
    if not candidates:
        return []
    rw = plan.setdefault("rework", {"remove": [], "change": [], "keep": []})
    for k in ("remove", "change", "keep"):
        rw.setdefault(k, [])
    blob = " ".join(str(x) for k in ("remove", "change", "keep") for x in rw[k])
    added = [c for c in candidates if not _referenced(c, blob)]
    rw["change"] += added
    return added


def change_block(st: dict) -> str:
    """The plan prompt's CHANGE CONTEXT. PURE."""
    if not (st or {}).get("active"):
        return ""
    ch = [i for i in st.get("items") or [] if i.get("changed")]
    if not ch:
        return ""
    lines = ["CHANGED DECISIONS (the decision-maker changed these mid-project — they OVERRIDE "
             "the project sheet and every older decision; never plan against them):"]
    lines += [f"- {i.get('label_en')}: was «{_clip(i.get('old_text'), 300)}» → now "
              f"«{_clip(i.get('new_text'), 400)}»" for i in ch]
    merged = st.get("merged") or []
    if merged:
        lines.append("WORK ALREADY MERGED FROM THE PREVIOUS PLAN (it is in the repos now):")
        lines += [f"- [{m.get('repo')}] {m.get('title')}" + (f" (PR {', '.join(m['prs'])})"
                                                             if m.get("prs") else "")
                  + (f" — {_clip(m.get('brief'), 240)}" if m.get("brief") else "")
                  for m in merged[:30]]
    cand = st.get("candidates") or []
    if cand:
        lines.append("Squad's diff — merged steps the changed decisions most likely affect: "
                     + "; ".join(cand[:12]))
    lines.append(
        "REWORK RULE: return \"rework\": {\"remove\": [], \"change\": [], \"keep\": []} naming "
        "EVERY merged step above that the changed decisions affect (remove = take that code "
        "out, change = rewrite it to the new decision, keep = still valid as it is), in the "
        "customer's language. Milestone 1 must START with one spec per remove / change item "
        "(e.g. 'Remove the module's own DbContext and Funnels migration', 'Rewrite create/list "
        "funnels to call the existing API'), then the new work. If the new approach needs "
        "endpoints the existing system lacks, plan them as specs in THAT system's repo — only "
        "when an active decision allows changing it.")
    return "\n".join(lines)


async def after_answers(tenant_id: str, iid: str, user_id: str) -> dict:
    """The LAST reopened decision is answered → resume or replan. Never raises."""
    try:
        from initiatives import control, notify, question_queue  # noqa: PLC0415
        if question_queue.open_rows(tenant_id, iid):
            return {"waiting": True}      # one question at a time — the next is on screen
        ini = store.get(tenant_id, iid) or {}
        st = _state(ini)
        if not st.get("active") or any(not i.get("answered") for i in st.get("items") or []):
            return {"waiting": bool(st.get("active"))}
        user = store.get_user(user_id, tenant_id) or {"id": user_id, "tenant_id": tenant_id}
        name = ini.get("name") or iid
        changed = [i for i in st.get("items") or [] if i.get("changed")]
        if ini.get("status") != "paused":
            st["active"] = bool(changed)
            _save_state(tenant_id, iid, st)
            return {"not_paused": True}
        if not changed:
            st.update(active=False, closed_at=_now(), outcome="kept")
            _save_state(tenant_id, iid, st)
            res = await control.resume(tenant_id=tenant_id, initiative_id=iid, actor=user,
                                       source="decision_change")
            await notify.send(tenant_id, user,
                              f"✅ Project '{name}': no decision changed — it continues as it was.",
                              f"✅ مشروع «{name}»: ما تغيّر ولا قرار — بيكمّل متل ما كان.",
                              kind="architecture", initiative_id=iid)
            return {"resumed": bool(res.get("resumed")), "changed": 0}
        before = control.last_pause(tenant_id, iid).get("status_before") or "planning"
        merged = merged_work(tenant_id, iid)
        st.update(merged=merged, candidates=rework_candidates(changed, merged),
                  answered_at=_now(), status_before=before)
        _save_state(tenant_id, iid, st)
        if before == "executing":
            res = await control.resume(tenant_id=tenant_id, initiative_id=iid, actor=user,
                                       replan=True, source="decision_change",
                                       note=change_note(st))
        else:
            from initiatives import gates, plan_store  # noqa: PLC0415
            pend = plan_store.pending(tenant_id, iid, ("plan_approval",))
            if pend:
                await gates.withdraw_plan(tenant_id, iid, int(pend["id"]),
                                          reason="a decision changed")
            res = await control.resume(tenant_id=tenant_id, initiative_id=iid, actor=user,
                                       source="decision_change")
        await notify.send(
            tenant_id, user,
            f"🗺️ Project '{name}': your new decisions are saved. I'm preparing a new plan now — "
            f"it lists what will be removed and what will change in the work already merged. "
            f"Nothing runs before you approve it.",
            f"🗺️ مشروع «{name}»: انحفظت قراراتك الجديدة. عم جهّز خطة جديدة هلّق — بتقلّك شو رح "
            f"ينشال وشو رح يتغيّر من الشغل اللي اندمج. ما في شي بيمشي قبل ما تعتمدها.",
            kind="architecture", initiative_id=iid)
        log.info("project_decision_change_replan", tenant_id=tenant_id, initiative_id=iid,
                 changed=len(changed), merged=len(merged),
                 candidates=len(st.get("candidates") or []), before=before)
        return {"replan": True, "changed": len(changed), "result": {
            k: v for k, v in (res or {}).items() if k in ("resumed", "replan", "status_after")}}
    except Exception as e:
        log.warning("project_decision_change_followup_failed", initiative_id=iid,
                    error=str(e)[:300])
        return {}


def change_note(st: dict) -> str:
    ch = [i for i in st.get("items") or [] if i.get("changed")]
    return ("Decisions changed by the decision-maker (binding, override the sheet): "
            + "; ".join(f"{i.get('label_en')}: {_clip(i.get('new_text'), 300)}" for i in ch))[:1500]


def close_round(tenant_id: str, ini: dict) -> None:
    """The new plan was approved: the change round is done."""
    try:
        st = _state(ini)
        if st.get("active"):
            st.update(active=False, closed_at=_now(), outcome="replanned")
            _save_state(tenant_id, ini["id"], st)
    except Exception as e:
        log.warning("project_decision_change_close_failed", initiative_id=ini.get("id"),
                    error=str(e)[:200])


def state_of(ini: dict) -> dict:
    return _state(ini or {})


# ── cards (chat/ui kind 'decision_change') ──────────────────────────────

def pick_card(origin: Any, ini: dict, items: list, *, head: str = "") -> dict:
    """🔁 Which decision? — one button per approved decision (≤ 8)."""
    from chat import ui  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    lang = origin.lang
    # architecture topics first, then the sheet rules; the buttons carry the
    # labels — the body stays two lines (🔎 is on each reopened card)
    shown = sorted(items, key=lambda i: (i.get("kind") != "arch", i["id"]))[:MAX_PICK]
    lines = [head or _t(f"🔁 {ini.get('name')}: which decision do you want to change?",
                        f"🔁 {ini.get('name')}: أيّا قرار بدك تغيّر؟", lang),
             _t("I pause the project while you decide; nothing changes until you answer.",
                "بوقّف المشروع وإنت عم تقرر؛ ما بيتغيّر شي قبل ما تجاوب.", lang)]
    btns = [Button(f"d{it['id']}", "🔁 " + _clip(label_of(it, lang), 26)) for it in shown]
    return ui.make(origin, "decision_change", "\n".join(lines), btns,
                   {"iid": ini["id"], "ids": [it["id"] for it in shown]})


def closed_card_option(lang: str) -> dict:
    from dataclasses import asdict  # noqa: PLC0415

    from chat import cards  # noqa: PLC0415
    return asdict(cards.localize_buttons([cards.CHANGE_DECISION_BUTTON], lang)[0])


async def ui_do(here: Any, user: dict, data: dict, key: str) -> str:
    """A click on a 'decision_change' card (pick list / 🔁 on a decided card)."""
    iid = data.get("iid") or ""
    ini = store.get(here.tenant_id, iid) if iid else None
    lang = here.lang
    if not ini:
        return _t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    did = 0
    if key == "reopen":
        did = int(data.get("decision_id") or 0)
    elif key.startswith("d") and key[1:].isdigit() and int(key[1:]) in (data.get("ids") or []):
        did = int(key[1:])
    if not did:
        return _t("OK.", "تمام.", lang)
    try:
        res = await reopen(here.tenant_id, ini, did, user, source="button", lang=lang)
    except store.StoreError as e:
        log.info("project_decision_reopen_refused", tenant_id=here.tenant_id, error=str(e)[:80])
        from commands.handlers.project import _refusal  # noqa: PLC0415
        return refusal_text(str(e), lang) or _refusal(str(e), lang)
    return reopened_text(ini, res, lang)


async def offer_on_closed(tenant_id: str, a: dict, user: dict, lang: str, line: str) -> bool:
    """A decided architecture card keeps a 🔁 Change decision button under its
    outcome line (a ui action of the decider). Never raises."""
    try:
        from chat import actions, repo, ui  # noqa: PLC0415
        did = int(a.get("decision_id") or 0)
        iid = a.get("initiative_id") or ""
        dec = store.get_decision(tenant_id, did) if did else None
        if not dec or dec.get("subject_kind") != "architecture" or dec.get("status") != "active":
            return False
        if str(dec.get("subject_key") or "").startswith("step:"):
            return False
        import channels as _channels  # noqa: PLC0415
        deliveries = [d for d in a.get("deliveries_json") or []
                      if d.get("channel") and _channels.adapter_for(d["channel"]) is not None
                      and _channels.capability(d["channel"], "person_chat")]
        if not deliveries:
            return False
        opt = closed_card_option(lang)
        origin = ui.Origin(tenant_id, user["id"], deliveries[0]["channel"],
                           user["id"], deliveries[0].get("chat_id") or "", lang)
        body = (a.get("subject_json") or {}).get("body") or ""
        aid = repo.create_action(
            tenant_id=tenant_id, actor_user_id=user["id"], kind="decision_change",
            initiative_id="", decision_id=None, options=[opt],
            subject={"body": body[:6000], "lang": lang, "origin": origin.as_dict(),
                     "ui": {"iid": iid, "decision_id": did}})
        for d in deliveries:
            repo.add_delivery(aid, {**d, "ui": True})
        n = await actions.update_copies(
            tenant_id, [{"id": aid, "options_json": [opt], "subject_json": {"body": body},
                         "deliveries_json": deliveries}], status=line, options=[opt])
        log.info("project_decision_change_offered", tenant_id=tenant_id, decision_id=did,
                 action_id=aid, copies=n)
        return bool(n)
    except Exception as e:
        log.warning("project_decision_change_offer_failed", tenant_id=tenant_id,
                    error=str(e)[:200])
        return False
