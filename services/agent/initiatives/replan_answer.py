"""initiatives/replan_answer.py — an owner answer that CONTRADICTS a plan assumption
re-plans the affected steps (2026-11-03, owner, card #442, project ini_677e5dfb8a).

What went wrong: card #442 asked whether «the funnel owner's course list comes from Python
Backend V2 (no documented API …)». Alex answered «موجود في V1» (the courses already exist in
Backend V1). assumption_check.on_answer appended "→ موجود في V1" to the UNCHANGED brief of the
step «Define the V1 course catalog port and its HTTP adapter to Python Backend V2», and Squad
built exactly the V2 adapter (acmev1 PR #80). The answer was never interpreted, the code
index was never asked where courses live in V1, and the plan was never changed.

Now:

  start()   — an answer to a plan-assumption card that is not a plain confirmation (yes / صح /
              correct …): the not-done steps of the goals the assumption impacts are HELD at
              once (step_bounds dependants hold, question "replan:<card>") and the work is
              queued on the assumption row (raci_snapshot.replan, state 'pending'). Nothing is
              appended to any brief.
  advance() — the project tick (durable, one at a time): (a) an LLM reads the answer against
              the assumption (a confirmation after all → the old behaviour, hold released);
              (b) Squad's code index (project_atlas — classes, tables, endpoints, functions)
              is searched for what the owner points to; (c) the affected steps are re-planned
              (rewrite brief / title, drop the pointless ones, keep the rest) — validated: a
              rewrite never equals the old brief with the answer appended; (d) ONE card
              «غيّرت الخطة حسب جوابك:» with before → after per step and ✅ موافق / ✏️ تعديل.
              The index can't find it → ONE concrete follow-up question (which class /
              endpoint), nothing is built.
  on_answer() — ✅ applies the re-plan (briefs/titles/deps rewritten, dropped steps skipped,
              re-planned steps with a PR are superseded: the janitor closes the old PR when
              the new one opens; a dropped step's PR is closed by the janitor without a
              replacement), the hold is released, the project ticks. ✏️ <text> = another
              round with the owner's words (max ROUNDS rounds in all — never a loop).

Never raises from the hooks.
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

SUBJECT = "replan"
SNAP = "replan"            # on the assumption row
CARD_SNAP = "replan_diff"  # on the plan-diff card
FOLLOW_SNAP = "replan_followup"
ROUNDS = 4
RUNNING_STALE_S = 15 * 60
DONE = ("merged", "skipped")
RUNNING = ("dispatched", "executing")
EV_PROPOSED = "replan_proposed"
EV_APPLIED = "replan_applied"

_CONFIRM_RX = re.compile(
    r"^\s*(yes|yep|yeah|yup|correct|right|true|ok|okay|sure|confirm(ed)?|exactly|that'?s right|"
    r"✅|👍|صح|صحيح|اي|إي|ايه|إيه|أيوه|ايوه|ايوا|نعم|مزبوط|مظبوط|تمام|اكيد|أكيد|موافق|بالضبط|"
    r"هيك|هيك هو)\s*[.!✅👍]*\s*$", re.I)
_APPROVE_RX = re.compile(r"^\s*(ok|okay|yes|approve[d]?|go|✅.*|موافق.*|تمام|اعتمد|يلا|ماشي)"
                         r"\s*[.!]*\s*$", re.I)


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("replan_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def plain_confirm(answer: str) -> bool:
    """PURE. yes / صح / correct … and nothing else."""
    return bool(_CONFIRM_RX.match(answer or ""))


def approves(answer: str) -> bool:
    return bool(_APPROVE_RX.match(answer or ""))


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def _load(v) -> dict:
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v) if v else {}
    except Exception as e:  # noqa: BLE001
        log.debug("replan_load_failed", error=str(e)[:120])
        return {}


# ── PURE: which steps, the hold key, validation, the card ─────────────────

def affected(steps: list, milestone_ids: list) -> list:
    """PURE. Not-done steps of the impacted goals (all goals when none recorded)."""
    mids = {int(m) for m in milestone_ids or []}
    return [s for s in steps or [] if s.get("status") not in DONE
            and (not mids or int(s.get("phase_id") or 0) in mids)]


def hold_key(question_id) -> str:
    return f"replan:{question_id}"


def held_now(steps: list) -> set:
    """Step ids under an OPEN re-plan hold (their PR checks / cards wait). Never raises."""
    try:
        from initiatives import step_bounds  # noqa: PLC0415
        return {int(i) for h in step_bounds.open_holds(steps)
                if str(h.get("question") or "").startswith("replan:") for i in h.get("held") or []}
    except Exception as e:  # noqa: BLE001
        log.debug("replan_held_now_failed", error=str(e)[:120])
        return set()


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def validate(prop: dict, aff: list, answer: str = "") -> list:
    """PURE. Problems of an LLM re-plan ([] = usable)."""
    errs: list = []
    by_id = {int(s["id"]): s for s in aff}
    steps = prop.get("steps") or []
    if not prop.get("found"):
        f = prop.get("followup") or {}
        if not (str(f.get("ar") or "").strip() or str(f.get("en") or "").strip()):
            errs.append("found=false needs a concrete followup question")
        return errs
    changed = 0
    for x in steps:
        try:
            sid = int(x.get("id"))
        except Exception as e:  # noqa: BLE001
            log.debug("replan_validate_bad_id", error=str(e)[:80])
            errs.append(f"step id {x.get('id')!r} is not a number")
            continue
        if sid not in by_id:
            errs.append(f"step {sid} is not one of the affected steps")
            continue
        act = str(x.get("action") or "keep").lower()
        if act not in ("keep", "rewrite", "drop"):
            errs.append(f"step {sid}: action must be keep / rewrite / drop")
            continue
        old = by_id[sid]
        if act == "rewrite":
            nb = str(x.get("brief") or "").strip()
            ob = str(old.get("brief") or "").strip()
            if len(nb) < 40:
                errs.append(f"step {sid}: the rewritten brief is empty / too short")
            elif _norm(nb) == _norm(ob) or (ob and _norm(nb).startswith(_norm(ob)[:400])):
                errs.append(f"step {sid}: the brief is the old one (with the answer appended) — "
                            "rewrite it so it says what to use")
            changed += 1
        elif act == "drop":
            if not str(x.get("why") or x.get("why_ar") or "").strip():
                errs.append(f"step {sid}: a dropped step needs why")
            changed += 1
    if not changed:
        errs.append("nothing changed although the owner's answer contradicts the assumption")
    return errs


def diff_rows(prop: dict, aff: list) -> list:
    """PURE. [{id, action, before, after, why, why_ar}] for the card (changed steps only)."""
    by_id = {int(s["id"]): s for s in aff}
    out = []
    for x in prop.get("steps") or []:
        try:
            sid = int(x.get("id"))
        except Exception as e:  # noqa: BLE001
            log.debug("replan_diff_bad_id", error=str(e)[:80])
            continue
        act = str(x.get("action") or "keep").lower()
        if sid not in by_id or act == "keep":
            continue
        out.append({"id": sid, "action": act, "before": str(by_id[sid].get("title") or ""),
                    "after": str(x.get("title") or by_id[sid].get("title") or ""),
                    "why": str(x.get("why") or ""), "why_ar": str(x.get("why_ar") or x.get("why")
                                                                     or "")})
    return out


def card_texts(prop: dict, aff: list, answer: str, *, project: str = "",
               goal: Optional[int] = None, full: bool = False) -> tuple:
    """(en, ar) — «غيّرت الخطة حسب جوابك:» before → after per step; full = nothing the
    owner reads is cut (owner_clarity). PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    rows = diff_rows(prop, aff)
    out = []
    n110, n160, n220 = (10 ** 6,) * 3 if full else (110, 160, 220)
    for lang in ("en", "ar"):
        ar = lang == "ar"
        what = [cl._t(f"Your answer: «{answer[:n160]}»", f"جوابك: «{answer[:n160]}»", lang)]
        fw = str(prop.get("found_what_ar" if ar else "found_what") or prop.get("found_what")
                 or "").strip()
        if fw:
            what.append(cl._t(f"Found in the code: {fw[:n220]}", f"لقيت بالكود: {fw[:n220]}",
                              lang))
        items = []
        for r in rows[:8]:
            why = (r["why_ar"] if ar else r["why"]).strip()
            b, a = r["before"][:n110], r["after"][:n110]
            if r["action"] == "drop":
                items.append(cl._t(f"❌ Dropped: «{b}»", f"❌ انشالت: «{b}»",
                                   lang) + (f" — {why[:n160]}" if why else ""))
            else:
                items.append(cl._t(f"Before: «{b}»", f"قبل: «{b}»", lang))
                items.append(cl._t(f"After: «{a}»", f"بعد: «{a}»", lang)
                             + (f" — {why[:n160]}" if why else ""))
        if len(rows) > 8:
            items.append(f"… +{len(rows) - 8}")
        out.append(cl.compose(cl.Layout(
            emoji="🧭", lang=lang, project=project, goal=goal,
            title=cl._t("I changed the plan to follow your answer:", "غيّرت الخطة حسب جوابك:", lang),
            what=what, sections=[(cl._t("The steps:", "الخطوات:", lang), items)],
            rec=cl._t("Check the new steps — nothing is built until you answer.",
                      "راجع الخطوات الجديدة — ما ببني شي لحتى تجاوب.", lang))))
    return out[0], out[1]


