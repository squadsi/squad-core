"""initiatives/reuse.py — ♻️ use what exists / ➕ extend it / 🆕 build new.

Owner run 2026-10-27 (Acme Funnels): Backend V1 already had a working
funnels engine (confirmed by the inventory), the plan created a second Funnels
table in FunnelsBack and wrote "existing funnels not verified" as a silent plan
assumption. Rule since then: when a plan (or a step at dispatch) would create
an entity that already exists — confirmed, working — in another repo of the
project (above all a read-only parent), the decision-maker gets ONE card per
noun before the plan can be approved:

    ♻️ <Funnel> already exists in Acme Backend V1 (working)
    the plan would build: a new table / migration in FunnelsBack
    → ♻️ نستعمل الموجود · ➕ نوسّعه · 🆕 نبني من جديد · ❓ · 🔎

The card is an architecture question (decision_log, subject_kind
'architecture', subject_key 'plan:<plan id>:reuse_<noun>') so the existing
one-question-at-a-time queue, the plan withdraw + redraft after the last
answer and answered() (binding lines for plans / briefs) all apply. The answer
becomes a binding line (entities.choice_sentence); 'new' adds a data
reconciliation goal to the plan (entities.ensure_reconciliation).

At dispatch (execution.prepare → precheck): a step that creates a table /
migration / DbContext overlapping an existing one without an authorising
decision is HELD and asked (subject_kind 'epic_spec' → the answer is appended
to the step's brief and the step runs again).
"""
from __future__ import annotations

import asyncio
from typing import Optional

from initiatives import entities as ent
from observability.logging import get_logger

log = get_logger(__name__)

DTYPE = "technical_approach"
SUBJECT = "architecture"


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def noun_label(noun: str) -> str:
    return (noun or "").replace("_", " ").strip().title()


def card(ov: dict, lang: str) -> dict:
    """{en, ar, label_en, label_ar, details_en, details_ar, recommended} of one
    overlap. Short (≤ 7 lines), no ids, no paths on the main card. PURE."""
    n = noun_label(ov["noun"])
    repos = ", ".join(ov.get("repos") or []) or "?"
    ex = ov.get("existing") or []
    kinds: dict = {}
    for e in ex:
        kinds.setdefault(e["kind"], []).append(e["name"])
    have_en = " · ".join(f"{ent.KIND_LABEL.get(k, k)}: {', '.join(v[:3])}"
                         + (f" (+{len(v) - 3})" if len(v) > 3 else "")
                         for k, v in sorted(kinds.items(), key=lambda kv: ent.KIND_ORDER.get(kv[0], 9)))
    specs = ov.get("specs") or []
    new_repo = ov.get("repo_new") or ""
    rec = "reuse" if ov.get("read_only") or any(e["kind"] in ("table", "model") for e in ex) \
        else "extend"
    rec_en = {"reuse": "♻️ use what exists (through its API)",
              "extend": "➕ extend what exists"}[rec]
    rec_ar = {"reuse": "♻️ نستعمل الموجود (عن طريق الـAPI تبعه)",
              "extend": "➕ نوسّع الموجود"}[rec]
    en = [f"{n} already exists and works in {repos}.",
          f"What's there: {have_en}" if have_en else "",
          (f"The plan would build a second one in {new_repo}: «{specs[0]}»" if specs and new_repo
           else "The plan assumed it isn't there — the inventory says it is."),
          f"💡 My recommendation: {rec_en}.",
          ("⚠️ " + repos + " is read-only for this project by your decision — "
           "➕ extend means changing that decision too." if ov.get("read_only") else "")]
    ar = [f"{n} موجود وشغّال أصلاً بـ {repos}.",
          f"الموجود: {have_en}" if have_en else "",
          (f"الخطة كانت رح تعمل نسخة تانية بـ {new_repo}: «{specs[0]}»" if specs and new_repo
           else "الخطة افترضت إنو مش موجود — الجرد بيقول موجود."),
          f"💡 توصيتي: {rec_ar}.",
          ("⚠️ " + repos + " للقراءة بس بهالمشروع حسب قرارك — «نوسّعه» يعني نغيّر هالقرار كمان."
           if ov.get("read_only") else "")]
    det = [f"{e['repo']} · {ent.KIND_ONE.get(e['kind'], e['kind'])} {e['name']} · "
           f"{e['health']} · {e['file']}" for e in ex[:12]]
    det_en = "\n".join([f"♻️ {n} — what the inventory found:", *det,
                        *(["", "Steps of the plan that would create it:"] + [f"• {s}" for s in specs]
                          if specs else [])])
    det_ar = "\n".join([f"♻️ {n} — شو لقى الجرد:", *det,
                        *(["", "خطوات بالخطة كانت رح تعمله:"] + [f"• {s}" for s in specs]
                          if specs else [])])
    return {"en": "\n".join(x for x in en if x), "ar": "\n".join(x for x in ar if x),
            "label_en": f"♻️ {n}", "label_ar": f"♻️ {n}", "details_en": det_en,
            "details_ar": det_ar, "recommended": rec, "lang": lang}


