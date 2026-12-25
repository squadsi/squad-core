"""initiatives/discovery_flow.py — the Discovery stage, wired: start (from the
approved project sheet), the durable job steps, the cards, the owner's answers,
approve / edit / skip, the end-of-phase demo and the next phase.

See initiatives/discovery.py for the why and the rules. Every entry point
never raises into its caller (logs + falls back to the old flow when it can't
run: a broken Discovery never strands a project).
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, Optional

from cost.context import project_scope
from initiatives import discovery as D
from initiatives import discovery_research as R
from observability.logging import get_logger

log = get_logger(__name__)

STEP_INTENT, STEP_RESEARCH, STEP_BRIEF = "intent", "research", "brief"
OPT_KEYS = ("o1", "o2", "o3")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── route: does this project go through Discovery? ──────────────────────

def route(tenant_id: str, ini: dict, charter: Optional[dict] = None) -> dict:
    """Called by store.decide_charter BEFORE the status moves on. {run, mode,
    classification}. run=True only with the flag on, the classifier saying big
    and no --quick / skip on the project. Never raises (→ run False)."""
    out: dict = {"run": False, "mode": "off", "classification": {}}
    try:
        m = D.mode(tenant_id)
        out["mode"] = m
        if m == "off":
            return out
        st = D.state_of(ini)
        if st.get("quick") or st.get("stage") in D.DONE_STAGES:
            out["classification"] = {"quick": True, "reasons": ["quick"]}
            return out
        texts = D.kickoff_texts(ini)
        if charter:
            texts += [str(charter.get("goal") or ""),
                      " ".join(str(x) for x in charter.get("scope_in") or [])]
        n_repos = 0
        try:
            from initiatives import store  # noqa: PLC0415
            n_repos = len(store.initiative_repos(tenant_id, ini["id"]) or [])
        except Exception as e:  # noqa: BLE001
            log.debug("discovery_route_repos_failed", error=str(e)[:120])
        c = D.classify(texts, repos=n_repos, kind=ini.get("kind") or "")
        out["classification"] = c
        out["run"] = bool(c["run"]) and m == "on"
        log.info("discovery_route", tenant_id=tenant_id, initiative_id=ini.get("id"), mode=m,
                 run=out["run"], would_run=c["run"], score=c["score"], reasons=c["reasons"])
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_route_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:200])
        out["run"] = False
    return out


def start(tenant_id: str, ini: dict, *, user_id: str, deferred: dict,
          classification: dict) -> Optional[dict]:
    """The sheet was approved and the project is in 'discovery': the state +
    the first job step. Sync (inside decide_charter's caller path)."""
    iid = ini["id"]
    st = D.state_of(ini)
    st.update(required=True, stage=STEP_INTENT, started_at=D.now_iso(), started_by=user_id,
              lang=D.project_lang(ini), classification=classification, deferred=deferred,
              phase=1, budget_cents=D.budget_cents(),
              cost=st.get("cost") or {"brave_queries": 0, "by_stage": {}})
    D.save_state(tenant_id, iid, st)
    log.info("discovery_started", tenant_id=tenant_id, initiative_id=iid,
             reasons=classification.get("reasons"), deferred=deferred.get("next"))
    return schedule(tenant_id, iid, STEP_INTENT, key="start")


def schedule(tenant_id: str, iid: str, step: str, *, key: str = "", note: str = "",
             delay_s: float = 0) -> Optional[dict]:
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(D.JOB, {"tenant_id": tenant_id, "initiative_id": iid, "step": step,
                                  "note": note[:2000]},
                          idempotency_key=f"{D.JOB}:{iid}:{step}:{key or uuid.uuid4().hex[:8]}",
                          tenant_id=tenant_id, max_attempts=3, delay_s=delay_s)
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_enqueue_failed", initiative_id=iid, step=step, error=str(e)[:200])
        return None


async def run_job(job: dict, ctx: Any = None) -> None:
    p = (job or {}).get("payload") or job or {}
    tenant_id, iid, step = p.get("tenant_id") or "", p.get("initiative_id") or "", p.get("step")
    if not tenant_id or not iid:
        return
    with project_scope(tenant_id=tenant_id, initiative_id=iid, project_stage="discovery"):
        await run_step(tenant_id, iid, step or STEP_INTENT, note=p.get("note") or "")


async def run_step(tenant_id: str, iid: str, step: str, *, note: str = "", llm=None,
                   search=None, fetch=None, atlas=None, send=True) -> dict:
    """One step. Returns {stage, ...} (tests); never raises."""
    try:
        ini, st = await asyncio.to_thread(D.load, tenant_id, iid)
        if not ini or not D.is_open(st):
            return {"skipped": "not_open"}
        if ini.get("status") not in (D.STATUS, "paused"):
            return {"skipped": f"status {ini.get('status')}"}
        if ini.get("status") == "paused":
            return {"skipped": "paused"}
        before = await asyncio.to_thread(D.spent_micros, tenant_id, iid, st)
        if step == STEP_INTENT:
            out = await _intent(tenant_id, ini, st, llm=llm, send=send)
        elif step == STEP_RESEARCH:
            out = await _research(tenant_id, ini, st, llm=llm, search=search, fetch=fetch,
                                  atlas=atlas, send=send)
        else:
            out = await _brief(tenant_id, ini, st, note=note, llm=llm, send=send)
        ini2, st2 = await asyncio.to_thread(D.load, tenant_id, iid)
        after = await asyncio.to_thread(D.spent_micros, tenant_id, iid, st2)
        D.note_cost(st2, step, before, after)
        await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
        log.info("discovery_step_cost", tenant_id=tenant_id, initiative_id=iid, step=step,
                 micros=after - before, total=after, cap_cents=D.budget_cents())
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_step_failed", initiative_id=iid, step=step, error=str(e)[:300])
        return {"error": str(e)[:200]}


# ── step 1: intent ──────────────────────────────────────────────────────

async def _intent(tenant_id: str, ini: dict, st: dict, *, llm=None, send=True) -> dict:
    iid, lang, name = ini["id"], st.get("lang") or "en", ini.get("name") or ""
    texts = D.kickoff_texts(ini)
    prods = (st.get("classification") or {}).get("products") or []
    intent = await R.extract_intent(texts, prods, llm=llm)
    for slot, val in (st.get("answers") or {}).items():   # answers beat the extraction
        intent = R.apply_answer(intent, slot, val)
    st["intent"] = intent
    asked = dict(st.get("intent_asked") or {})
    todo = [s for s in R.missing_slots(intent) if s not in asked][:4]
    st["stage"] = STEP_INTENT
    await asyncio.to_thread(D.save_state, tenant_id, iid, st)
    if send:
        await _notify_owner(tenant_id, ini, *_started_text(name, st, todo))
    if todo and send:
        from initiatives import approvals, question_queue  # noqa: PLC0415
        for slot in todo:
            en, ar = R.slot_question(slot, name, lang)
            did = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                decision_type="open_question", asked_by="squad", lang=lang,
                subject_kind=D.SUBJECT, subject_key=f"intent:{slot}", hold=True,
                snapshot_extra={"discovery": {"slot": slot}})
            asked[slot] = did
        ini2, st2 = await asyncio.to_thread(D.load, tenant_id, iid)
        st2["intent_asked"] = asked
        await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
        await question_queue.advance(tenant_id, iid)
        return {"stage": STEP_INTENT, "asked": list(asked)}
    schedule(tenant_id, iid, STEP_RESEARCH, key="after-intent")
    return {"stage": STEP_INTENT, "asked": [], "next": STEP_RESEARCH}