def followup_texts(prop: dict, answer: str, *, project: str = "",
                   goal: Optional[int] = None, full: bool = False) -> tuple:
    """full (owner_clarity): the question and the owner's words whole, in the card's
    language only, and no "answer with the class / endpoint / table name". PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    f = prop.get("followup") or {}
    out = []
    for lang in ("en", "ar"):
        q = str(f.get(lang) or f.get("en") or f.get("ar") or "").strip()
        if full:
            out.append(cl.compose(cl.Layout(
                emoji="❓", lang=lang, project=project, goal=goal,
                title=cl._t("One more question, in simpler words", "سؤال واحد بكلمات أبسط",
                            lang),
                what=[cl._t(f"Your answer: «{answer}»", f"جوابك: «{answer}»", lang), q],
                rec=cl._t("✏️ Answer in your own words — or say \"you decide\" and I'll go with "
                          "the best fit.", "✏️ جاوب بكلماتك — أو قلّي «قرّر إنت» وبمشي بالأنسب.",
                          lang))))
            continue
        out.append(cl.compose(cl.Layout(
            emoji="❓", lang=lang, project=project, goal=goal,
            title=cl._t("I need one detail to follow your answer", "بدّي تفصيل واحد لطبّق جوابك",
                        lang),
            what=[cl._t(f"Your answer: «{answer[:160]}»", f"جوابك: «{answer[:160]}»", lang),
                  cl._t("I searched the code index and couldn't pin it down — nothing is built "
                        "meanwhile.", "دوّرت بفهرس الكود وما قدرت حدّده — ما عم إبني شي هلّق.",
                        lang), q[:400]],
            rec=cl._t("✏️ Answer with the class / endpoint / table name.",
                      "✏️ جاوب باسم الـclass / الـendpoint / الجدول.", lang))))
    return out[0], out[1]


def _meaning(meaning: dict, named: str) -> str:
    m = str(meaning.get("meaning") or "")
    return m + (f" — the owner points to {named}: it exists THERE; plan around {named}, not around "
                "the system the assumption named" if named else "")


def repo_named(text: str, repos: list) -> str:
    """PURE. The ONE repo the owner's words name by a word only that repo has («موجود في V1» →
    'Acme Backend V1'); '' when none / ambiguous."""
    words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", text or "")}
    toks = {r: {w.lower() for w in re.findall(r"[A-Za-z0-9]+", r)} for r in repos or []}
    hits = []
    for r, ts in toks.items():
        own = ts - set().union(*[t for o, t in toks.items() if o != r]) if len(toks) > 1 else ts
        if own & words:
            hits.append(r)
    return hits[0] if len(hits) == 1 else ""


# ── the code index (Atlas) ────────────────────────────────────────────────

_KIND_RANK = {"class": 0, "db_table": 1, "endpoint": 2, "route": 3, "function": 4}


def locate(tenant_id: str, terms: list, repo: str = "", *, cap: int = 40) -> list:
    """Squad's code index: [{repo, kind, name, file, sig}] for the search terms (read-only,
    bounded). The owner's repo first; other repos only when it has nothing."""
    out: list = []
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        from atlas.tenant_reads import like_escape  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        repos = store.tenant_repos(tenant_id)
        mine = [r["project_id"] for r in repos if repo and r["name"].lower() == repo.lower()]
        passes = [mine, [r["project_id"] for r in repos]] if mine else \
            [[r["project_id"] for r in repos]]
        seen = set()
        with tenant_cursor(tenant_id) as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            for pids in passes:
                for t in [str(x).strip() for x in terms or [] if str(x).strip()][:10]:
                    if len(t) < 3:
                        continue
                    cur.execute(
                        "SELECT repo_name, kind, name, file_path, left(coalesce(signature, ''), 160) "
                        "AS sig FROM project_atlas WHERE tenant_id = %s AND project_id = ANY(%s) "
                        "AND kind = ANY(%s) AND name ILIKE %s ORDER BY (lower(name) = lower(%s)) "
                        "DESC, CASE kind WHEN 'class' THEN 0 WHEN 'db_table' THEN 1 WHEN "
                        "'endpoint' THEN 2 WHEN 'route' THEN 3 ELSE 4 END, length(name) LIMIT 12",
                        (tenant_id, pids, list(_KIND_RANK), f"%{like_escape(t)}%", t))
                    for r in cur.fetchall() or []:
                        k = (r["repo_name"], r["kind"], r["name"], r["file_path"])
                        if k in seen:
                            continue
                        seen.add(k)
                        out.append({"repo": r["repo_name"], "kind": r["kind"], "name": r["name"],
                                    "file": r["file_path"], "sig": r.get("sig") or ""})
                if out:
                    break
    except Exception as e:  # noqa: BLE001
        log.warning("replan_locate_failed", error=str(e)[:200])
    out.sort(key=lambda h: (_KIND_RANK.get(h["kind"], 9), "test" in h["file"].lower(),
                            len(h["name"])))
    return out[:cap]