def snapshot(ov: dict, c: dict, *, stage: str, plan_decision_id: int = 0) -> dict:
    cat = ent.REUSE_PREFIX + ov["noun"]
    return {"arch": {"cat": cat, "texts": [c["en"]], "evidence": [], "idx": [], "forced": False,
                     "stage": stage, "plan_decision_id": int(plan_decision_id or 0),
                     "recommended": ent.choice_sentence(ov["noun"], c["recommended"],
                                                        ov.get("repos") or []),
                     "reuse": {"noun": ov["noun"], "repos": ov.get("repos") or [],
                               "specs": ov.get("specs") or [], "read_only": bool(
                                   ov.get("read_only")), "recommended": c["recommended"]}},
            "reuse": {"noun": ov["noun"], "repos": ov.get("repos") or []},
            "q": {"en": c["en"][:6000], "ar": c["ar"][:6000], "lang": c["lang"], "v": 2,
                  "label_en": c["label_en"], "label_ar": c["label_ar"],
                  "details_en": c["details_en"][:12000], "details_ar": c["details_ar"][:12000]}}


async def ask_for_plan(tenant_id: str, ini: dict, plan_decision_id: int, ovs: list, *,
                       lang: str = "en") -> list:
    """One ♻️ card per overlapping noun (queued: one at a time). Returns the
    asked ids. Never raises."""
    asked: list = []
    try:
        from initiatives import approvals, question_queue  # noqa: PLC0415
        for ov in ovs or []:
            c = card(ov, lang)
            did = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=c["en"], decision_type=DTYPE,
                asked_by="squad", lang=lang, subject_kind=SUBJECT,
                subject_key=f"plan:{int(plan_decision_id)}:{ent.REUSE_PREFIX}{ov['noun']}",
                question_ar=c["ar"], snapshot_extra=snapshot(ov, c, stage="plan",
                                                             plan_decision_id=plan_decision_id),
                hold=True)
            asked.append(did)
        if asked:
            await question_queue.advance(tenant_id, ini["id"])
        log.info("project_reuse_asked", tenant_id=tenant_id, initiative_id=ini["id"],
                 nouns=[o["noun"] for o in ovs or []], asked=asked)
    except Exception as e:
        log.warning("project_reuse_ask_failed", initiative_id=ini.get("id"), error=str(e)[:300])
    return asked