def _started_text(name: str, st: dict, todo: list) -> tuple:
    c = st.get("classification") or {}
    why_en = {"competitor_reference": "you named products to compare with",
              "new_product_area": "it's a new product area", "vague_scope": "the scope is open",
              "multi_repo": "it spans several repos", "new_build": "it's a new build"}
    why_ar = {"competitor_reference": "ذكرت منتجات نقارن فيها",
              "new_product_area": "هو مجال منتج جديد", "vague_scope": "النطاق لسّا مفتوح",
              "multi_repo": "بيمشي على أكتر من ريبو", "new_build": "هو بناء جديد"}
    rs = [r for r in c.get("reasons") or [] if r in why_en][:3]
    en = (f"🔎 Project '{name}': before any architecture or plan I'm doing a short DISCOVERY "
          f"({', '.join(why_en[r] for r in rs) or 'it is a big project'}): who it's for, what "
          "competitors do, what already exists in your code, and a phased Product Brief for "
          "you to approve.")
    ar = (f"🔎 مشروع «{name}»: قبل أي معمارية أو خطة عم أعمل استكشاف قصير "
          f"({'، '.join(why_ar[r] for r in rs) or 'مشروع كبير'}): لمين هو، شو بيعملوا "
          "المنافسين، شو موجود أصلاً بكودك، وملخّص منتج على مراحل لتعتمده.")
    if todo:
        en += f" First {len(todo)} quick question(s)."
        ar += f" أول شي {len(todo)} سؤال سريع."
    return en, ar