# ── the LLM passes ────────────────────────────────────────────────────────

SYS_INTERPRET = (
    "You are Squad's planner. The project owner answered a question about an ASSUMPTION of the "
    "plan. Decide if the answer simply confirms the assumption, or corrects / contradicts it. "
    "If it corrects it: say in one plain sentence what the owner means, which repository he "
    "points to (EXACTLY one name from the list, or ''), and give up to 10 search terms for the "
    "code index — class / interface / table / endpoint / service names likely to exist for the "
    "thing he points to (CamelCase and plain words, singular and plural; e.g. Course, Courses, "
    "CourseService, GetCourses). Return JSON only: {\"confirms\": bool, \"meaning\": str, "
    "\"meaning_ar\": str, \"repo\": str, \"search\": [str]}")

SYS_REWRITE = (
    "You are Squad's planner. The owner's answer CONTRADICTS an assumption of the plan. "
    "Re-plan the affected steps of this goal so they follow his answer, using ONLY what Squad's "
    "code index found. Rules: (1) NEVER keep a brief and append the answer — rewrite the brief "
    "so it says exactly what to use (class / interface / endpoint / table + file path from the "
    "index hits) and what not to build; (2) DROP a step that becomes pointless (e.g. an adapter "
    "or client to a system the owner says is not the source) or merge its useful part into "
    "another step (drop it + rewrite the other); (3) unaffected steps are 'keep'; (4) keep the "
    "step ids; titles in the language of the existing titles; (5) never invent classes, "
    "endpoints or URLs that are not in the hits; (6) if the hits do not show the thing the "
    "owner points to, set found=false and write ONE concrete follow-up question asking which "
    "class / endpoint / table it is (name up to 3 candidates from the hits). Return JSON only: "
    "{\"found\": bool, \"found_what\": str, \"found_what_ar\": str, \"steps\": [{\"id\": int, "
    "\"action\": \"keep|rewrite|drop\", \"title\": str, \"brief\": str, \"depends_on\": [str], "
    "\"why\": str, \"why_ar\": str}], \"followup\": {\"en\": str, \"ar\": str} or null}")