def on_answer(tenant_id: str, question: dict, answer: str) -> dict:
    """architecture.on_answer for a ♻️ card: the binding line from the choice.
    Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        arch = dict(snap.get("arch") or {})
        r = dict(arch.get("reuse") or {})
        choice = ent.choice_of(answer)
        if not choice:
            # a free-text answer: the owner's own words are the decision
            line = f"{r.get('noun') or arch.get('cat')}: {answer.strip()[:400]}"
        else:
            line = ent.choice_sentence(r.get("noun") or "", choice, r.get("repos") or [])
        arch.update(recommended=line, choice=choice)
        r["choice"] = choice
        arch["reuse"] = r
        qid = int(question["id"])
        store.update_snapshot(tenant_id, qid,
                              {"arch": arch, "arch_accepted": True,
                               "reuse": {**(snap.get("reuse") or {}), "choice": choice}})
        log.info("project_reuse_answered", tenant_id=tenant_id, decision_id=qid,
                 noun=r.get("noun"), choice=choice or "text")
        return {"reuse": r.get("noun"), "choice": choice}
    except Exception as e:
        log.warning("project_reuse_answer_failed", error=str(e)[:200])
        return {}


async def precheck(tenant_id: str, ini: dict, es: dict, *, ask: bool = True) -> dict:
    """Before a step is dispatched: {hold, ...} when it would create storage
    that overlaps an existing table without an authorising decision (asked:
    one card, the step held until the answer). Never raises ({} = go)."""
    try:
        if await asyncio.to_thread(ent.spec_precheck_answered, tenant_id, int(es.get("id") or 0)):
            return {}
        from initiatives import step_bounds  # noqa: PLC0415
        b = (await asyncio.to_thread(step_bounds.recorded_bounds, [es])).get(
            int(es.get("id") or 0)) if es.get("id") else None
        if step_bounds.ui_only(es, b):
            log.info("project_precheck_skipped_ui_only", tenant_id=tenant_id,
                     epic_spec=es.get("id"))
            return {}
        ents = await asyncio.to_thread(ent.load, tenant_id, ini["id"])
        reuse = await asyncio.to_thread(ent.reuse_for, tenant_id, ini["id"])
        chk = ent.migration_check(es, ents, reuse)
        if not chk.get("hold"):
            return {}
        if await asyncio.to_thread(remembered_extend, tenant_id, ini, es, chk, reuse):
            return {}
        if ask:
            from initiatives import (
                approvals,  # noqa: PLC0415
                architecture,  # noqa: PLC0415
            )
            en, ar = ent.precheck_texts(es, chk)
            noun = (chk.get("nouns") or ["?"])[0]
            ov = {"noun": noun, "repos": chk.get("repos") or [], "existing": chk["existing"],
                  "specs": [es.get("title") or ""], "repo_new": es.get("repo") or "",
                  "read_only": False}
            c = card(ov, architecture.project_lang(ini))
            snap = {"reuse": {"noun": noun, "repos": chk.get("repos") or [],
                              "epic_spec": es.get("id"), "reason": chk.get("reason")},
                    "q": {"v": 1, "details_en": c["details_en"], "details_ar": c["details_ar"]}}
            await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                asked_by="squad", subject_kind="epic_spec", subject_key=str(es.get("id")),
                lang=architecture.project_lang(ini), snapshot_extra=snap)
        log.info("project_step_held_existing_entity", tenant_id=tenant_id,
                 initiative_id=ini["id"], epic_spec=es.get("id"), nouns=chk.get("nouns"),
                 reason=chk.get("reason"))
        return chk
    except Exception as e:
        log.warning("project_precheck_failed", epic_spec=es.get("id"), error=str(e)[:300])
        return {}


def remembered_line(chk: dict, reuse: dict) -> str:
    """The brief line when the decision-maker already chose ➕ extend for EVERY held
    noun of the step on this project; '' = ask. PURE."""
    if chk.get("reason") != "contradicts_decision":
        return ""
    nouns = chk.get("nouns") or []
    ds = [reuse.get(n) or {} for n in nouns]
    if not nouns or any(d.get("choice") != "extend" for d in ds):
        return ""
    return "\n\nDecision-maker (binding, remembered): " + "; ".join(
        d.get("text") or n for n, d in zip(nouns, ds))


def remembered_extend(tenant_id: str, ini: dict, es: dict, chk: dict, reuse: dict) -> bool:
    """2026-11-03 (owner): the same kind of hold is not asked again — the binding
    line goes into the step's brief (as an answer would) and the step goes.
    True = handled. Never raises (False = ask)."""
    try:
        line = remembered_line(chk, reuse)
        if not line or not es.get("id"):
            return False
        ent._db().execute(
            "UPDATE epic_specs SET brief = COALESCE(brief, '') || %s, updated_at = now() "
            "WHERE id = %s AND position(%s in COALESCE(brief, '')) = 0",
            (line, int(es["id"]), line.strip()))
        try:
            from initiatives import plan_store  # noqa: PLC0415
            if es.get("epic_id"):
                plan_store.event(int(es["epic_id"]), "reuse_remembered", {
                    "epic_spec": int(es["id"]), "nouns": chk.get("nouns") or []})
        except Exception as e:  # noqa: BLE001 — the brief line is what counts
            log.debug("project_reuse_remembered_event_failed", error=str(e)[:160])
        log.info("project_reuse_remembered_extend", tenant_id=tenant_id,
                 initiative_id=ini.get("id"), epic_spec=es.get("id"), nouns=chk.get("nouns"))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("project_reuse_remembered_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return False


def answer_line(question: dict, answer: str) -> Optional[str]:
    """The brief line for a step's pre-check answer (execution.on_answer)."""
    snap = question.get("raci_snapshot") or {}
    r = (snap.get("reuse") or {}) if isinstance(snap, dict) else {}
    if not r:
        return None
    choice = ent.choice_of(answer)
    if not choice:
        return f"Decision-maker on the existing {r.get('noun')}: {answer.strip()[:600]}"
    return "Decision-maker (binding): " + ent.choice_sentence(r.get("noun") or "", choice,
                                                              r.get("repos") or [])