def on_answer(*, tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> dict:
    """store.answer_question → here for a Discovery card (intent slot / key
    decision). Records it; the next step runs in the background. Never raises."""
    try:
        key = str(question.get("subject_key") or "")
        ini, st = D.load(tenant_id, initiative_id)
        if key.startswith("intent:"):
            slot = key.split(":", 1)[1]
            ans = dict(st.get("answers") or {})
            ans[slot] = (answer or "")[:1000]
            st["answers"] = ans
            st["intent"] = R.apply_answer(st.get("intent") or {}, slot, answer)
            D.save_state(tenant_id, initiative_id, st)
            if not _open_rows(tenant_id, initiative_id, "intent:"):
                schedule(tenant_id, initiative_id, STEP_RESEARCH, key="intent-answered")
            return {"discovery": "intent", "slot": slot}
        if key.startswith("dec:"):
            dk = key.split(":")[-1]
            b = D.current_brief(st)
            brief = dict(b.get("brief") or {})
            for d in brief.get("decisions") or []:
                if d.get("key") == dk:
                    d["chosen"] = option_text(d, answer)
            b["brief"] = brief
            st["briefs"] = (st.get("briefs") or [])[:-1] + [b]
            D.save_state(tenant_id, initiative_id, st)
            if not _open_rows(tenant_id, initiative_id, "dec:"):
                schedule(tenant_id, initiative_id, STEP_BRIEF, key=f"decided-v{b.get('version')}",
                         note="__decisions__")
            return {"discovery": "decision", "key": dk}
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_on_answer_failed", initiative_id=initiative_id, error=str(e)[:200])
    return {}


def option_text(d: dict, answer: str) -> str:
    """'o2' / '2' / free text → the chosen option's text (or the text). PURE."""
    a = (answer or "").strip()
    opts = d.get("options") or []
    k = a.lower().lstrip("o")
    if k.isdigit() and 1 <= int(k) <= len(opts):
        return opts[int(k) - 1]
    if a.lower() in ("ok", "keep", "✅", "موافق"):
        return opts[d.get("recommended") or 0] if opts else a
    return a[:300]


def _open_rows(tenant_id: str, iid: str, prefix: str) -> list:
    try:
        return D._db().fetch_all(
            "SELECT id FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
            "status = 'proposed' AND subject_kind = %s AND subject_key LIKE %s",
            (tenant_id, iid, D.SUBJECT, prefix + "%")) or []
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_open_rows_failed", error=str(e)[:160])
        return [{"id": 0}]


# ── step 2: research + inventory ────────────────────────────────────────

async def _research(tenant_id: str, ini: dict, st: dict, *, llm=None, search=None, fetch=None,
                    atlas=None, send=True) -> dict:
    iid = ini["id"]
    st["stage"] = "research"
    await asyncio.to_thread(D.save_state, tenant_id, iid, st)
    cap = int(st.get("budget_cents") or D.budget_cents())
    queries = {"n": int((st.get("cost") or {}).get("brave_queries") or 0)}

    def budget_left() -> bool:
        spent = D.llm_micros(tenant_id, iid) + queries["n"] * D.brave_micros()
        return not D.over_budget(spent, cap)

    async def counted_search(q: str):
        queries["n"] += 1
        if search is not None:
            return await search(q)
        from integrations.brave_search import brave_search  # noqa: PLC0415
        return await brave_search(q)

    res = await R.research(st.get("intent") or {}, search=counted_search, fetch=fetch, llm=llm,
                           max_searches=8,
                           max_fetches=6,
                           budget_left=budget_left)
    from initiatives import store  # noqa: PLC0415
    repos = await asyncio.to_thread(_repos_for, tenant_id, iid)
    inv = await asyncio.to_thread(R.inventory, tenant_id, res["matrix"], repos, atlas=atlas)
    ini2, st2 = await asyncio.to_thread(D.load, tenant_id, iid)
    c = dict(st2.get("cost") or {})
    c["brave_queries"] = queries["n"]
    st2["cost"] = c
    st2["research"] = res
    st2["inventory"] = inv
    st2["repos_scanned"] = [r.get("name") for r in repos]
    st2["budget_capped"] = not budget_left()
    st2["stage"] = STEP_BRIEF
    await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
    _ = store
    log.info("discovery_research_done", tenant_id=tenant_id, initiative_id=iid,
             competitors=len(res["competitors"]), matrix=len(res["matrix"]),
             fetched=len(res["fetched"]), queries=queries["n"], errors=res["errors"][:5],
             inventory=D.gap_counts(inv), capped=st2["budget_capped"])
    return await _brief(tenant_id, ini2, st2, llm=llm, send=send)


def _repos_for(tenant_id: str, iid: str) -> list:
    """The project's linked repos (target + context); none linked → every
    repo of the workspace (Squad finds what is related)."""
    from initiatives import store  # noqa: PLC0415
    all_repos = store.tenant_repos(tenant_id)
    linked = {r["project_id"] for r in store.initiative_repos(tenant_id, iid, role=None) or []}
    return [r for r in all_repos if r["project_id"] in linked] if linked else all_repos


# ── step 3: the brief ───────────────────────────────────────────────────

async def _brief(tenant_id: str, ini: dict, st: dict, *, note: str = "", llm=None,
                 send=True) -> dict:
    iid, lang, name = ini["id"], st.get("lang") or "en", ini.get("name") or ""
    after_decisions = note == "__decisions__"
    note = "" if after_decisions else note
    prev = D.current_brief(st)
    decided = [d for d in (prev.get("brief") or {}).get("decisions") or [] if d.get("chosen")]
    res = st.get("research") or {}
    if after_decisions and prev and all(
            d.get("chosen") == (d["options"][d["recommended"]] if d.get("options") else "")
            for d in decided):
        # every decision followed the recommendation — the brief stands as written
        return await post_brief(tenant_id, ini, st, prev, send=send)
    budget_note = ("The research budget was reached — some competitors were not read; say so in "
                   "the risks." if st.get("budget_capped") else "")
    from v2 import prompt_capture as _pcap  # noqa: PLC0415
    llm = _pcap.wrap_brief_llm(llm, tenant_id=tenant_id, ref=iid)  # full brief prompts
    brief, errs = await R.draft_brief(
        llm=llm, name=name, texts=D.kickoff_texts(ini), intent=st.get("intent") or {},
        matrix=res.get("matrix") or [], inv=st.get("inventory") or [], lang=lang, note=note,
        previous=(prev.get("brief") if (note or after_decisions) else None),
        decisions=decided or None, budget_note=budget_note, kind=ini.get("kind") or "")
    ini2, st2 = await asyncio.to_thread(D.load, tenant_id, iid)
    if not brief.get("phases"):
        st2["stage"] = STEP_BRIEF
        st2["last_error"] = "brief draft empty"
        await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
        if send:
            await _notify_owner(tenant_id, ini2,
                                f"🔎 Project '{name}': I couldn't write the Product Brief this "
                                "time — retrying shortly.",
                                f"🔎 مشروع «{name}»: ما قدرت اكتب ملخّص المنتج هالمرة — رح جرّب "
                                "كمان شوي.")
        raise RuntimeError("discovery brief draft empty")   # → durable retry (backoff)
    versions = st2.get("briefs") or []
    v = (versions[-1]["version"] + 1) if versions else 1
    entry = {"version": v, "brief": brief, "errors": errs, "created_at": D.now_iso(),
             "note": note[:500], "gap": D.gap(res.get("matrix") or [], st2.get("inventory") or []),
             "decision_id": None, "status": "draft"}
    st2["briefs"] = versions + [entry]
    settled = await asyncio.to_thread(settle_decided, tenant_id, iid, brief, lang)
    open_decs = [d for d in brief.get("decisions") or [] if not d.get("chosen")]
    if settled and send:
        from initiatives import decided_facts as dfx  # noqa: PLC0415
        en, ar = dfx.skipped_text(settled, lang)
        await _notify_owner(tenant_id, ini2, en, ar)
    if open_decs and send and not after_decisions:
        st2["stage"] = "decisions"
        await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
        await _ask_decisions(tenant_id, ini2, v, open_decs, lang)
        return {"stage": "decisions", "version": v, "decisions": len(open_decs)}
    await asyncio.to_thread(D.save_state, tenant_id, iid, st2)
    return await post_brief(tenant_id, ini2, st2, entry, send=send)


def settle_decided(tenant_id: str, iid: str, brief: dict, lang: str, *,
                   facts: Optional[list] = None, judge=None) -> list:
    """2026-10-31 (Alex): a product decision the project already settled (the
    approved sheet, an earlier answer) is never asked again — it is marked
    chosen with the option that decision names («✔️ محسوم سابقاً»). Only when
    ONE option clearly matches; otherwise it is asked. Mutates brief; returns
    the note lines. Never raises."""
    try:
        from initiatives import decided_facts as dfx  # noqa: PLC0415
        decs = [d for d in brief.get("decisions") or [] if not d.get("chosen")
                and d.get("options")]
        if not decs:
            return []
        facts = dfx.load(tenant_id, iid) if facts is None else facts
        lines = []
        for d in decs:
            hit = dfx.match(facts, subject_kind=D.SUBJECT, subject_key="dec:",
                            text=str(d.get("question") or ""), judge=judge)
            if not hit:
                continue
            scores = [dfx.coverage(o, hit["text"]) for o in d["options"]]
            best = max(range(len(scores)), key=scores.__getitem__)
            if scores[best] < 0.6 or sorted(scores)[-2:-1] == [scores[best]]:
                continue    # decided, but no single option says it → ask
            d["chosen"] = d["options"][best]
            d["settled_by"] = hit["id"]
            lines.append(dfx.note_line({**hit, "text": f"{d['question']} → {d['chosen']}"},
                                       lang))
        return lines
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_settle_failed", initiative_id=iid, error=str(e)[:200])
        return []


async def _ask_decisions(tenant_id: str, ini: dict, v: int, decs: list, lang: str) -> list:
    from initiatives import approvals, question_queue  # noqa: PLC0415
    name = ini.get("name") or ""
    asked = []
    for i, d in enumerate(decs):
        en, ar = decision_card_text(d, name, i + 1, len(decs))
        did = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
            decision_type="open_question", asked_by="squad", lang=lang, subject_kind=D.SUBJECT,
            subject_key=f"dec:v{v}:{d['key']}", hold=True,
            snapshot_extra={"discovery": {"decision": d, "version": v}})
        asked.append(did)
    await question_queue.advance(tenant_id, ini["id"])
    return asked