def _llm() -> Callable:
    from initiatives import plan as pl  # noqa: PLC0415
    return pl.llm_json


def _steps_block(aff: list, done: list) -> str:
    rows = [{"id": int(s["id"]), "title": s.get("title"), "repo": s.get("repo"),
             "status": s.get("status"), "depends_on": s.get("depends_on") or [],
             "brief": str(s.get("brief") or "")[:1500]} for s in aff]
    return (json.dumps(rows, ensure_ascii=False) + "\nAlready done in this project (context): "
            + json.dumps([s.get("title") for s in done][:40], ensure_ascii=False))


SYS_INTERPRET_CLARITY = (
    " Also return \"intent\": one of \"confirm\", \"contradict\" (he names something "
    "concrete that differs), \"delegate\" (he does not know / leaves it to Squad / asks Squad "
    "to find it in the code itself), \"none\" (he says the thing does not exist / there is "
    "none), \"unclear\" (he did not understand or asks why he is asked).")


def interpret(assumption: str, question: str, answer: str, notes: list, repos: list,
              aff: list, *, llm: Optional[Callable] = None, clarity: bool = False) -> dict:
    llm = llm or _llm()
    prompt = (f"ASSUMPTION: {assumption[:1500]}\nTHE CARD THE OWNER SAW: {question[:1500]}\n"
              f"OWNER'S ANSWER: {answer[:800]}\n"
              + (f"OWNER'S LATER WORDS: {json.dumps(notes[-4:], ensure_ascii=False)}\n" if notes
                 else "")
              + f"REPOSITORIES: {json.dumps(repos, ensure_ascii=False)}\n"
              f"AFFECTED STEPS: {json.dumps([s.get('title') for s in aff], ensure_ascii=False)}")
    return llm(SYS_INTERPRET + (SYS_INTERPRET_CLARITY if clarity else ""), prompt) or {}


SYS_REWRITE_CLARITY = (
    " OVERRIDES rule (6): if the hits do not show it, set found=false and write ONE plain "
    "business question for the owner in everyday words (Arabic in a friendly Levantine "
    "register for \"ar\") — NEVER ask him for a class / endpoint / table / field / file name or "
    "where code lives; those are Squad's to find.")


def rewrite(assumption: str, answer: str, notes: list, meaning: str, hits: list, aff: list,
            done: list, *, llm: Optional[Callable] = None, repair: Optional[list] = None,
            clarity: bool = False) -> dict:
    llm = llm or _llm()
    prompt = (f"ASSUMPTION: {assumption[:1500]}\nOWNER'S ANSWER: {answer[:800]}\n"
              + (f"OWNER'S LATER WORDS (binding): {json.dumps(notes[-4:], ensure_ascii=False)}\n"
                 if notes else "")
              + f"WHAT HE MEANS: {meaning[:400]}\n"
              f"CODE INDEX HITS: {json.dumps(hits, ensure_ascii=False)[:6000]}\n"
              f"AFFECTED STEPS: {_steps_block(aff, done)}")
    if repair:
        prompt += ("\n\nYour previous answer had these problems — return the whole JSON again "
                   "with them fixed:\n- " + "\n- ".join(repair[:6]))
    return llm(SYS_REWRITE + (SYS_REWRITE_CLARITY if clarity else ""), prompt) or {}


# ── state on the assumption row ───────────────────────────────────────────

def _steps(tenant_id: str, iid: str) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    return [s for m in plan_store.tree(tenant_id, iid) or [] for s in m.get("specs") or []]


def _row(tenant_id: str, did: int) -> dict:
    from initiatives import store  # noqa: PLC0415
    return store.get_decision(tenant_id, int(did)) or {}


def _save(tenant_id: str, did: int, st: dict) -> None:
    from initiatives import store  # noqa: PLC0415
    store.update_snapshot(tenant_id, int(did), {SNAP: st})