def decision_card_text(d: dict, name: str, n: int, total: int) -> tuple:
    """The key-decision card (1️⃣ / 2️⃣ / 3️⃣ + ⭐ = recommended). PURE."""
    nums = ("1️⃣", "2️⃣", "3️⃣")
    rec = d.get("recommended") or 0
    lines = [f"{nums[i]} {o}" + (" ⭐" if i == rec else "") for i, o in enumerate(d["options"])]
    # the queue puts "Question n of N" and the project's name on top — not repeated here
    en = "\n".join(["🧭 Product decision (Discovery)", d["question"], *lines,
                    f"💡 My recommendation: {nums[rec]} — {d.get('why') or ''}".rstrip(" —")])
    ar = "\n".join(["🧭 قرار منتج (الاستكشاف)", d["question"], *lines,
                    f"💡 توصيتي: {nums[rec]} — {d.get('why') or ''}".rstrip(" —")])
    return en, ar


async def post_brief(tenant_id: str, ini: dict, st: dict, entry: dict, *, send=True) -> dict:
    """The brief card: a PROPOSED decision (✅ اعتمد / ✏️ عدّل / ❓ سؤال)."""
    from initiatives import approvals, raci, store  # noqa: PLC0415
    iid, lang, name = ini["id"], st.get("lang") or "en", ini.get("name") or ""
    v = entry["version"]
    cell = store.resolve_cell(tenant_id, "initiative", iid, D.BRIEF_DTYPE)
    snap = raci.snapshot(cell, level="initiative", scope_id=iid, decision_type=D.BRIEF_DTYPE)
    snap["discovery"] = {"brief_version": v}
    with store._db().get_cursor() as cur:
        store._require(cur, tenant_id, iid)
        # an older brief still waiting is replaced by this one (the service's own draft)
        cur.execute("UPDATE decision_log SET status = 'superseded', outcome = %s, "
                    "updated_at = now() WHERE tenant_id = %s AND initiative_id = %s AND "
                    "subject_kind = %s AND source = %s AND status = 'proposed'",
                    (store._redact_text(f"replaced by brief v{v}"), tenant_id, iid, D.SUBJECT,
                     D.BRIEF_SOURCE))
        did = store.insert_decision(cur, tenant_id=tenant_id, initiative_id=iid,
                                    decision_type=D.BRIEF_DTYPE,
                                    title=f"Product brief v{v}: {entry['brief'].get('title') or name}",
                                    body={"brief": entry["brief"], "version": v},
                                    source=D.BRIEF_SOURCE, snapshot=snap)
        cur.execute("UPDATE decision_log SET subject_kind = %s, subject_key = %s WHERE id = %s",
                    (D.SUBJECT, f"brief:v{v}", did))
    ini2, st2 = D.load(tenant_id, iid)
    for b in st2.get("briefs") or []:
        if b.get("version") == v:
            b.update(decision_id=did, status="proposed")
    st2["stage"] = "review"
    D.save_state(tenant_id, iid, st2)
    log.info("discovery_brief_proposed", tenant_id=tenant_id, initiative_id=iid, version=v,
             decision_id=did, errors=len(entry.get("errors") or []))
    if send:
        en, ar = brief_card(name, st2, entry, iid)
        await approvals.request_decision(tenant_id=tenant_id, initiative=ini2, decision_id=did,
                                         en=en, ar=ar, kind="brief", lang=lang,
                                         card_en=en, card_ar=ar)
    return {"stage": "review", "version": v, "decision_id": did}