def start(*, tenant_id: str, initiative_id: str, assumption_id: int, question: dict,
          answer: str, user_id: str, actor: str = "owner", reason: str = "") -> dict:
    """Queue the re-plan + hold the affected steps NOW. {} = not ours (flag off / a plain
    confirmation). Idempotent per question."""
    try:
        if not enabled(tenant_id) or plain_confirm(answer):
            return {}
        row = _row(tenant_id, assumption_id)
        if not row:
            return {}
        snap = row.get("raci_snapshot") or {}
        prev = snap.get(SNAP) or {}
        qid = question.get("id")
        if prev and str(prev.get("question_id")) == str(qid) and prev.get("state") not in (
                None, "", "failed"):
            return {"replan": "already", "state": prev.get("state")}
        mids = [int(x) for x in (snap.get("acheck") or {}).get("milestone_ids") or []]
        steps = _steps(tenant_id, initiative_id)
        aff = affected(steps, mids)
        held = sorted(int(s["id"]) for s in aff)
        if held:
            from initiatives import plan_store, step_bounds  # noqa: PLC0415
            key = hold_key(qid)
            if not any(str(h.get("question") or "") == key for h in step_bounds.open_holds(steps)):
                first = next(s for s in aff if int(s["id"]) == held[0])
                plan_store.event(first["epic_id"], step_bounds.EV_HELD, {
                    "epic_spec": held[0], "how": "replan", "held": held,
                    "spec_id": first.get("spec_id"), "question": key, "actor": actor,
                    "reason": reason or "owner answer contradicted plan assumption — re-planning"})
        st = {"state": "pending", "question_id": qid, "answer": (answer or "")[:800],
              "by": user_id, "actor": actor, "reason": reason[:300], "milestone_ids": mids,
              "held": held, "rounds": 0, "notes": [], "at": time.time()}
        _save(tenant_id, assumption_id, st)
        log.warning("project_replan_queued", tenant_id=tenant_id, initiative_id=initiative_id,
                    assumption=assumption_id, question_id=qid, held=held[:20], actor=actor)
        return {"replan": "queued", "held": held}
    except Exception as e:  # noqa: BLE001
        log.warning("replan_start_failed", error=str(e)[:300])
        return {}


def _pending_rows(tenant_id: str, iid: str) -> list:
    rows = _db().fetch_all(
        "SELECT id, title, raci_snapshot FROM decision_log WHERE tenant_id = %s AND "
        "initiative_id = %s AND decision_type = 'plan_assumption' AND raci_snapshot ? %s "
        "ORDER BY id", (tenant_id, iid, SNAP)) or []
    out = []
    for r in rows:
        snap = _load(r.get("raci_snapshot"))
        st = snap.get(SNAP) or {}
        if st.get("state") in ("pending", "running", "approved"):
            out.append({**r, "raci_snapshot": snap, "st": st})
    return out


def _release(tenant_id: str, iid: str, st: dict, how: str, user_id: str = "system") -> None:
    from initiatives import plan_store, step_bounds  # noqa: PLC0415
    held = [int(i) for i in st.get("held") or []]
    if not held:
        return
    es = plan_store.epic_spec(tenant_id, held[0]) or {}
    if es.get("epic_id"):
        plan_store.event(es["epic_id"], step_bounds.EV_RELEASED, {
            "epic_spec": held[0], "question": hold_key(st.get("question_id")), "by": user_id,
            "how": how, "spec_id": es.get("spec_id")})


def _old_append(tenant_id: str, iid: str, row: dict, st: dict) -> None:
    """A confirmation after all: today's behaviour (the brief carries the confirmed line)."""
    mids = st.get("milestone_ids") or []
    if not mids:
        return
    line = (f"\n\nPlan assumption confirmed by the decision-maker (decision "
            f"#{st.get('question_id')}): «{str(row.get('title') or '')[:300]}» → "
            f"{str(st.get('answer') or '')[:600]}")
    _db().execute("UPDATE epic_specs s SET brief = COALESCE(s.brief, '') || %s, updated_at = now() "
                  "FROM epics e WHERE e.id = s.epic_id AND e.tenant_id = %s AND e.initiative_id = "
                  "%s AND s.phase_id = ANY(%s) AND s.status = 'planned'",
                  (line, tenant_id, iid, mids))


async def advance(tenant_id: str, ini: dict, *, llm: Optional[Callable] = None,
                  send: bool = True) -> dict:
    """The tick: run ONE queued re-plan (or apply an approved one whose steps finished
    running). Never raises."""
    out: dict = {}
    try:
        if not enabled(tenant_id):
            return out
        import asyncio  # noqa: PLC0415
        rows = await asyncio.to_thread(_pending_rows, tenant_id, ini["id"])
        for r in rows:
            st = r["st"]
            if st["state"] == "approved":
                out.update(await asyncio.to_thread(apply, tenant_id, ini["id"], int(r["id"])))
                return out
            if st["state"] == "running" and time.time() - float(st.get("run_at") or 0) < \
                    RUNNING_STALE_S:
                return {"replan": "running"}
            st.update(state="running", run_at=time.time())
            await asyncio.to_thread(_save, tenant_id, int(r["id"]), st)
            res = await _run(tenant_id, ini, r, st, llm=llm, send=send)
            out.update(res)
            return out
    except Exception as e:  # noqa: BLE001
        log.warning("replan_advance_failed", initiative_id=(ini or {}).get("id"), error=str(e)[:300])
    return out