def brief_card(name: str, st: dict, entry: dict, iid: str) -> tuple:
    """The compact brief card (en, ar). PURE."""
    b = entry.get("brief") or {}
    v = entry.get("version")
    comps = [R.display_name(c["name"]) for c in (st.get("research") or {}).get("competitors")
             or []][:5]
    n_src = len((st.get("research") or {}).get("fetched") or [])
    gc = D.gap_counts(entry.get("gap") or [])
    phases = b.get("phases") or []
    p1 = phases[0] if phases else {}
    later_en = " · ".join(f"P{p['n']} {p['name']}" for p in phases[1:])
    link = D.portal_link(iid)
    dec = [f"{d['question']} → {d.get('chosen') or d['options'][d['recommended']]}"
           for d in b.get("decisions") or [] if d.get("options")][:3]
    en = [f"📋 Product Brief v{v} — '{name}'",
          f"🎯 Problem: {clip(b.get('problem', ''), 260)}",
          f"👥 For: {', '.join(b.get('target_users') or [])[:160]}",
          f"🔍 Competitors: {' · '.join(comps) or '—'} ({n_src} source(s) read)",
          f"🧩 Already in your code: ✅ {gc['works']} working · 🟡 {gc['partial']} partial · "
          f"❌ {gc['missing']} missing",
          f"🚀 Phase 1 «{p1.get('name', 'MVP')}»: {clip(p1.get('goal', ''), 200)} — "
          f"{len(p1.get('acceptance') or [])} acceptance checks",
          *(["⏭️ Later: " + later_en] if later_en else []),
          *(["🧭 Decisions: " + "; ".join(dec)] if dec else []),
          f"🚫 Not doing: {'; '.join((b.get('non_goals') or [])[:3])[:200]}",
          f"🔗 Full brief (matrix, gap, phases, screens): {link}",
          "Approve it and I'll do the architecture + plan for phase 1 only."]
    later_ar = " · ".join(f"م{p['n']} {p['name']}" for p in phases[1:])
    ar = [f"📋 ملخّص المنتج — نسخة {v} — «{name}»",
          f"🎯 المشكلة: {clip(b.get('problem', ''), 260)}",
          f"👥 لمين: {'، '.join(b.get('target_users') or [])[:160]}",
          f"🔍 المنافسين: {' · '.join(comps) or '—'} (قريت {n_src} مصدر)",
          f"🧩 الموجود بكودك: ✅ {gc['works']} شغّال · 🟡 {gc['partial']} ناقص · "
          f"❌ {gc['missing']} مش موجود",
          f"🚀 المرحلة 1 «{p1.get('name', 'MVP')}»: {clip(p1.get('goal', ''), 200)} — "
          f"{len(p1.get('acceptance') or [])} شروط قبول",
          *(["⏭️ بعدين: " + later_ar] if later_ar else []),
          *(["🧭 القرارات: " + "؛ ".join(dec)] if dec else []),
          f"🚫 مش رح ينعمل: {'؛ '.join((b.get('non_goals') or [])[:3])[:200]}",
          f"🔗 الملخّص الكامل (المقارنة، الموجود والناقص، المراحل، الشاشات): {link}",
          "اعتمده وبعمل المعمارية والخطة للمرحلة 1 بس."]
    return "\n".join(en), "\n".join(ar)