async def _run(tenant_id: str, ini: dict, r: dict, st: dict, *, llm=None, send=True) -> dict:
    import asyncio  # noqa: PLC0415

    from initiatives import store  # noqa: PLC0415
    from initiatives.step_bounds_recheck import card_ctx  # noqa: PLC0415
    iid, did = ini["id"], int(r["id"])
    steps = await asyncio.to_thread(_steps, tenant_id, iid)
    aff = affected(steps, st.get("milestone_ids") or [])
    done = [s for s in steps if s.get("status") in DONE]
    q = store.get_decision(tenant_id, int(st.get("question_id") or 0)) or {}
    qtext = str(((q.get("raci_snapshot") or {}).get("q") or {}).get("ar") or q.get("title") or "")
    repos = [x["name"] for x in store.tenant_repos(tenant_id)]
    notes = list(st.get("notes") or [])
    from initiatives import owner_clarity as oc  # noqa: PLC0415
    clarity = oc.enabled(tenant_id)
    meaning = await asyncio.to_thread(interpret, str(r.get("title") or ""), qtext,
                                      st.get("answer") or "", notes, repos, aff, llm=llm,
                                      clarity=clarity)
    # 2026-11-03 (owner_clarity): a delegation / "it does not exist" read by the LLM settles
    # the point — never a re-plan or a follow-up question
    words = [w for w in [st.get("answer"), *notes] if w]
    ac0 = (r.get("raci_snapshot") or {}).get("acheck") or {}
    if clarity and str(meaning.get("intent") or "") in ("delegate", "none"):
        how = oc.DELEGATE if meaning["intent"] == "delegate" else oc.NONE
        res = await oc.settle(tenant_id, ini, r, how=how, words=words, send=send)
        if res:
            return {"replan": "settled", "clarity": how}
    if meaning.get("confirms") and not notes:
        await asyncio.to_thread(_old_append, tenant_id, iid, r, st)
        await asyncio.to_thread(_release, tenant_id, iid, st, "confirmed")
        st.update(state="confirmed")
        await asyncio.to_thread(_save, tenant_id, did, st)
        _tick(tenant_id, iid, f"replan:{did}:confirmed")
        return {"replan": "confirmed"}
    terms = [str(t) for t in meaning.get("search") or []][:10]
    # the repo the owner NAMES is searched first (2026-11-03: «موجود في V1» → Backend V1, never
    # the planner's premise); else the LLM's reading
    named = repo_named(" ".join([st.get("answer") or ""] + notes), repos)
    if named:
        meaning["repo"] = named
    hits = await asyncio.to_thread(locate, tenant_id, terms, str(meaning.get("repo") or ""))
    prop = await asyncio.to_thread(rewrite, str(r.get("title") or ""), st.get("answer") or "",
                                   notes, _meaning(meaning, named), hits, aff, done,
                                   llm=llm, clarity=clarity)
    errs = validate(prop, aff, st.get("answer") or "")
    if errs:
        prop2 = await asyncio.to_thread(rewrite, str(r.get("title") or ""), st.get("answer") or "",
                                        notes, _meaning(meaning, named), hits, aff, done,
                                        llm=llm, repair=errs, clarity=clarity)
        errs2 = validate(prop2, aff, st.get("answer") or "")
        if not errs2:
            prop, errs = prop2, []
    if errs:
        # never build on a guess: ask ONE concrete question instead
        cands = ", ".join(sorted({h["name"] for h in hits})[:3])
        prop = {"found": False, "followup": {
            "en": "Tell me in your own words what you want for this part of the work?",
            "ar": "قلّي بكلماتك شو بدك بالضبط بهالجزء من الشغل؟"}} if clarity else {
            "found": False, "followup": {
            "en": ("Which class / endpoint / table do you mean" + (f" — {cands}?" if cands
                                                                    else "? (its name or file)")),
            "ar": ("أيّا class / endpoint / جدول بتقصد" + (f" — {cands}؟" if cands
                                                          else "؟ (اسمه أو ملفه)"))}}
    proj, goal = card_ctx(tenant_id, aff[0] if aff else {}, ini)
    rnd = int(st.get("rounds") or 0) + 1
    st.update(rounds=rnd, meaning=meaning, hits=hits[:20], terms=terms)
    if clarity and not prop.get("found") and (
            oc.topic_kind(str(r.get("title") or ""), ac0.get("check")) != oc.BUSINESS
            or rnd > oc.MAX_FOLLOWUPS):
        # a code-level point the index can't pin down is Squad's to settle — never «which
        # class / endpoint / table?» to the owner
        res = await oc.settle(tenant_id, ini, r, how=oc.CODE, words=words, send=send)
        if res:
            return {"replan": "settled", "clarity": oc.CODE}
    if not prop.get("found"):
        en, ar = followup_texts(prop, st.get("answer") or "", project=proj, goal=goal,
                                full=clarity)
        snap = {FOLLOW_SNAP: {"assumption": did, "round": rnd}}
        kind = "followup"
    else:
        en, ar = card_texts(prop, aff, st.get("answer") or "", project=proj, goal=goal,
                            full=clarity)
        snap = {CARD_SNAP: {"assumption": did, "round": rnd}}
        kind = "proposed"
        st["proposal"] = {"found_what": prop.get("found_what"),
                          "found_what_ar": prop.get("found_what_ar"),
                          "steps": [x for x in prop.get("steps") or []][:30],
                          "before": {int(s["id"]): {"title": s.get("title"),
                                                    "brief": s.get("brief"),
                                                    "status": s.get("status")} for s in aff}}
    qid2 = None
    if send:
        from initiatives import approvals  # noqa: PLC0415
        from initiatives.architecture import project_lang  # noqa: PLC0415
        head = ({"en": oc.headline(en, "en"), "ar": oc.headline(ar, "ar")} if clarity
                else None)
        qid2 = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar, asked_by="squad",
            lang=project_lang(ini), subject_kind=SUBJECT, subject_key=f"{did}:{rnd}",
            snapshot_extra=snap, headline=head)
    st.update(state=kind, card_id=qid2)
    await asyncio.to_thread(_save, tenant_id, did, st)
    try:
        from initiatives import plan_store  # noqa: PLC0415
        if aff:
            plan_store.event(aff[0]["epic_id"], EV_PROPOSED, {
                "assumption": did, "round": rnd, "card": qid2, "kind": kind,
                "found": bool(prop.get("found")), "hits": [h["name"] for h in hits[:10]],
                "changes": [{"id": x["id"], "action": x["action"]} for x in diff_rows(prop, aff)]})
    except Exception as e:  # noqa: BLE001
        log.debug("replan_event_failed", error=str(e)[:120])
    log.warning("project_replan_card", tenant_id=tenant_id, initiative_id=iid, assumption=did,
                round=rnd, kind=kind, card=qid2, hits=len(hits))  # ids only — never the texts
    return {"replan": kind, "card": qid2}


def _tick(tenant_id: str, iid: str, key: str) -> None:
    try:
        from initiatives import execution  # noqa: PLC0415
        execution.schedule_tick(tenant_id, iid, key=key)
    except Exception as e:  # noqa: BLE001
        log.debug("replan_tick_failed", error=str(e)[:120])


# ── the owner's answer on the plan-diff / follow-up card ──────────────────

def on_answer(*, tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> dict:
    """store.answer_question for subject_kind 'replan'. Never raises."""
    try:
        snap = _load(question.get("raci_snapshot"))
        ref = snap.get(CARD_SNAP) or snap.get(FOLLOW_SNAP) or {}
        did = int(ref.get("assumption") or str(question.get("subject_key") or "0").split(":")[0])
        row = _row(tenant_id, did)
        st = dict((row.get("raci_snapshot") or {}).get(SNAP) or {})
        if not st or int(ref.get("round") or 0) != int(st.get("rounds") or 0):
            return {"replan": "stale"}
        if snap.get(CARD_SNAP) and approves(answer):
            st.update(state="approved", approved_by=user_id, approved_card=question.get("id"))
            _save(tenant_id, did, st)
            res = apply(tenant_id, initiative_id, did)
            return {"replan": res.get("replan") or "approved"}
        # 2026-11-03 (owner_clarity): "you decide" / "it does not exist" / "I didn't
        # understand" on a follow-up settle the point; after MAX_FOLLOWUPS Squad decides
        from initiatives import owner_clarity as oc  # noqa: PLC0415
        if oc.enabled(tenant_id):
            ac = (row.get("raci_snapshot") or {}).get("acheck") or {}
            rounds = int(st.get("rounds") or 0)
            plan = oc.plan_for_answer(str(row.get("title") or ""), ac.get("check"), answer,
                                      asks=1 + rounds)
            if not plan and rounds >= oc.MAX_FOLLOWUPS and not snap.get(CARD_SNAP):
                plan = oc.CODE
            if plan in (oc.NONE, oc.DELEGATE, oc.CODE):
                words = [w for w in [st.get("answer"), *(st.get("notes") or []), answer] if w]
                res = oc.settle_row(tenant_id, initiative_id, {**row, "id": did}, how=plan,
                                    words=words)
                if res:
                    from initiatives import assumption_check  # noqa: PLC0415
                    assumption_check._spawn_tell(tenant_id, initiative_id, res)
                    _tick(tenant_id, initiative_id, f"replan:{did}:{plan}")
                    return {"replan": "settled", "clarity": plan}
        if int(st.get("rounds") or 0) >= ROUNDS:
            st.update(state="gave_up")
            _save(tenant_id, did, st)
            log.warning("project_replan_gave_up", tenant_id=tenant_id, initiative_id=initiative_id,
                        assumption=did)
            return {"replan": "gave_up"}
        st["notes"] = list(st.get("notes") or []) + [(answer or "")[:800]]
        st.update(state="pending")
        _save(tenant_id, did, st)
        _tick(tenant_id, initiative_id, f"replan:{did}:r{st.get('rounds')}")
        return {"replan": "again"}
    except Exception as e:  # noqa: BLE001
        log.warning("replan_answer_failed", error=str(e)[:300])
        return {}


def _set_spec(es_id: int, **f) -> None:
    sets, vals = [], []
    for k, v in f.items():
        sets.append(f"{k} = %s")
        vals.append(json.dumps(v, ensure_ascii=False) if k in ("depends_on", "pr_urls") else v)
    _db().execute(f"UPDATE epic_specs SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                  (*vals, int(es_id)))


def apply(tenant_id: str, iid: str, did: int) -> dict:
    """✅: the approved re-plan becomes the plan. Waits (state 'approved') while an affected
    step still runs. Never raises."""
    try:
        from initiatives import execution, plan_store, step_bounds  # noqa: PLC0415
        row = _row(tenant_id, did)
        st = dict((row.get("raci_snapshot") or {}).get(SNAP) or {})
        prop = st.get("proposal") or {}
        if st.get("state") != "approved" or not prop:
            return {"replan": "nothing"}
        steps = _steps(tenant_id, iid)
        by_id = {int(s["id"]): s for s in steps}
        acts = {int(x["id"]): x for x in prop.get("steps") or [] if str(x.get("id")).isdigit()
                or isinstance(x.get("id"), int)}
        if any(by_id.get(i, {}).get("status") in RUNNING for i, x in acts.items()
               if str(x.get("action") or "keep") != "keep"):
            return {"replan": "waiting_running"}
        qn = st.get("question_id")
        renames: dict = {}
        dropped: list = []
        changed: list = []
        for sid, x in acts.items():
            es = by_id.get(sid)
            act = str(x.get("action") or "keep").lower()
            if not es or act == "keep" or es.get("status") in DONE:
                continue
            why = str(x.get("why") or "")[:300]
            if act == "drop":
                step_bounds.record_superseded(
                    es, f"dropped by the re-plan after the owner's answer #{qn}: {why}",
                    dropped=True)
                execution.mark_skipped(tenant_id, sid, (es.get("brief") or "") + (
                    f"\n\nDropped by the re-plan the decision-maker approved after his answer "
                    f"(decision #{qn}): {why}"))
                plan_store.event(es["epic_id"], step_bounds.EV_RELEASED, {
                    "epic_spec": sid, "question": hold_key(qn), "by": "system", "how": "replan",
                    "spec_id": es.get("spec_id")})
                dropped.append(es.get("title"))
                changed.append({"id": sid, "action": "drop"})
                continue
            title = str(x.get("title") or es.get("title") or "")[:300]
            brief = (str(x.get("brief") or "").strip() + (
                f"\n\nRe-planned after the decision-maker's answer (decision #{qn}: "
                f"«{str(st.get('answer') or '')[:300]}»); the previous plan for this step is "
                "void — follow THIS brief."))
            if es.get("pr_urls") or es.get("spec_id"):
                step_bounds.record_superseded(es, f"re-planned after the owner's answer #{qn}")
            if es.get("status") in ("blocked", "failed"):
                try:
                    from initiatives import step_bounds_held  # noqa: PLC0415
                    step_bounds_held.close_parked_session(es, reason=f"replan #{qn}")
                except Exception as e:  # noqa: BLE001
                    log.debug("replan_close_parked_failed", error=str(e)[:120])
            f = {"title": title, "brief": brief, "status": "planned", "spec_id": None,
                 "pr_urls": []}
            if isinstance(x.get("depends_on"), list):
                known = {s.get("title") for s in steps} | {str(y.get("title") or "")
                                                            for y in acts.values()}
                f["depends_on"] = [d for d in x["depends_on"] if d in known and d != title]
            _set_spec(sid, **f)
            if title != es.get("title"):
                renames[es.get("title")] = title
            nb = {**es, **f}
            try:
                plan_store.event(es["epic_id"], step_bounds.EV_BOUNDS,
                                 {"epic_spec": sid, **step_bounds.bounds_for(nb)})
            except Exception as e:  # noqa: BLE001
                log.debug("replan_bounds_failed", error=str(e)[:120])
            changed.append({"id": sid, "action": "rewrite", "title": title})
        # dependency names follow: renamed → new title, dropped → gone
        for s in _steps(tenant_id, iid):
            deps = list(s.get("depends_on") or [])
            nd = [renames.get(d, d) for d in deps if d not in dropped]
            if nd != deps and s.get("status") not in DONE:
                _set_spec(int(s["id"]), depends_on=nd)
        st.update(state="applied", applied_at=time.time(), changed=changed)
        _save(tenant_id, did, st)
        _release(tenant_id, iid, st, "replan_applied", st.get("approved_by") or "system")
        held = [int(i) for i in st.get("held") or []]
        anchor = by_id.get(held[0]) if held else None
        if anchor:
            plan_store.event(anchor["epic_id"], EV_APPLIED, {"assumption": did, "changes": changed,
                                                             "by": st.get("approved_by")})
        plan_store.record_note(
            tenant_id=tenant_id, initiative_id=iid, user_id=st.get("approved_by") or "system",
            title=(f"Re-plan after the answer #{qn} «{str(st.get('answer') or '')[:120]}»: "
                   + "; ".join(f"{c['action']} {c['id']}" for c in changed))[:300],
            source=f"replan:{did}", decision_type="decision")
        _tick(tenant_id, iid, f"replan:{did}:applied")
        log.warning("project_replan_applied", tenant_id=tenant_id, initiative_id=iid,
                    assumption=did, changes=changed[:20])
        return {"replan": "applied", "changes": changed}
    except Exception as e:  # noqa: BLE001
        log.warning("replan_apply_failed", assumption=did, error=str(e)[:300])
        return {"replan": "error"}


__all__ = ["advance", "affected", "apply", "approves", "card_texts", "diff_rows", "enabled",
           "followup_texts", "hold_key", "interpret", "locate", "on_answer", "plain_confirm",
           "rewrite", "start", "validate"]