def clip(s: str, n: int) -> str:
    """At most n characters, cut at a word boundary with '…'. PURE."""
    s = " ".join((s or "").split())
    if len(s) <= n:
        return s
    cut = s[: n - 1].rsplit(" ", 1)[0]
    return (cut if len(cut) > n // 2 else s[: n - 1]).rstrip(" ،,؛;") + "…"


def render_full(st: dict, lang: str = "en") -> str:
    """The whole brief as text (/project discovery show, the 🔎 details). PURE."""
    entry = D.current_brief(st)
    b = entry.get("brief") or {}
    if not b:
        return _t("No brief yet — Discovery is still working.",
                  "لسّا ما في ملخّص — الاستكشاف عم يشتغل.", lang)
    ar = (lang or "").startswith("ar")
    L = []
    L.append(("📋 ملخّص المنتج — نسخة " if ar else "📋 Product Brief v") + str(entry.get("version")))
    L.append(("🎯 المشكلة: " if ar else "🎯 Problem: ") + (b.get("problem") or ""))
    L.append(("👥 لمين: " if ar else "👥 Users: ") + ", ".join(b.get("target_users") or []))
    matrix = (st.get("research") or {}).get("matrix") or []
    comps = [c["name"] for c in (st.get("research") or {}).get("competitors") or []]
    if matrix:
        L.append("\n🔍 " + ("المقارنة" if ar else "Competitor matrix") + " (" + " | ".join(comps) + ")")
        sym = {"yes": "✅", "partial": "🟡", "no": "❌", "unknown": "·"}
        for r in matrix:
            L.append(f"• {r['feature']}: " + " ".join(sym.get(r["competitors"].get(c, "unknown"), "·")
                                                       for c in comps))
    gp = entry.get("gap") or []
    if gp:
        L.append("\n🧩 " + ("الموجود مقابل الناقص" if ar else "What exists vs the gap"))
        st_sym = {"works": "✅", "partial": "🟡", "missing": "❌"}
        for g in gp:
            L.append(f"{st_sym.get(g['status'], '❌')} {g['feature']}"
                     + (f" — {', '.join(g['repos'])}" if g.get("repos") else ""))
    for p in b.get("phases") or []:
        L.append(f"\n🚀 {'المرحلة' if ar else 'Phase'} {p['n']} «{p['name']}»: {p.get('goal') or ''}")
        L += [f"  • {s}" for s in p.get("scope") or []]
        L += [f"  ✓ [{a['id']}] {a['text']}" + (f" ({a['measure']})" if a.get("measure") else "")
              for a in p.get("acceptance") or []]
    if b.get("non_goals"):
        L.append("\n🚫 " + ("مش رح ينعمل: " if ar else "Non-goals: ") + "; ".join(b["non_goals"]))
    for d in b.get("decisions") or []:
        L.append("🧭 " + d["question"] + " → " + (d.get("chosen") or
                                                  (d["options"][d["recommended"]] if d.get("options") else "")))
    for s in b.get("screens") or []:
        L.append("\n" + R.wireframe_ascii(s))
    return "\n".join(L)


# ── the owner's decisions on the brief ──────────────────────────────────

def pending_brief(tenant_id: str, iid: str) -> Optional[dict]:
    try:
        row = D._db().fetch_one(
            "SELECT * FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
            "subject_kind = %s AND source = %s AND status = 'proposed' ORDER BY id DESC LIMIT 1",
            (tenant_id, iid, D.SUBJECT, D.BRIEF_SOURCE))
        if row:
            from initiatives import store  # noqa: PLC0415
            row["raci_snapshot"] = store._load(row.get("raci_snapshot")) or {}
        return row
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_pending_brief_failed", error=str(e)[:160])
        return None


def pending_phase(tenant_id: str, iid: str) -> Optional[dict]:
    try:
        row = D._db().fetch_one(
            "SELECT * FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
            "subject_kind = %s AND source = %s AND status = 'proposed' ORDER BY id DESC LIMIT 1",
            (tenant_id, iid, D.SUBJECT, D.PHASE_SOURCE))
        if row:
            from initiatives import store  # noqa: PLC0415
            row["raci_snapshot"] = store._load(row.get("raci_snapshot")) or {}
        return row
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_pending_phase_failed", error=str(e)[:160])
        return None


def _decide_row(tenant_id: str, iid: str, did: int, user_id: str, *, status: str,
                outcome: str, source: str) -> dict:
    from initiatives import store  # noqa: PLC0415
    with store._db().get_cursor() as cur:
        cur.execute("SELECT * FROM decision_log WHERE id = %s AND tenant_id = %s AND "
                    "initiative_id = %s FOR UPDATE", (int(did), tenant_id, iid))
        dec = cur.fetchone()
        if not dec or dec.get("source") != source:
            raise store.StoreError("nothing like that is waiting")
        dec = dict(dec)
        dec["raci_snapshot"] = store._load(dec.get("raci_snapshot")) or {}
        if dec["status"] != "proposed":
            raise store.StoreError(f"already {dec['status']}")
        if not store.may_decide(dec, user_id):
            raise store.StoreError("not_accountable")
        cur.execute("UPDATE decision_log SET status = %s, decided_by = %s, decided_at = now(), "
                    "outcome = %s, updated_at = now() WHERE id = %s",
                    (status, user_id, store._redact_text(outcome)[:2000], dec["id"]))
    return dec


async def approve_brief(tenant_id: str, ini: dict, user: dict, lang: str = "en") -> str:
    """✅ اعتمد: the brief becomes the reference, the project takes the path it
    was going to take (inventory / plan) — for phase 1 only."""
    iid = ini["id"]
    dec = pending_brief(tenant_id, iid)
    if not dec:
        return ""
    _decide_row(tenant_id, iid, int(dec["id"]), user["id"], status="active",
                outcome="approved", source=D.BRIEF_SOURCE)
    v = int((dec.get("raci_snapshot") or {}).get("discovery", {}).get("brief_version") or 0)
    ini2, st = D.load(tenant_id, iid)
    for b in st.get("briefs") or []:
        if b.get("version") == v:
            b.update(status="approved", approved_by=user["id"], approved_at=D.now_iso())
    st.update(stage="approved", approved_version=v, approved_at=D.now_iso(),
              phase=int(st.pop("next_phase", 0) or st.get("phase") or 1))
    D.save_state(tenant_id, iid, st)
    log.info("discovery_brief_approved", tenant_id=tenant_id, initiative_id=iid, version=v,
             decision_id=dec["id"], user_id=user["id"])
    nxt = await asyncio.to_thread(continue_deferred, tenant_id, iid, user["id"])
    name = ini.get("name") or ""
    tail_en = ("Next: I take stock of the existing code, then the architecture and the plan "
               "for phase 1." if nxt == "inventory" else
               "Next: the architecture and the plan for phase 1 only.")
    tail_ar = ("الجاي: بجرد الكود الموجود، وبعدين المعمارية والخطة للمرحلة 1." if nxt == "inventory"
               else "الجاي: المعمارية والخطة للمرحلة 1 بس.")
    return _t(f"✅ Brief v{v} approved — it's the reference for '{name}'. {tail_en}",
              f"✅ انعتمد الملخّص (نسخة {v}) — صار المرجع لـ«{name}». {tail_ar}", lang)


async def change_brief(tenant_id: str, ini: dict, user: dict, note: str, lang: str = "en") -> str:
    """✏️ عدّل <what>: this version is sent back; the next one is drafted with the note."""
    iid = ini["id"]
    dec = pending_brief(tenant_id, iid)
    if not dec:
        return ""
    _decide_row(tenant_id, iid, int(dec["id"]), user["id"], status="rejected",
                outcome="edit: " + (note or "")[:1500], source=D.BRIEF_SOURCE)
    ini2, st = D.load(tenant_id, iid)
    for b in st.get("briefs") or []:
        if b.get("decision_id") == int(dec["id"]):
            b.update(status="edit_requested", edit_note=(note or "")[:500])
    st["stage"] = STEP_BRIEF
    D.save_state(tenant_id, iid, st)
    schedule(tenant_id, iid, STEP_BRIEF, key=f"edit-{dec['id']}", note=note)
    log.info("discovery_brief_edit", tenant_id=tenant_id, initiative_id=iid,
             decision_id=dec["id"], chars=len(note or ""))
    return _t("✏️ Noted — I'm writing the next version of the brief with your change.",
              "✏️ تمام — عم اكتب النسخة الجاية من الملخّص بتعديلك.", lang)


def continue_deferred(tenant_id: str, iid: str, user_id: str) -> str:
    """Take the path the project would have taken after its sheet (store.
    decide_charter): continuation → inventory (+ architecture kickoff), new →
    planning (or the repo wait). Returns the new status."""
    from initiatives import store  # noqa: PLC0415
    ini, st = D.load(tenant_id, iid)
    d = st.get("deferred") or {}
    nxt = d.get("next") or ("inventory" if ini.get("kind") == "continuation" else "planning")
    D._db().execute("UPDATE initiatives SET status = %s, updated_at = now() WHERE id = %s AND "
                    "tenant_id = %s AND status IN ('discovery', 'paused')", (nxt, iid, tenant_id))
    store.after_sheet(tenant_id, {**ini, "status": nxt}, nxt=nxt,
                      charter_did=int(d.get("charter_did") or 0), user_id=user_id)
    log.info("discovery_continued", tenant_id=tenant_id, initiative_id=iid, next_status=nxt)
    return nxt


async def skip(tenant_id: str, ini: dict, user: dict, *, reason: str = "button",
               lang: str = "en") -> str:
    """⏭️ تخطّى الاستكشاف (the owner): Discovery's open cards are withdrawn and the
    project goes on as before."""
    iid = ini["id"]
    from initiatives import control  # noqa: PLC0415
    if not control.may_control(tenant_id, ini, user):
        from initiatives.store import StoreError  # noqa: PLC0415
        raise StoreError("not_accountable")
    st = D.state_of(ini)
    if not D.is_open(st):
        return _t("Discovery isn't running on this project.", "الاستكشاف مش شغّال بهالمشروع.", lang)
    try:
        from security.secret_redactor import redact_text  # noqa: PLC0415
        D._db().execute(
            "UPDATE decision_log SET status = 'superseded', outcome = %s, updated_at = now() "
            "WHERE tenant_id = %s AND initiative_id = %s AND subject_kind = %s AND "
            "status = 'proposed'", (redact_text(f"discovery skipped by {user['id']}"), tenant_id,
                                    iid, D.SUBJECT))
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_skip_withdraw_failed", initiative_id=iid, error=str(e)[:200])
    st.update(stage="skipped", skipped_by=user["id"], skipped_at=D.now_iso(), skip_reason=reason)
    D.save_state(tenant_id, iid, st)
    log.info("discovery_skipped", tenant_id=tenant_id, initiative_id=iid, reason=reason)
    nxt = "planning"
    if ini.get("status") == D.STATUS:
        nxt = await asyncio.to_thread(continue_deferred, tenant_id, iid, user["id"])
    try:
        from chat import actions  # noqa: PLC0415
        await actions.sweep_initiative(tenant_id, iid)
    except Exception as e:  # noqa: BLE001
        log.debug("discovery_skip_sweep_failed", error=str(e)[:120])
    return _t("⏭️ Discovery skipped — " + ("taking stock of the existing code next."
                                           if nxt == "inventory" else "planning next."),
              "⏭️ انتخطّى الاستكشاف — " + ("الجاي: جرد الكود الموجود." if nxt == "inventory"
                                         else "الجاي: الخطة."), lang)


def mark_quick(tenant_id: str, iid: str, reason: str = "quick") -> None:
    """/project … --quick: this project never enters Discovery."""
    try:
        from initiatives import store  # noqa: PLC0415
        ini = store.get(tenant_id, iid) or {}
        st = D.state_of(ini)
        st.update(quick=True, stage="skipped", skip_reason=reason, required=False)
        D.save_state(tenant_id, iid, st)
        log.info("discovery_quick", tenant_id=tenant_id, initiative_id=iid, reason=reason)
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_quick_failed", initiative_id=iid, error=str(e)[:160])


# ── end of a phase: the demo + the next phase on confirmation ───────────

def demo_text(name: str, st: dict, milestones: list, runs: dict, lang: str) -> str:
    """Summary + screenshots / preview links + the phase's acceptance check. PURE."""
    b = D.approved_brief(st).get("brief") or {}
    n = int(st.get("phase") or 1)
    p = D.phase_of(b, n)
    ar = (lang or "").startswith("ar")
    L = [(f"🎬 عرض المرحلة {n} «{p.get('name', '')}» — «{name}»" if ar else
          f"🎬 Phase {n} «{p.get('name', '')}» demo — '{name}'")]
    done = [m for m in milestones if (m.get("status") or "") in ("complete", "done")]
    L.append((f"✅ خلص {len(done)} من {len(milestones)} هدف:" if ar else
              f"✅ {len(done)} of {len(milestones)} goal(s) done:"))
    L += [f"• {m.get('outcome') or m.get('title')}" for m in milestones[:8]]
    shots = []
    for m in milestones:
        rec = runs.get(m.get("id")) or {}
        for pg in (rec.get("pages") or [])[:2]:
            if pg.get("shot_url"):
                shots.append(pg["shot_url"])
        if rec.get("preview_url"):
            shots.append(rec["preview_url"])
    if shots:
        L.append(("📸 لقطات / معاينة:" if ar else "📸 Screenshots / preview:"))
        L += [f"  {u}" for u in shots[:5]]
    text = " ".join(" ".join(str(a) for a in m.get("acceptance") or []) for m in milestones)
    verdicts = {}
    for m in milestones:
        for c in (runs.get(m.get("id")) or {}).get("criteria") or []:
            for a in p.get("acceptance") or []:
                if a["id"] in str(c.get("criterion") or ""):
                    verdicts[a["id"]] = c.get("verdict") or c.get("status")
    L.append(("🧪 شروط القبول:" if ar else "🧪 Acceptance criteria:"))
    for a in p.get("acceptance") or []:
        v = verdicts.get(a["id"])
        mark = "✅" if v in ("pass", "passed") else ("❌" if v in ("fail", "failed") else
                                                     ("🟡" if a["id"] in text else "⚪"))
        L.append(f"{mark} [{a['id']}] {a['text']}")
    L.append(("✅ = نجح بالتشغيل الفعلي · ❌ = فشل · 🟡 = مخطّط بس ما انفحص فعلياً · ⚪ = مش مغطّى"
              if ar else "✅ passed the real run · ❌ failed · 🟡 planned, not verified · "
              "⚪ not covered"))
    nxt = D.phase_of(b, n + 1)
    if nxt:
        L.append((f"⏭️ المرحلة الجاية {n + 1} «{nxt['name']}»: {nxt.get('goal') or ''}" if ar else
                  f"⏭️ Next: phase {n + 1} «{nxt['name']}»: {nxt.get('goal') or ''}"))
    return "\n".join(L)


async def phase_done(tenant_id: str, ini: dict, a_user: dict) -> dict:
    """gates.project_done → the phase's demo card + (when the brief has a next
    phase) ▶️ start it / ✏️ change the brief first. Never raises."""
    try:
        st = D.state_of(ini)
        if not D.approved_brief(st):
            return {}
        from initiatives import approvals, goal_run, plan_store, raci, store  # noqa: PLC0415
        iid, lang, name = ini["id"], st.get("lang") or "en", ini.get("name") or ""
        ms = plan_store.tree(tenant_id, iid) or []
        runs = {}
        for m in ms:
            try:
                rec = goal_run.latest({"epic_id": m.get("epic_id"), "id": m.get("id")}) or {}
                runs[m.get("id")] = rec
            except Exception as e:  # noqa: BLE001
                log.debug("discovery_demo_run_failed", error=str(e)[:120])
        n = int(st.get("phase") or 1)
        b = D.approved_brief(st).get("brief") or {}
        text_en, text_ar = demo_text(name, st, ms, runs, "en"), demo_text(name, st, ms, runs, "ar")
        st.setdefault("demos", []).append({"phase": n, "at": D.now_iso()})
        D.save_state(tenant_id, iid, st)
        if not D.phase_of(b, n + 1):
            from initiatives import notify  # noqa: PLC0415
            await notify.send(tenant_id, a_user, text_en, text_ar, kind="discovery_demo",
                              initiative_id=iid, lang=lang)
            return {"demo": True, "next": None}
        cell = store.resolve_cell(tenant_id, "initiative", iid, D.BRIEF_DTYPE)
        snap = raci.snapshot(cell, level="initiative", scope_id=iid, decision_type=D.BRIEF_DTYPE)
        snap["discovery"] = {"next_phase": n + 1}
        with store._db().get_cursor() as cur:
            store._require(cur, tenant_id, iid)
            did = store.insert_decision(cur, tenant_id=tenant_id, initiative_id=iid,
                                        decision_type=D.BRIEF_DTYPE,
                                        title=f"Start phase {n + 1} of the brief",
                                        source=D.PHASE_SOURCE, snapshot=snap)
            cur.execute("UPDATE decision_log SET subject_kind = %s, subject_key = %s WHERE id = %s",
                        (D.SUBJECT, f"phase:{n + 1}", did))
        await approvals.request_decision(tenant_id=tenant_id, initiative=ini, decision_id=did,
                                         en=text_en, ar=text_ar, kind="phase_next", lang=lang)
        log.info("discovery_demo_posted", tenant_id=tenant_id, initiative_id=iid, phase=n,
                 decision_id=did)
        return {"demo": True, "next": n + 1, "decision_id": did}
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_phase_done_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:300])
        return {}


async def start_next_phase(tenant_id: str, ini: dict, user: dict, lang: str = "en") -> str:
    """▶️ on the demo card: phase n+1 is planned (same brief, its criteria)."""
    iid = ini["id"]
    dec = pending_phase(tenant_id, iid)
    if not dec:
        return ""
    _decide_row(tenant_id, iid, int(dec["id"]), user["id"], status="active",
                outcome="start next phase", source=D.PHASE_SOURCE)
    n = int((dec.get("raci_snapshot") or {}).get("discovery", {}).get("next_phase") or 2)
    ini2, st = D.load(tenant_id, iid)
    st["phase"] = n
    st.setdefault("phases_started", []).append({"phase": n, "at": D.now_iso(), "by": user["id"]})
    D.save_state(tenant_id, iid, st)
    D._db().execute("UPDATE initiatives SET status = 'planning', updated_at = now() WHERE id = %s "
                    "AND tenant_id = %s AND status = 'done'", (iid, tenant_id))
    from initiatives import gates  # noqa: PLC0415
    gates.schedule_plan(tenant_id, iid, requested_by=user["id"], key=f"phase-{n}",
                        note=f"Phase {n} of the approved brief starts now.", trigger="owner")
    log.info("discovery_next_phase", tenant_id=tenant_id, initiative_id=iid, phase=n)
    return _t(f"▶️ Phase {n} starts — I'm planning it now (its acceptance criteria are in the brief).",
              f"▶️ بلّشت المرحلة {n} — عم خطّطها هلّق (شروط قبولها بالملخّص).", lang)


async def revise_for_phase(tenant_id: str, ini: dict, user: dict, note: str,
                           lang: str = "en") -> str:
    """✏️ on the demo card: the brief is revised (new version, the owner's note)
    before the next phase — approved again, then that phase is planned."""
    iid = ini["id"]
    dec = pending_phase(tenant_id, iid)
    if not dec:
        return ""
    _decide_row(tenant_id, iid, int(dec["id"]), user["id"], status="rejected",
                outcome="revise the brief first: " + (note or "")[:1500], source=D.PHASE_SOURCE)
    n = int((dec.get("raci_snapshot") or {}).get("discovery", {}).get("next_phase") or 2)
    ini2, st = D.load(tenant_id, iid)
    st.update(stage=STEP_BRIEF, required=True, next_phase=n, deferred={"next": "planning"})
    D.save_state(tenant_id, iid, st)
    D._db().execute("UPDATE initiatives SET status = 'discovery', updated_at = now() WHERE id = %s "
                    "AND tenant_id = %s AND status = 'done'", (iid, tenant_id))
    schedule(tenant_id, iid, STEP_BRIEF, key=f"phase{n}-revise-{dec['id']}", note=note)
    return _t("✏️ Noted — I'm revising the brief with your change; the next phase starts after "
              "you approve it.",
              "✏️ تمام — عم عدّل الملخّص بتعديلك؛ المرحلة الجاية بتبلّش بعد ما تعتمده.", lang)


async def _notify_owner(tenant_id: str, ini: dict, en: str, ar: str) -> None:
    try:
        from initiatives import gates, notify  # noqa: PLC0415
        _snap, a_user = gates._a_user(tenant_id, ini["id"], D.BRIEF_DTYPE)
        await notify.send(tenant_id, a_user, en, ar, kind="discovery", initiative_id=ini["id"],
                          lang=D.state_of(ini).get("lang") or "en")
    except Exception as e:  # noqa: BLE001
        log.warning("discovery_notify_failed", initiative_id=ini.get("id"), error=str(e)[:200])
