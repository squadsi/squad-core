"""initiatives/gates.py — Projects Phase 3a/3b/3c human gates.

  plan        Squad drafts the Feature ▸ Milestone plan (durable job
              "initiative.plan", LLM) → PROPOSED plan_approval → the A
              approves (/project approve) or asks for changes (/project change)
  check-in    before each milestone after the first: a short summary — the
              next goal, how Squad will split it (the milestone is detailed
              NOW, rolling wave), what changed — the A confirms (/project go |
              /project approve) or edits (/project change <what changed>);
              the A's words are active decisions (R3.5)
  done        all specs merged → Jev "milestone done per acceptance?" (shadow,
              logged) + the A confirms; "something is missing" adds a follow-up
              spec to the same milestone
All A messages go through initiatives.approvals.request_decision (approver
delivery, flag-gated: shadow = opted users only) with the 24 h escalation.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from cost.context import project_attributed
from initiatives import flag, test_guard  # test_guard: 2026-11-03 tests only on request
from observability.logging import get_logger

log = get_logger(__name__)

JOB_PLAN = "initiative.plan"
SEAM_DONE = "execution.milestone_done"
# 2026-10-27: a plan draft that came back empty is retried by the durable queue
# (exponential backoff, SQ_JOB_BACKOFF_BASE_S) up to this many attempts; the
# owner hears ONCE ("couldn't prepare the plan — retrying" + 🔄 Try again) and
# the last failed attempt dead-letters the job → an ops Attention item.
PLAN_MAX_ATTEMPTS = 4
PLAN_STATE_KEY = "plan"          # charter_json.plan = {failed_at, attempt, reason}


class PlanDraftEmpty(Exception):
    """Retryable: the LLM returned no usable plan (empty / cut / unparsable)."""


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def schedule_plan(tenant_id: str, initiative_id: str, *, requested_by: str = "squad",
                  note: str = "", key: str = "auto", trigger: str = "",
                  delay_s: float = 0, asked_at: float = 0) -> Optional[dict]:
    """Enqueue the plan draft. Auto triggers (review closed / NEW charter
    approved) dedupe on 'auto'; explicit requests pass a unique key.
    2026-10-29: the job carries WHO asked (trigger owner | answers | auto —
    initiatives/plan_guard.py: one draft at a time, automatic redrafts
    rate-limited) and WHEN (asked_at)."""
    try:
        if not flag.is_active(tenant_id):
            return None
        import time  # noqa: PLC0415

        from initiatives import plan_guard  # noqa: PLC0415
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(JOB_PLAN, {"tenant_id": tenant_id, "initiative_id": initiative_id,
                                     "requested_by": requested_by, "note": note[:2000],
                                     "key": key, "trigger": plan_guard.trigger_of(key, trigger),
                                     "asked_at": asked_at or time.time()},
                          idempotency_key=f"{JOB_PLAN}:{initiative_id}:{key}",
                          tenant_id=tenant_id, max_attempts=PLAN_MAX_ATTEMPTS,
                          delay_s=delay_s)
    except Exception as e:
        log.warning("project_plan_enqueue_failed", tenant_id=tenant_id,
                    initiative_id=initiative_id, error=str(e)[:300])
        return None


def _charter(ini: dict) -> dict:
    versions = (ini.get("charter_json") or {}).get("versions") or []
    return versions[-1] if versions else {}


def _repos(tenant_id: str, initiative_id: str) -> list[str]:
    from initiatives import store  # noqa: PLC0415
    # 2026-10-31: a linked repo without a stored name showed its raw id (proj_…)
    # on the plan card — the workspace's name for it instead
    by_id = _repo_names(tenant_id)
    names = [r.get("repo_name") or by_id.get(r["project_id"]) or r["project_id"]
             for r in store.initiative_repos(tenant_id, initiative_id)]
    if not names:
        names = [r["name"] for r in store.tenant_repos(tenant_id)]
    return names


def _repo_names(tenant_id: str) -> dict:
    """project_id → the repo's Squad name (the code map stores the atlas
    folder name; specs must name the repo the way the customer sees it)."""
    from initiatives import store  # noqa: PLC0415
    return {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}


def _validate(plan: dict, gf: dict, checks: Optional[dict] = None) -> dict:
    """validate_plan + (new builds, Phase 5) the foundation milestone check +
    (2026-10-27) the owner's reuse / read-only decisions and the rework of a
    changed decision (checks = {reuse, read_only, candidates})."""
    from initiatives import plan as pl  # noqa: PLC0415
    v = pl.validate_plan(plan)
    extra: list = []
    if gf.get("block"):
        extra += pl.foundation_problems(plan, tests=(checks or {}).get("tests", True))
    if checks:
        from initiatives import decision_change, entities  # noqa: PLC0415
        extra += entities.decision_violations(plan, checks.get("reuse") or {},
                                              checks.get("read_only") or ())
        extra += decision_change.rework_problems(plan, checks.get("candidates") or [])
        if checks.get("design"):  # 2026-10-28: the parent's design system is carried
            from initiatives import design_inherit  # noqa: PLC0415
            extra += design_inherit.plan_problems(plan)
        if checks.get("start"):   # 2026-10-29: ♻️ what exists + 📏 customer rules bind
            from initiatives import start_check  # noqa: PLC0415
            extra += start_check.plan_problems(plan, checks["start"].get("binding") or {},
                                               checks["start"].get("repos") or [])
        if checks.get("focus"):   # 2026-10-29: the owner's per-item inventory decisions
            from initiatives import inventory_focus  # noqa: PLC0415
            extra += inventory_focus.plan_problems(plan, checks["focus"])
        if checks.get("constraints"):   # 2026-10-29: every binding decision is checked
            from initiatives import constraints  # noqa: PLC0415
            extra += constraints.plan_problems(plan, checks["constraints"],
                                               skip=("read_only", "reuse_storage"))
        if checks.get("keep_ini"):      # 2026-10-29: items the owner KEPT on the diff card
            from initiatives import plan_diff  # noqa: PLC0415
            extra += plan_diff.validation_problems(checks["keep_ini"], plan)
        if checks.get("brief"):   # 2026-10-31: the approved brief's criteria are cited
            from initiatives import discovery  # noqa: PLC0415
            extra += discovery.plan_problems(plan, checks["brief"])
    if extra:
        v = {**v, "ok": False, "errors": list(v["errors"]) + extra}
    return v


def name_repos(plan: dict, names: dict) -> dict:
    """A spec whose repo is a Squad project id (proj_…) gets the repo's name
    (the plan card showed the raw id). In place; PURE."""
    for f in (plan or {}).get("features") or []:
        for m in f.get("milestones") or []:
            for sp in m.get("specs") or []:
                r = str(sp.get("repo") or "")
                if r in (names or {}):
                    sp["repo"] = names[r]
    return plan


def _a_user(tenant_id: str, initiative_id: str, dtype: str) -> tuple:
    from initiatives import raci, store  # noqa: PLC0415
    cell = store.resolve_cell(tenant_id, "initiative", initiative_id, dtype)
    snap = raci.snapshot(cell, level="initiative", scope_id=initiative_id, decision_type=dtype)
    return snap, store.get_user(cell.get("A") or "", tenant_id) or {}


# ── 3a: plan ─────────────────────────────────────────────────────────────

def _ids_plan(tenant_id: str, initiative_id: str, *_a, **_kw) -> dict:
    """Billing attribution (cost.context.project_attributed)."""
    return {"tenant_id": tenant_id, "initiative_id": initiative_id}


def _ids_milestone(tenant_id: str, ini: dict, m: dict, *_a, **_kw) -> dict:
    return {"tenant_id": tenant_id, "initiative_id": (ini or {}).get("id"),
            "milestone_id": (m or {}).get("id"), "feature_id": (m or {}).get("epic_id")}


@project_attributed("plan", _ids_plan)
async def draft_plan(tenant_id: str, initiative_id: str, *, note: str = "",
                     requested_by: str = "squad", lang: str = "", send: bool = True,
                     attempt: int = 1) -> dict:
    """Draft → validate (one repair round) → PROPOSED plan_approval → ask the A.
    attempt = the durable job's attempt (1 = first): an empty draft tells the
    A only on the first attempt; later attempts retry silently."""
    from initiatives import approvals, code_map, memory, plan_store, store  # noqa: PLC0415
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    out: dict[str, Any] = {"ok": False}
    if not flag.is_active(tenant_id):
        out["reason"] = "flag_off"
        return out
    ini = store.get(tenant_id, initiative_id)
    if not ini or ini.get("status") != "planning":
        out["reason"] = f"status {(ini or {}).get('status')}"
        return out
    from initiatives import architecture  # noqa: PLC0415 — never-silent architecture
    # 2026-10-26: the plan job carried no language → English cards to an Arabic owner
    lang = lang or architecture.project_lang(ini)
    from initiatives import discovery  # noqa: PLC0415 — 2026-10-31
    if discovery.blocks_plan(ini):
        # Discovery is open: no architecture, no plan before the Product Brief is approved
        log.info("project_plan_waits_discovery", tenant_id=tenant_id, initiative_id=initiative_id)
        out["reason"] = "discovery_open"
        return out
    if send:
        # 2026-10-26 owner: architecture is decided at kickoff, BEFORE the plan —
        # never discovered at plan time. The plan waits for those cards.
        blocking = await architecture.kickoff_gate(tenant_id, ini, lang=lang)
        if blocking:
            log.info("project_plan_waits_architecture", tenant_id=tenant_id,
                     initiative_id=initiative_id, open=len(blocking))
            out.update(reason="architecture_open", architecture_questions=blocking)
            return out
        # 2026-10-27 owner: the plan is drafted ONLY when every blocking
        # question is answered — never next to an open one
        from initiatives import question_queue  # noqa: PLC0415
        waiting = question_queue.open_rows(tenant_id, initiative_id)
        if waiting:
            await question_queue.advance(tenant_id, initiative_id)   # the head is on screen
            log.info("project_plan_waits_questions", tenant_id=tenant_id,
                     initiative_id=initiative_id, open=len(waiting))
            out.update(reason="questions_open", questions=[int(r["id"]) for r in waiting])
            return out
        # 2026-10-29 (Acme Funnels forensics §1): what already exists and the
        # customer's guidance rules are decided before ANY plan is drafted — a sheet
        # approved before this check existed gets its cards here, one at a time
        from initiatives import start_check  # noqa: PLC0415
        chk = await start_check.gate(tenant_id, ini, charter=_charter(ini),
                                     state=(ini.get("charter_json") or {}).get("kickoff") or {},
                                     stage="plan", lang=lang)
        if chk["held"]:
            log.info("project_plan_waits_start_check", tenant_id=tenant_id,
                     initiative_id=initiative_id, asked=chk["asked"], open=chk["open"])
            out.update(reason="start_check_open", questions=chk["asked"] or chk["open"])
            return out
    if send:
        # every blocking question is answered here: their escalation timers
        # are obsolete (never chase the owner for a decision he already made)
        from initiatives import escalation  # noqa: PLC0415
        await asyncio.to_thread(escalation.obsolete_stale, tenant_id, initiative_id)
    charter = _charter(ini)
    from initiatives import greenfield  # noqa: PLC0415 — Phase 5 (new builds)
    if greenfield.needs_repo(tenant_id, ini):
        # a NEW build with no repo yet: the plan would land on an unrelated
        # repo — wait for the customer's empty repo (the card + poll) instead
        greenfield.start_wait(tenant_id, ini, user_id=requested_by, lang=lang)
        out["reason"] = "waiting_repo"
        return out
    rows = await asyncio.to_thread(code_map.code_list, tenant_id, initiative_id)
    repos = _repos(tenant_id, initiative_id)
    # 2026-10-27 (Acme Funnels): the planner sees the EXISTING ENTITIES the
    # inventory confirmed, the owner's reuse / read-only decisions bind the plan,
    # and a decision changed mid-project brings its rework context
    from initiatives import decision_change, entities  # noqa: PLC0415
    names = _repo_names(tenant_id)
    ents = entities.extract(rows, names)
    summary = await asyncio.to_thread(entities.inventory_summary, tenant_id, initiative_id)
    read_only = await asyncio.to_thread(entities.read_only_for, tenant_id, initiative_id)
    reuse_dec = await asyncio.to_thread(entities.reuse_for, tenant_id, initiative_id)
    want = entities.nouns(" ".join(str(x) for x in (
        ini.get("name"), ini.get("goal"), charter.get("goal"), charter.get("scope_in"), note)
        if x))
    change_st = decision_change.state_of(ini)
    change_blk = decision_change.change_block(change_st)
    # 2026-10-28 (Funnels Front shipped a placeholder stylesheet): an ACTIVE
    # design-system decision puts the parent's design system into the plan prompt
    # and the plan must carry it (initiatives/design_inherit.py)
    from initiatives import design_inherit  # noqa: PLC0415
    dsn = await asyncio.to_thread(design_inherit.block, tenant_id, initiative_id)
    checks = {"reuse": reuse_dec, "read_only": read_only, "design": bool(dsn.get("block")),
              "candidates": (change_st.get("candidates") or []) if change_blk else []}
    from initiatives import inventory_focus, start_check  # noqa: PLC0415
    checks["start"] = {"binding": await asyncio.to_thread(start_check.binding, tenant_id,
                                                          initiative_id),
                       "repos": await asyncio.to_thread(store.tenant_repos, tenant_id)}
    checks["focus"] = inventory_focus.decided(ini)
    from initiatives import constraints  # noqa: PLC0415
    checks["constraints"] = await asyncio.to_thread(constraints.collect, tenant_id, initiative_id)
    checks["keep_ini"] = ini
    start_blk = await asyncio.to_thread(start_check.prompt_block, tenant_id, initiative_id)
    focus_blk = inventory_focus.prompt_block(ini)
    gf: dict = {"block": "", "clashes": []}
    if ini.get("kind") == "new" and greenfield.enabled(tenant_id):
        gf = await asyncio.to_thread(greenfield.plan_block, tenant_id, ini, charter)
        log.info("project_plan_greenfield", tenant_id=tenant_id, initiative_id=initiative_id,
                 clashes=len(gf.get("clashes") or []),
                 # NOT stack= — structlog's ConsoleRenderer treats "stack" as a
                 # traceback string ("\n" + stack) and a bool there raised TypeError
                 has_stack=bool(gf.get("stack")))
    arch_block = await asyncio.to_thread(
        architecture.context_block, tenant_id, initiative_id,
        query=f"{ini.get('goal') or ''} {charter.get('goal') or ''} {note}")
    # 2026-10-31: the approved Product Brief binds the plan — the current phase only,
    # its acceptance criteria cited by id (initiatives/discovery.py)
    brief_blk = discovery.plan_block(ini)
    checks["brief"] = discovery.plan_checks(ini)
    checks["tests"] = await asyncio.to_thread(test_guard.requested, tenant_id, initiative_id)
    extra = "\n\n".join(x for x in (brief_blk, gf.get("block") or "", arch_block, change_blk, dsn.get(
        "block") or "", start_blk, focus_blk, test_guard.brief_mark(checks["tests"])) if x)
    mem = await asyncio.to_thread(
        memory.select, tenant_id, initiative_id,
        text=f"{ini.get('goal') or ''} {charter.get('goal') or ''} {note}",
        files=[r.get("file_path") for r in rows[:400]], purpose="plan", ref=initiative_id,
        budget=memory.token_cap() * 2)
    prompt = pl.plan_prompt(initiative=ini, charter=charter, decisions_block=mem["block"],
                            code_block=pl.code_block(rows, names, want=want, summary=summary,
                                                     read_only=read_only),
                            repos=repos, note=note, lang=lang, extra=extra)
    raw = await asyncio.to_thread(pl.llm_json, pl.PLAN_SYSTEM, prompt)
    plan = test_guard.filter_plan(pl.normalize_plan(raw), checks["tests"])[0]
    v = _validate(plan, gf, checks)
    if not v["ok"] and plan.get("features"):
        fix = (prompt + "\n\nYour previous plan had these problems — return the whole plan "
               "again with them fixed:\n- " + "\n- ".join(v["errors"][:10]) + "\nPrevious plan:\n"
               + __import__("json").dumps(raw, ensure_ascii=False)[:8000])
        raw2 = await asyncio.to_thread(pl.llm_json, pl.PLAN_SYSTEM, fix)
        plan2 = test_guard.filter_plan(pl.normalize_plan(raw2), checks["tests"])[0]
        v2 = _validate(plan2, gf, checks)
        if plan2.get("features") and (v2["ok"] or len(v2["errors"]) < len(v["errors"])):
            plan, v = plan2, v2
    snap, a_user = _a_user(tenant_id, initiative_id, "plan_approval")
    name = ini.get("name") or initiative_id
    if not plan.get("features"):
        log.warning("project_plan_draft_empty", tenant_id=tenant_id, initiative_id=initiative_id,
                    attempt=attempt, features_raw=len((raw or {}).get("features") or []),
                    errors=len(v.get("errors") or []))
        out["reason"] = "llm_empty"
        if send:
            mark_plan_failed(tenant_id, initiative_id, attempt=attempt)
            if attempt <= 1:
                # 2026-10-27 owner: say it plainly, in his language, with ONE
                # button (🔄 Try again — the guide step while the marker is set);
                # the job retries by itself (backoff) — no typed command, no id
                from initiatives import notify  # noqa: PLC0415
                res = await notify.send(
                    tenant_id, a_user, failed_text(name, "en"), failed_text(name, "ar"),
                    kind="plan_failed", initiative_id=initiative_id, lang=lang)
                out["notified"] = bool(res.get("sent"))
        return out
    clear_plan_failed(tenant_id, initiative_id, ini)
    post = evidence_pass(plan, ents, reuse=reuse_dec, read_only=read_only,
                         candidates=checks["candidates"], lang=lang)
    v = _validate(plan, gf, checks)
    out.update(overlaps=post["overlaps"], rejected_assumptions=post["rejected"],
               reconciliation=post["reconciliation"], rework_added=post["rework_added"])
    log.info("project_plan_evidence", tenant_id=tenant_id, initiative_id=initiative_id,
             entities=len(ents), overlaps=len(post["overlaps"]),
             rejected_assumptions=len(post["rejected"]),
             reconciliation=post["reconciliation"], rework_added=len(post["rework_added"]),
             read_only=len(read_only))
    name_repos(plan, names)   # 2026-10-31: never a raw proj_… id on the plan card
    did = plan_store.propose_plan(tenant_id=tenant_id, initiative_id=initiative_id, plan=plan,
                                  validation=v, snapshot=snap, note=note, injected=mem)
    technical = not is_plain_audience(a_user)
    rnames = tuple(r.get("name") or "" for r in checks["start"]["repos"])
    clash_en = greenfield.clash_text(gf.get("clashes") or [], "en")
    clash_ar = greenfield.clash_text(gf.get("clashes") or [], "ar")
    out.update(ok=True, decision_id=did, validation=v, plan=plan,
               clashes=gf.get("clashes") or [],
               text_en="\n\n".join(x for x in (pl.render(plan, "en", technical=technical,
                                                          validation=v, repo_names=rnames),
                                                clash_en) if x),
               text_ar="\n\n".join(x for x in (pl.render(plan, "ar", technical=technical,
                                                          validation=v, repo_names=rnames),
                                                clash_ar) if x))
    # 2026-10-29: an inventory accepted in bulk without a review is said again here
    uv = inventory_focus.unreviewed(ini)
    if uv:
        out["text_en"] += "\n\n" + inventory_focus.unreviewed_line(uv, "en")
        out["text_ar"] += "\n\n" + inventory_focus.unreviewed_line(uv, "ar")
    # 2026-10-29: which binding decisions each milestone satisfies (✓) / breaks (✗) + the
    # REAL design-system files the UI steps must use (the owner can correct them)
    from initiatives import design_sources  # noqa: PLC0415
    for lg in ("en", "ar"):
        cl = constraints.card_lines(plan, checks["constraints"], lg)
        cl += design_sources.card_lines(dsn.get("resolved") or [], lg)
        if cl:
            out[f"text_{lg}"] += "\n\n" + "\n".join(cl)
    if send:
        tail_en = (f"\n\nReply /project approve {initiative_id} to start, or /project change "
                   f"{initiative_id} <what to change>.")
        tail_ar = (f"\n\nردّ /project approve {initiative_id} لنبلّش، أو /project change "
                   f"{initiative_id} <شو بدك تغيّر>.")
        warn = warn_ar = ""
        if not v["ok"]:
            warn = warn_ar = "\n\n⚠️ " + "; ".join(v["errors"][:3])
        # architecture is never a silent assumption: one decision card per
        # undecided topic, answered BEFORE the plan can be approved
        arch = await architecture.ask_for_plan(tenant_id, ini, did, plan, lang=lang)
        out["architecture_questions"] = arch
        # 2026-10-29: a plan step that does what a customer rule forbids → its own 📏 card
        # (never a silent plan); the draft is withdrawn and redrafted after the answer
        sc = await start_check.gate(tenant_id, ini, charter=charter, stage="plan", lang=lang,
                                    plan={**plan, "_decision_id": did})
        arch = list(arch or []) + list(sc.get("asked") or [])
        # 2026-10-27: the plan would create what already exists → ♻️ / ➕ / 🆕 card,
        # never a silent assumption (initiatives/reuse.py)
        from initiatives import reuse  # noqa: PLC0415
        reuse_q = await reuse.ask_for_plan(tenant_id, ini, did, post["overlaps"], lang=lang) \
            if post["overlaps"] else []
        out["reuse_questions"] = reuse_q
        arch = list(arch or []) + list(reuse_q)
        # 2026-10-31 (Alex, ini_677e5dfb8a): a question a decided fact already
        # answers was recorded as decided (initiatives/decided_facts.py) — it
        # never holds / withdraws this draft; ONE short note replaces its cards
        from initiatives import decided_facts as dfx  # noqa: PLC0415
        still = await asyncio.to_thread(dfx.still_open, tenant_id, arch)
        skipped = [d for d in arch if d and int(d) not in still]
        if skipped:
            await dfx.notify_skipped(tenant_id, ini, skipped, lang)
            out["already_decided"] = skipped
        arch = still
        from initiatives import question_queue  # noqa: PLC0415
        if arch or question_queue.open_rows(tenant_id, initiative_id):
            # 2026-10-27 owner: never a plan card while a question is open — this
            # draft is withdrawn (system) and redrafted after the last answer
            # (architecture._follow_up); only the first question is on screen
            await withdraw_plan(tenant_id, initiative_id, did,
                                reason="drafted before the architecture answers", lang=lang)
            out.update(ok=False, reason="architecture_open", withdrawn=did)
            log.info("project_plan_held_for_questions", tenant_id=tenant_id,
                     initiative_id=initiative_id, decision_id=did, asked=len(arch))
            return out
        tail_en, tail_ar = warn + tail_en, warn_ar + tail_ar
        # 2026-10-29 (forensics §1.3): nothing disappears silently — the draft vs the
        # approved / shown plan, every draft withdrawn since and the sheet
        from initiatives import plan_diff  # noqa: PLC0415
        dif = await asyncio.to_thread(plan_diff.compute, tenant_id, ini, plan, did, charter)
        out["plan_diff"] = {k: dif.get(k) for k in ("dropped", "added", "changed", "withdrawn")}
        for lg in ("en", "ar"):
            sl = plan_diff.summary_lines(dif, lg)
            if sl:
                out[f"text_{lg}"] += "\n\n" + "\n".join(sl)
        msg = dict(
            kind="plan_approval", lang=lang,
            en=f"Project '{name}': here is the plan.\n\n{out['text_en']}{tail_en}",
            ar=f"مشروع «{name}»: هاي الخطة.\n\n{out['text_ar']}{tail_ar}",
            card_en=f"Project '{name}': here is the plan.\n\n{out['text_en']}{warn}",
            card_ar=f"مشروع «{name}»: هاي الخطة.\n\n{out['text_ar']}{warn_ar}",
            consult_card_en=f"Project '{name}': the plan is ready for the decision-maker. "
                            f"Anything to add?",
            consult_card_ar=f"مشروع «{name}»: الخطة جاهزة لصاحب القرار. في ملاحظات؟",
            consult_en=f"Project '{name}': the plan is ready for the decision-maker. Comments? "
                       f"/project comment {initiative_id} <note>",
            consult_ar=f"مشروع «{name}»: الخطة جاهزة لصاحب القرار. ملاحظات؟ "
                       f"/project comment {initiative_id} <ملاحظة>")
        try:    # the card that waits behind the 🧾 diff card is sent from this copy
            store.update_snapshot(tenant_id, did, {"plan_msg": msg})
        except Exception as e:
            log.warning("project_plan_msg_store_failed", initiative_id=initiative_id,
                        error=str(e)[:200])
        if dif.get("dropped"):
            # the dropped items are decided FIRST (one card on screen); the plan card
            # follows the answer (plan_diff.follow_up → present_plan)
            out["diff_question"] = await plan_diff.ask(tenant_id, ini, did, dif, lang=lang)
            out.update(reason="plan_diff_open")
            log.info("project_plan_held_for_diff", tenant_id=tenant_id,
                     initiative_id=initiative_id, decision_id=did,
                     dropped=len(dif["dropped"]))
            return out
        # the plan card itself (the same texts as msg — kept literal so the Arabic-copy
        # harvester sees the kind; tests/test_notify_lang_ar.py)
        else:
            await approvals.request_decision(
                tenant_id=tenant_id, initiative=ini, decision_id=did, kind="plan_approval",
                lang=lang,
                en=f"Project '{name}': here is the plan.\n\n{out['text_en']}{tail_en}",
                ar=f"مشروع «{name}»: هاي الخطة.\n\n{out['text_ar']}{tail_ar}",
                card_en=f"Project '{name}': here is the plan.\n\n{out['text_en']}{warn}",
                card_ar=f"مشروع «{name}»: هاي الخطة.\n\n{out['text_ar']}{warn_ar}",
                consult_card_en=f"Project '{name}': the plan is ready for the decision-maker. "
                                f"Anything to add?",
                consult_card_ar=f"مشروع «{name}»: الخطة جاهزة لصاحب القرار. في ملاحظات؟",
                consult_en=f"Project '{name}': the plan is ready for the decision-maker. Comments? "
                           f"/project comment {initiative_id} <note>",
                consult_ar=f"مشروع «{name}»: الخطة جاهزة لصاحب القرار. ملاحظات؟ "
                           f"/project comment {initiative_id} <ملاحظة>")
    return out


async def present_plan(tenant_id: str, initiative_id: str, decision_id: int) -> dict:
    """Send the plan card that waited behind its 🧾 diff card (the stored message
    + the owner's decided drops). Never raises."""
    try:
        from initiatives import approvals, plan_diff, store  # noqa: PLC0415
        ini = store.get(tenant_id, initiative_id) or {}
        dec = store.get_decision(tenant_id, int(decision_id)) or {}
        if dec.get("status") != "proposed":
            return {"sent": False, "reason": f"status {dec.get('status')}"}
        msg = dict((dec.get("raci_snapshot") or {}).get("plan_msg") or {})
        if not msg:
            return {"sent": False, "reason": "no stored plan message"}
        dropped = {k: v for k, v in (plan_diff.state(ini).get("dropped") or {}).items()
                   if int(v.get("plan") or 0) == int(decision_id)}
        if dropped:
            for lg, keys in (("en", ("en", "card_en")), ("ar", ("ar", "card_ar"))):
                line = plan_diff.summary_lines({}, lg, decided={
                    k: {"label": v.get("label_ar") if lg == "ar" else v.get("label")}
                    for k, v in dropped.items()})[0]
                for k in keys:
                    if msg.get(k):
                        msg[k] = f"{msg[k]}\n\n{line}"
        res = await approvals.request_decision(tenant_id=tenant_id, initiative=ini,
                                               decision_id=int(decision_id), **msg)
        return {"sent": True, **(res or {})}
    except Exception as e:
        log.warning("project_plan_present_failed", initiative_id=initiative_id,
                    error=str(e)[:300])
        return {"sent": False, "reason": "error"}


def evidence_pass(plan: dict, ents: list, *, reuse: dict, read_only: list,
                  candidates: list, lang: str = "en") -> dict:
    """PURE (mutates plan): the inventory evidence rules on a drafted plan.
      * assumptions that doubt / deny what the inventory confirmed are REJECTED
        (removed) and their nouns asked on the ♻️ card instead;
      * overlaps: steps creating an entity that exists in another repo (nouns
        the owner already decided are skipped);
      * a module the owner kept separate ('new') → a data reconciliation goal;
      * a changed decision's rework the draft missed → rework.change."""
    from initiatives import decision_change, entities  # noqa: PLC0415
    rejected = entities.contradicted(plan.get("assumptions") or [], ents)
    if rejected:
        drop = {r["idx"] for r in rejected}
        plan["assumptions"] = [a for i, a in enumerate(plan.get("assumptions") or [])
                               if i not in drop]
    overlaps = entities.overlaps(plan, ents, read_only=read_only,
                                 forced=[n for r in rejected for n in r["nouns"]],
                                 decided=list(reuse))
    separate = {n: d.get("repos") or [] for n, d in reuse.items() if d.get("choice") == "new"}
    recon = entities.ensure_reconciliation(plan, separate, lang)
    added = decision_change.apply_rework(plan, candidates) if candidates else []
    return {"rejected": rejected, "overlaps": overlaps, "reconciliation": recon,
            "rework_added": added}


async def withdraw_plan(tenant_id: str, initiative_id: str, decision_id: int, *,
                        reason: str, lang: str = "") -> bool:
    """A PROPOSED plan drafted before the blocking questions were answered is
    withdrawn by the SYSTEM (status superseded, decided_by NULL — nobody
    approved or rejected anything); its cards close with a plain line. The
    plan is redrafted after the last answer. Never raises."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        if not plan_store.withdraw(tenant_id, initiative_id, int(decision_id), reason):
            return False
        log.info("project_plan_withdrawn", tenant_id=tenant_id, initiative_id=initiative_id,
                 decision_id=int(decision_id), actor="system")
        from initiatives import escalation  # noqa: PLC0415
        escalation.cancel_for_decision(tenant_id, int(decision_id), reason="plan withdrawn")
        try:
            from chat import actions  # noqa: PLC0415

            def line(a: dict) -> str:
                lg = ((a.get("subject_json") or {}).get("lang") or lang or "en")
                return _t("↩️ This plan was withdrawn — it was written before your answers. "
                          "You'll get a new plan right after the last question.",
                          "↩️ انسحبت هالخطة — انكتبت قبل أجوبتك. رح توصلك خطة جديدة مباشرة "
                          "بعد آخر سؤال.", lg)
            await actions.close_decision(tenant_id, int(decision_id), line)
        except Exception as e:
            log.warning("project_plan_withdraw_cards_failed", error=str(e)[:200])
        return True
    except Exception as e:
        log.warning("project_plan_withdraw_failed", tenant_id=tenant_id,
                    initiative_id=initiative_id, error=str(e)[:300])
        return False


# ── a plan draft that came back empty (2026-10-27) ─────────────────────

def failed_text(name: str, lang: str) -> str:
    """The A's line when the draft failed. PURE. No id, no typed command —
    the card's ONE button is 🔄 Try again (guide step 'replan')."""
    return _t(f"Project '{name}': I couldn't prepare the plan — retrying now.",
              f"مشروع «{name}»: ما قدرت حضّر الخطة، عم عيد المحاولة.", lang)


def plan_failed(ini: dict) -> dict:
    """charter_json.plan when the last draft failed and nothing replaced it. PURE."""
    st = ((ini or {}).get("charter_json") or {})
    st = st.get(PLAN_STATE_KEY) if isinstance(st, dict) else None
    return st if isinstance(st, dict) and st.get("failed_at") else {}


def mark_plan_failed(tenant_id: str, initiative_id: str, *, attempt: int) -> None:
    try:
        from initiatives import store  # noqa: PLC0415
        from initiatives.kickoff_state import now_iso  # noqa: PLC0415
        store.save_charter_key(tenant_id, initiative_id, PLAN_STATE_KEY,
                               {"failed_at": now_iso(), "attempt": int(attempt or 1),
                                "reason": "llm_empty"})
    except Exception as e:
        log.warning("project_plan_mark_failed_failed", initiative_id=initiative_id,
                    error=str(e)[:200])


def clear_plan_failed(tenant_id: str, initiative_id: str, ini: Optional[dict] = None) -> None:
    try:
        if ini is not None and not plan_failed(ini):
            return
        from initiatives import store  # noqa: PLC0415
        store.save_charter_key(tenant_id, initiative_id, PLAN_STATE_KEY, {})
    except Exception as e:
        log.warning("project_plan_clear_failed", initiative_id=initiative_id, error=str(e)[:200])


def _plan_job_active(tenant_id: str, initiative_id: str) -> bool:
    """A plan draft of this project already queued / running (a retry waits)."""
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        with dq._cursor() as cur:
            cur.execute("SELECT 1 FROM jobs WHERE queue = 'agent' AND tenant_id = %s "
                        "AND job_type = %s AND status IN ('queued', 'leased') "
                        "AND payload->>'initiative_id' = %s LIMIT 1",
                        (tenant_id, JOB_PLAN, initiative_id))
            return cur.fetchone() is not None
    except Exception as e:
        log.warning("project_plan_active_check_failed", error=str(e)[:200])
        return False


def retry_plan(tenant_id: str, ini: dict, *, user_id: str) -> dict:
    """🔄 Try again (the A's button on a failed draft): a fresh plan job, unless
    one is already queued / running (its own backoff retries are on the way).
    The marker is cleared, so the tracker says 'drafting' again. Never raises."""
    iid = ini["id"]
    if (ini.get("status") or "") != "planning":
        return {"queued": False, "reason": f"status {ini.get('status')}"}
    if pending_gate(tenant_id, iid):
        # an old 🔄 card pressed after the plan arrived: the plan is the next step
        clear_plan_failed(tenant_id, iid)
        return {"queued": False, "reason": "plan_ready"}
    if _plan_job_active(tenant_id, iid):
        clear_plan_failed(tenant_id, iid)
        log.info("project_plan_retry_already_queued", tenant_id=tenant_id, initiative_id=iid)
        return {"queued": False, "reason": "already_queued"}
    import uuid  # noqa: PLC0415
    note = ""
    try:   # the same binding note the post-answers draft carries (architecture._follow_up)
        from initiatives import architecture  # noqa: PLC0415
        done = architecture.answered(tenant_id, iid)
        if done:
            note = "Architecture decided by the decision-maker (binding): " + "; ".join(
                a["text"] for a in done)
    except Exception as e:
        log.warning("project_plan_retry_note_failed", initiative_id=iid, error=str(e)[:200])
    job = schedule_plan(tenant_id, iid, requested_by=user_id or "squad", note=note[:2000],
                        key=f"retry:{uuid.uuid4().hex[:12]}")
    if job:
        clear_plan_failed(tenant_id, iid)
    log.info("project_plan_retry", tenant_id=tenant_id, initiative_id=iid,
             job=(job or {}).get("id"), actor=user_id or "squad")
    return {"queued": bool(job), "job": (job or {}).get("id")}


async def run_plan_job(job: dict, ctx) -> None:
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    attempt = int(job.get("attempts") or 1)
    cap = int(job.get("max_attempts") or PLAN_MAX_ATTEMPTS)
    tid, iid = (p.get("tenant_id") or "").strip(), (p.get("initiative_id") or "").strip()
    # 2026-10-29 (forensics §1.3: 4 drafts in 2.5 min): one draft at a time,
    # automatic redrafts rate-limited, a covered request skipped
    import time  # noqa: PLC0415

    from initiatives import plan_guard  # noqa: PLC0415
    started = time.time()
    adm = await asyncio.to_thread(plan_guard.admit, tid, iid, p, job_id=str(job.get("id") or ""))
    if adm["action"] in ("coalesce", "skip"):
        log.info("project_plan_job_not_run", job=job.get("id"), action=adm["action"],
                 why=adm["why"], initiative_id=iid)
        return
    if adm["action"] == "defer":
        schedule_plan(tid, iid, requested_by=p.get("requested_by") or "squad",
                      note=p.get("note") or "", trigger=adm.get("trigger") or "",
                      key=f"deferred:{int(started + adm['delay'])}", delay_s=adm["delay"],
                      asked_at=float(p.get("asked_at") or started))
        return
    try:
        res = await draft_plan(tid, iid, note=p.get("note") or "",
                               requested_by=p.get("requested_by") or "squad", attempt=attempt)
    finally:
        again = await asyncio.to_thread(plan_guard.done, tid, iid, started)
        if again:   # asked while this draft ran — ONE more draft with every note
            schedule_plan(tid, iid, requested_by=again.get("requested_by") or "squad",
                          note=again.get("note") or "", trigger=again.get("trigger") or "",
                          key=f"coalesced:{int(time.time())}",
                          asked_at=float(again.get("asked_at") or time.time()))
    log.info("project_plan_job_done", job=job.get("id"), ok=res.get("ok"),
             reason=res.get("reason"), decision_id=res.get("decision_id"), attempt=attempt)
    if res.get("reason") == "llm_empty":
        # 2026-10-27: never a silent dead end — the durable queue retries with
        # backoff; the LAST attempt dead-letters the job → ops Attention
        # ("durable jobs dead-lettered"), the A already has 🔄 Try again
        if attempt < cap:
            raise PlanDraftEmpty(f"plan_draft_empty attempt {attempt}/{cap}")
        from job_queue.durable_runner import PermanentJobError  # noqa: PLC0415
        raise PermanentJobError(f"plan_draft_empty after {attempt} attempts "
                                f"(model output unusable) initiative={p.get('initiative_id')}")


# ── 3b: check-in before each milestone ───────────────────────────────────

@project_attributed("checkin", _ids_milestone)
async def detail_milestone(tenant_id: str, ini: dict, m: dict, ms: list, *,
                           note: str = "") -> dict:
    """Rolling wave: split the milestone into specs NOW. {specs, changes, validation}."""
    from initiatives import code_map, entities, memory, plan_store  # noqa: PLC0415
    from initiatives import plan as pl  # noqa: PLC0415
    rows = await asyncio.to_thread(code_map.code_list, tenant_id, ini["id"])
    summary = await asyncio.to_thread(entities.inventory_summary, tenant_id, ini["id"])
    read_only = await asyncio.to_thread(entities.read_only_for, tenant_id, ini["id"])
    want = entities.nouns(f"{ini.get('name')} {m.get('title')} {m.get('outcome')} "
                          f"{' '.join(m.get('acceptance') or [])} {note}")
    mem = await asyncio.to_thread(
        memory.select, tenant_id, ini["id"],
        text=f"{m.get('title')} {m.get('outcome')} {' '.join(m.get('acceptance') or [])} {note}",
        files=[r.get("file_path") for r in rows[:400]], purpose="checkin", ref=f"m{m['id']}")
    merged = plan_store.merged_titles(ms)
    prompt = pl.detail_prompt(initiative=ini, milestone=m, decisions_block=mem["block"],
                              code_block=pl.code_block(rows, _repo_names(tenant_id),
                                                       want=want, summary=summary,
                                                       read_only=read_only),
                              repos=_repos(tenant_id, ini["id"]),
                              merged_titles=merged, note=note)
    from initiatives import architecture  # noqa: PLC0415 — vibe files + binding architecture
    arch_ctx = await asyncio.to_thread(
        architecture.context_block, tenant_id, ini["id"],
        query=f"{m.get('title')} {m.get('outcome')} {note}")
    if arch_ctx:
        prompt = f"{prompt}\n\n{arch_ctx}"
    from initiatives import design_inherit  # noqa: PLC0415 — parent design system
    dsn = await asyncio.to_thread(design_inherit.block, tenant_id, ini["id"])
    if dsn.get("block"):
        prompt = f"{prompt}\n\n{dsn['block']}"
    tests_ok = await asyncio.to_thread(test_guard.requested, tenant_id, ini["id"])  # 2026-11-03
    prompt = f"{prompt}\n\n{test_guard.brief_mark(tests_ok)}".rstrip()
    raw = await asyncio.to_thread(pl.llm_json, pl.DETAIL_SYSTEM, prompt)
    known = set(merged) | _other_titles(ms, m)
    specs, v = _split_checked(raw, known, m)
    if v["errors"]:
        # 2026-10-28: a split the A's ✅ Go could never confirm (a dependency
        # naming no step) was sent as-is — one repair round, never a dead card
        raw2 = await asyncio.to_thread(
            pl.llm_json, pl.DETAIL_SYSTEM,
            prompt + "\n\nYour previous split had these problems — return the whole list "
            "again with them fixed (every depends_on must be the EXACT title of a step of "
            "this goal or of an earlier goal):\n- " + "\n- ".join(v["errors"][:6]))
        specs2, v2 = _split_checked(raw2, known, m)
        if specs2 and not v2["errors"]:
            raw, specs, v = raw2, specs2, v2
        log.info("project_checkin_split_repaired", tenant_id=tenant_id, initiative_id=ini["id"],
                 milestone=m["id"], fixed=not v["errors"], errors=len(v["errors"]))
    if dsn.get("block"):
        ds_err = design_inherit.spec_problems(specs, label=f"milestone {m['n']}")
        if ds_err:  # one repair round, then surface what is still missing
            raw2 = await asyncio.to_thread(
                pl.llm_json, pl.DETAIL_SYSTEM,
                prompt + "\n\nYour previous split had this problem — return the whole list "
                "again with it fixed:\n- " + "\n- ".join(ds_err))
            specs2, v2 = _split_checked(raw2, known, m)
            if specs2 and not v2["errors"] and not design_inherit.spec_problems(specs2):
                raw, specs, v, ds_err = raw2, specs2, v2, []
        if ds_err:
            v = {**v, "warnings": ds_err + list(v.get("warnings") or [])}
    # 2026-10-27: the owner's reuse / read-only decisions — shown on the check-in
    # (⚠️); dispatch holds a step that would still build a second copy (reuse.precheck)
    reuse_dec = await asyncio.to_thread(entities.reuse_for, tenant_id, ini["id"])
    viol = entities.decision_violations({"features": [{"milestones": [{"specs": specs}]}]},
                                        reuse_dec, read_only)
    if viol:
        v = {**v, "warnings": viol + list(v.get("warnings") or [])}
    # 2026-10-29: the start decisions (♻️ what exists, 📏 customer rules) bind the split too —
    # one repair round, then ⚠️ on the check-in card
    from initiatives import start_check  # noqa: PLC0415
    st_err = await asyncio.to_thread(start_check.spec_problems, tenant_id, ini["id"], specs)
    if st_err:
        raw2 = await asyncio.to_thread(
            pl.llm_json, pl.DETAIL_SYSTEM,
            prompt + "\n\n" + start_check.prompt_block(tenant_id, ini["id"]) + "\n\nYour "
            "previous split broke these binding decisions — return the whole list again with "
            "them fixed:\n- " + "\n- ".join(st_err[:6]))
        specs2, v2 = _split_checked(raw2, known, m)
        if specs2 and not v2["errors"] and not start_check.spec_problems(tenant_id, ini["id"],
                                                                          specs2):
            raw, specs, v, st_err = raw2, specs2, {**v2, "warnings": v.get("warnings") or []}, []
    if st_err:
        v = {**v, "warnings": st_err + list(v.get("warnings") or [])}
    # 2026-10-29: every binding decision is a constraint on the split too (design system on
    # each UI step, add-only / no-storage repos, required fields …) — one repair round
    from initiatives import constraints  # noqa: PLC0415
    cons = await asyncio.to_thread(constraints.collect, tenant_id, ini["id"])
    c_err = constraints.spec_problems(specs, cons, skip=("read_only", "reuse_storage"))
    if c_err:
        raw2 = await asyncio.to_thread(
            pl.llm_json, pl.DETAIL_SYSTEM,
            prompt + "\n\nYour previous split broke these binding decisions — return the whole "
            "list again with them fixed (each UI step names the design-system tokens / components "
            "it uses; each API step carries the required fields):\n- " + "\n- ".join(c_err[:8]))
        specs2, v2 = _split_checked(raw2, known, m)
        if specs2 and not v2["errors"] and not constraints.spec_problems(
                specs2, cons, skip=("read_only", "reuse_storage")):
            raw, specs, v, c_err = raw2, specs2, {**v2, "warnings": v.get("warnings") or []}, []
        log.info("project_checkin_constraints", tenant_id=tenant_id, initiative_id=ini["id"],
                 milestone=m["id"], fixed=not c_err, errors=len(c_err))
    if c_err:
        v = {**v, "warnings": c_err + list(v.get("warnings") or [])}
    specs, t_rep = test_guard.filter_specs(specs, tests_ok)
    if t_rep["dropped"] or t_rep["stripped"]:
        log.info("project_checkin_tests_filtered", tenant_id=tenant_id, initiative_id=ini["id"],
                 dropped=len(t_rep["dropped"]), stripped=len(t_rep["stripped"]))
    return {"specs": specs, "changes": str(raw.get("changes") or "")[:400], "validation": v,
            "injected": mem["ids"]}


def _other_titles(ms: list, m: dict) -> set:
    """Spec titles of every OTHER milestone in the tree (a dependency on them is
    valid — confirm_checkin uses the same set). PURE."""
    return {s.get("title") for x in ms or [] if int(x.get("id") or 0) != int(m.get("id") or 0)
            for s in x.get("specs") or [] if s.get("title")}


def _split_checked(raw: dict, known: set, m: dict) -> tuple:
    """LLM split → (specs with dependency names resolved, validation). PURE."""
    from initiatives import plan as pl  # noqa: PLC0415
    specs = [s for s in (pl.normalize_spec(x) for x in (raw or {}).get("specs") or []) if s]
    specs, _fixes = pl.resolve_deps(specs, known)
    return specs, pl.validate_specs(specs, earlier_titles=known, label=f"milestone {m.get('n')}")


def _pending_for(tenant_id: str, iid: str, dtype: str, milestone_id: int) -> Optional[dict]:
    from initiatives import plan_store  # noqa: PLC0415
    p = plan_store.pending(tenant_id, iid, (dtype,))
    return p if p and int(p.get("milestone_id") or 0) == int(milestone_id) else None


def checkin_card(name: str, m: dict, detail: dict, technical: bool) -> tuple:
    """(en, ar) — the check-in card in the shared layout (chat/card_layout.py)."""
    from chat import card_layout as cl  # noqa: PLC0415
    specs = detail["specs"]
    v = detail["validation"]
    warn = [f"⚠️ {w}" for w in (v.get("errors") or v.get("warnings") or [])[:2]] if technical else []
    changed = detail.get("changes") or ""
    out = []
    for lang in ("en", "ar"):
        items = [f"• {s['title']}" + (f" [{s['repo']}]" if technical and s.get("repo") else "")
                 for s in specs[:15]]
        if len(specs) > 15:
            items.append(f"• … +{len(specs) - 15}")
        what = [cl._t(f"Goal: {m.get('outcome') or m.get('title') or ''}",
                      f"الهدف: {m.get('outcome') or m.get('title') or ''}", lang),
                cl._t(f"I split it into {len(specs)} steps.", f"قسمته لـ{len(specs)} خطوات.", lang)]
        if changed:
            what.append(cl._t(f"Changed vs the plan: {cl.sentence(changed, 140)}",
                              f"شو تغيّر عن الخطة: {cl.sentence(changed, 140)}", lang))
        sections = [(cl._t("The steps:", "الخطوات:", lang), items)]
        if warn:
            sections.append((cl._t("To check:", "للانتباه:", lang), warn))
        out.append(cl.compose(cl.Layout(
            emoji="🧭", lang=lang, project=name, goal=m.get("n"),
            title=cl._t(f"Before goal {m.get('n')}", f"قبل الهدف {m.get('n')}", lang),
            what=what, sections=sections,
            rec=cl._t("If nothing changed on your side, press ✅ Go.",
                      "إذا ما تغيّر شي عندك، اكبس ✅ يلا.", lang))))
    return out[0], out[1]


def _checkin_text(name: str, iid: str, m: dict, detail: dict, lang: str, technical: bool,
                  typed: bool = True):
    if not typed:   # 2026-11-02: the card (buttons) — the shared layout
        return checkin_card(name, m, detail, technical)
    word_en = f"milestone {m['n']}" if technical else "the next goal"
    word_ar = f"المرحلة {m['n']}" if technical else "الهدف الجاي"
    specs = detail["specs"]
    lines = [f" • {s['title']}" + (f" [{s['repo']}]" if technical and s.get("repo") else "")
             for s in specs[:15]]
    v = detail["validation"]
    warn = ("\n⚠️ " + "; ".join((v.get("errors") or v.get("warnings") or [])[:2])
            if technical and (v.get("errors") or v.get("warnings")) else "")
    changed = detail.get("changes") or ""
    en = (f"Project '{name}' — before {word_en}:\nNext goal: {m.get('outcome')}\n"
          f"How it splits ({len(specs)} steps):\n" + "\n".join(lines)
          + (f"\nWhat changed vs the plan: {changed}" if changed else "") + warn
          + ((f"\n\nAnything changed on your side? Reply /project go {iid} to start, or "
              f"/project change {iid} <what changed>.") if typed else
             "\n\nAnything changed on your side?"))
    ar = (f"مشروع «{name}» — قبل {word_ar}:\nالهدف الجاي: {m.get('outcome')}\n"
          f"كيف رح ينقسم ({len(specs)} خطوات):\n" + "\n".join(lines)
          + (f"\nشو تغيّر عن الخطة: {changed}" if changed else "") + warn
          + ((f"\n\nفي شي تغيّر عندك؟ ردّ /project go {iid} لنبلّش، أو /project change {iid} "
              f"<شو تغيّر>.") if typed else "\n\nفي شي تغيّر عندك؟"))
    return en, ar


async def ensure_checkin(tenant_id: str, ini: dict, m: dict, ms: list, *, note: str = "",
                         send: bool = True) -> dict:
    """Start the check-in for milestone m once (idempotent per milestone)."""
    from initiatives import approvals, plan_store  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    if _pending_for(tenant_id, ini["id"], "milestone_checkin", m["id"]):
        return {"action": "checkin_waiting"}
    detail = await detail_milestone(tenant_id, ini, m, ms, note=note)
    snap, a_user = _a_user(tenant_id, ini["id"], "milestone_checkin")
    with plan_store._db().get_cursor() as cur:
        did = plan_store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=ini["id"], decision_type="milestone_checkin",
            level="milestone", feature_id=m["epic_id"], milestone_id=m["id"],
            title=f"Check-in before goal {m['n']}: {m.get('outcome') or m.get('title')}"[:300],
            body={"specs": detail["specs"], "changes": detail["changes"],
                  "validation": detail["validation"], "note": note,
                  "injected_decisions": detail["injected"]},
            source="checkin", snapshot=snap)
    plan_store.set_phase(tenant_id, m["id"], checkin_state="asked")
    out = {"action": "checkin_asked", "decision_id": did, "specs": len(detail["specs"]),
           "validation": detail["validation"]}
    if send:
        name = ini.get("name") or ini["id"]
        tech = not is_plain_audience(a_user)
        en, ar = _checkin_text(name, ini["id"], m, detail, "en", tech)
        cen, car = _checkin_text(name, ini["id"], m, detail, "en", tech, typed=False)
        await approvals.request_decision(tenant_id=tenant_id, initiative=ini, decision_id=did,
                                         en=en, ar=ar, kind="milestone_checkin", card_en=cen,
                                         card_ar=car)
    log.info("project_checkin_asked", tenant_id=tenant_id, initiative_id=ini["id"],
             milestone=m["id"], decision_id=did, specs=len(detail["specs"]))
    return out


def earlier_titles(tenant_id: str, initiative_id: str, milestone_id: int) -> set:
    """Spec titles of every OTHER milestone of the project — a dependency on
    them is valid (dispatch waits until they are merged)."""
    from initiatives import plan_store  # noqa: PLC0415
    return {s["title"] for m in plan_store.tree(tenant_id, initiative_id)
            if int(m["id"]) != int(milestone_id) for s in m.get("specs") or []}


def confirm_checkin(tenant_id: str, initiative_id: str, decision_id: int, user_id: str) -> dict:
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives import plan_store, store  # noqa: PLC0415
    with plan_store._db().get_cursor() as cur:
        dec = plan_store._lock_decision(cur, tenant_id, initiative_id, decision_id,
                                        "milestone_checkin", user_id)
        specs = [s for s in (pl.normalize_spec(x) for x in
                             (dec["body_json"] or {}).get("specs") or []) if s]
        known = earlier_titles(tenant_id, initiative_id, int(dec["milestone_id"] or 0))
        specs, fixes = pl.resolve_deps(specs, known)
        if fixes:
            log.info("project_checkin_deps_resolved", tenant_id=tenant_id,
                     initiative_id=initiative_id, decision_id=decision_id, n=len(fixes))
        v = pl.validate_specs(specs, label="this goal", earlier_titles=known)
        if v["errors"]:
            e = store.StoreError("the split has problems: " + "; ".join(v["errors"][:2])
                                 + " — tell me what to change: /project change")
            e.split_errors = list(v["errors"])
            raise e
        plan_store._activate(cur, dec["id"], user_id, f"confirmed: {len(specs)} spec(s)")
    phase_id, epic_id = int(dec["milestone_id"]), int(dec["feature_id"])
    n = plan_store.add_specs(tenant_id, epic_id=epic_id, phase_id=phase_id, specs=specs)
    plan_store.set_phase(tenant_id, phase_id, checkin_state="confirmed", status="active")
    log.info("project_checkin_confirmed", tenant_id=tenant_id, initiative_id=initiative_id,
             milestone=phase_id, specs=n)
    return {"milestone_id": phase_id, "epic_id": epic_id, "specs": n}


# ── 3c: milestone done (Jev shadow + the A) ──────────────────────────────

def judge_done(tenant_id: str, initiative_id: str, m: dict, jev=None, run: Optional[dict] = None,
               hygiene: Optional[dict] = None) -> dict:
    """Jev seam execution.milestone_done — judged on EVIDENCE (2026-10-29): the
    end-of-goal real run (initiatives/goal_run.py) and the build/CI verdict of each
    merged step (success gate), not PR titles + acceptance text. No real-run
    evidence -> Jev can't say yes ('unverified'); a failed run -> 'no'."""
    if not flag.is_active(tenant_id):
        return {}
    if jev is None:
        from v2 import jev  # noqa: PLC0415
    from initiatives import goal_run  # noqa: PLC0415
    states = _spec_states(m)
    evidence = [f"acceptance: {a}" for a in m.get("acceptance") or []] + [
        f"merged: {s.get('title')} (spec state: {states.get(s.get('spec_id'), 'unknown')})"
        for s in m.get("specs") or [] if s.get("status") == "merged"] + [
        f"skipped by the decision-maker (no PR): {s.get('title')}"
        for s in m.get("specs") or [] if s.get("status") == "skipped"] + goal_run.jev_evidence(run) + [
        f"hygiene (phase 5): {r}" for r in ((hygiene or {}).get("verdict") or {}).get("reasons") or []]
    res = jev.decide("milestone_done", f"Customer-testable outcome: {m.get('outcome')}",
                     evidence, tenant_id=tenant_id, seam=SEAM_DONE, initiative_id=initiative_id,
                     timeout=8.0,
                     question=("Judge ONLY from the evidence of the real end-to-end run and the "
                               "build/CI state of each merged step (PR titles are not evidence): "
                               "is the outcome met?"))
    out = {k: res.get(k) for k in ("verdict", "confidence", "outcome", "mode", "evidence")}
    cap = done_cap(run, states)
    if cap and (out.get("verdict") in (None, "", "yes") or cap == "no"):
        out.update(verdict=cap, capped_by=_cap_reason(run, states))
    hv = (hygiene or {}).get("verdict") or {}
    if hv and not hv.get("ok"):      # 2026-10-29 phase 5: zombie PRs / dead code → not done
        out.update(verdict="no", capped_by="hygiene: " + "; ".join(hv.get("reasons") or [])[:200])
    return out


def _spec_states(m: dict) -> dict:
    """spec_id -> specs.state of the goal's merged steps ({} on error)."""
    ids = [s.get("spec_id") for s in m.get("specs") or [] if s.get("spec_id")]
    if not ids:
        return {}
    try:
        from initiatives import plan_store  # noqa: PLC0415
        rows = plan_store._db().fetch_all("SELECT id, state FROM specs WHERE id = ANY(%s)", (ids,))
        return {r["id"]: r.get("state") or "" for r in rows or []}
    except Exception as e:  # noqa: BLE001
        log.warning("project_done_spec_states_failed", error=str(e)[:200])
        return {}


def done_cap(run: Optional[dict], states: dict) -> str:
    """PURE. The most Jev may say: 'no' (the real run failed), 'unverified' (no run /
    couldn't run / some criteria unverified / a step without build+CI evidence),
    '' (evidence allows 'yes')."""
    from initiatives import goal_run  # noqa: PLC0415
    v = (run or {}).get("verdict")
    if v == goal_run.FAILED:
        return "no"
    if v != goal_run.PASSED:
        return "unverified"
    if any(st and st != "completed" for st in states.values()):
        return "unverified"
    return ""


def _cap_reason(run: Optional[dict], states: dict) -> str:
    if not run:
        return "no real run of the goal"
    if run.get("verdict") != "passed":
        return f"real run: {run.get('verdict')} {str(run.get('reason') or '')[:120]}".strip()
    bad = sorted({st for st in states.values() if st and st != "completed"})
    return f"steps without build/CI evidence: {', '.join(bad)}"


def done_texts(ini: dict, m: dict, *, run_on: bool, run: Optional[dict], hy: dict,
               jev=None) -> tuple:
    """(en, ar, card_en, card_ar) of the "Goal N done?" question (ensure_done +
    the in-place refresh, initiatives/done_refresh.py)."""
    from initiatives import goal_run, step_bounds  # noqa: PLC0415
    name = ini.get("name") or ini["id"]
    checks = "\n".join(f" ✓ {a}" for a in m.get("acceptance") or [])
    skipped = [s.get("title") for s in m.get("specs") or [] if s.get("status") == "skipped"]
    sk_en = (f" ({len(skipped)} step(s) skipped by you: {'; '.join(skipped)[:300]})"
             if skipped else "")
    sk_ar = (f" ({len(skipped)} خطوة تخطّيتها: {'؛ '.join(skipped)[:300]})" if skipped else "")
    run_en = ("\n" + goal_run.card_lines(run, "en") + "\n") if run_on else ""
    run_ar = ("\n" + goal_run.card_lines(run, "ar") + "\n") if run_on else ""
    if hy.get("report"):
        run_en += step_bounds.hygiene_lines(hy["report"], "en") + "\n"
        run_ar += step_bounds.hygiene_lines(hy["report"], "ar") + "\n"
    cen, car = done_card(ini, m, run_on=run_on, run=run, hy=hy, skipped=skipped, jev=jev)
    from v2 import done_honesty as _dh  # noqa: PLC0415 — «ما انفحص» + how to attest
    run_en, run_ar = run_en + _dh.text_note(run if run_on else None, jev, "en", ini["id"]), \
        run_ar + _dh.text_note(run if run_on else None, jev, "ar", ini["id"])
    return ((f"Project '{name}': everything for the goal '{m.get('outcome')}' is merged"
             f"{sk_en}.{run_en} Please try it:\n{checks}\nIs it done? Reply /project approve "
             f"{ini['id']}, or /project change {ini['id']} <what's missing>."),
            (f"مشروع «{name}»: كل شي للهدف «{m.get('outcome')}» اندمج{sk_ar}.{run_ar} جرّبه:\n"
             f"{checks}\nخلص؟ ردّ /project approve {ini['id']}، أو /project change "
             f"{ini['id']} <شو ناقص>."),
            cen, car)


def done_card(ini: dict, m: dict, *, run_on: bool, run: Optional[dict], hy: dict,
              skipped: list, jev=None) -> tuple:
    """(en, ar) — the "Goal N done?" card in the shared layout (chat/card_layout.py):
    what happened, «جرّبه» (the acceptance checks), the real run, the hygiene list
    (dead files keep DEAD_MARK — cards.build adds 🗑️ / 📌), one recommendation."""
    from chat import card_layout as cl  # noqa: PLC0415
    from initiatives import goal_run, step_bounds  # noqa: PLC0415
    name = ini.get("name") or ini["id"]
    rep = hy.get("report") or {}
    clean = bool(rep) and step_bounds.hygiene_verdict(rep).get("ok")
    out = []
    for lang in ("en", "ar"):
        n_steps = len([s for s in m.get("specs") or [] if s.get("status") != "skipped"])
        what = [cl._t(f"All {n_steps} steps of the goal are merged.",
                      f"كل خطوات الهدف ({n_steps}) اندمجت.", lang)]
        if skipped:
            what.append(cl._t(f"You skipped {len(skipped)}: {cl.short('; '.join(skipped), 120)}.",
                              f"تخطّيت {len(skipped)}: {cl.short('؛ '.join(skipped), 120)}.", lang))
        sections = []
        checks = [f"✓ {a}" for a in m.get("acceptance") or []]
        if checks:
            sections.append((cl._t("Try it:", "جرّبه:", lang), checks))
        failed = False
        if run_on:
            rl = goal_run.card_lines(run, lang).split("\n")
            what.append(rl[0])
            failed = rl[0].startswith("❌")
            if len(rl) > 1:
                sections.append((cl._t("The real run:", "التجربة الفعلية:", lang), rl[1:]))
        if rep:
            # the inline "🗑️ … = … · 📌 … = …" legend is the options block now
            hl = [x for x in step_bounds.hygiene_lines(rep, lang).split("\n")
                  if not ("🗑️" in x and "📌" in x and "=" in x)]
            if len(hl) > 1:
                sections.append((hl[0], hl[1:]))
            elif len(what) < 3:
                what.append(hl[0])
            else:
                sections.append((cl._t("Hygiene:", "النظافة:", lang), hl))
        if rep and not clean:
            rec = cl._t("Clean up first — the goal is not done while dead code or stray PRs remain.",
                        "نظّف أول — الهدف مش خالص طول ما في كود ميت أو PRs معلّقة.", lang)
        elif failed:
            rec = cl._t("Fix what failed in the real run before confirming.",
                        "صلّح اللي ما اشتغل بالتجربة قبل ما تأكد.", lang)
        else:
            rec = cl._t("Try it; if it works, press ✅ Done.", "جرّبه، وإذا مزبوط اكبس ✅ خلص.", lang)
        what, sections, rec = __import__("v2.done_honesty", fromlist=["_"]).card_parts(  # done-honesty
            what, sections, rec, m=m, run=run, run_on=run_on, jev=jev, lang=lang,
            blocked=failed or bool(rep and not clean))
        out.append(cl.compose(cl.Layout(
            emoji="🏁", lang=lang, project=name, goal=m.get("n"),
            title=(cl._t(f"Goal {m['n']} done?", f"الهدف {m['n']} خلص؟", lang) if m.get("n")
                   else cl._t("Goal done?", "الهدف خلص؟", lang)),
            what=what, sections=sections, rec=rec)))
    return out[0], out[1]


async def ensure_done(tenant_id: str, ini: dict, m: dict, ms: list, *, send: bool = True,
                      jev=None) -> dict:
    from initiatives import approvals, plan_store  # noqa: PLC0415
    if _pending_for(tenant_id, ini["id"], "milestone_done", m["id"]):
        return {"action": "done_waiting"}
    from initiatives import goal_run  # noqa: PLC0415
    gr = await goal_run.gate(tenant_id, ini, m)     # the end-of-goal real run comes first
    if gr["state"] == "running":
        return {"action": "goal_run_running"}
    run = gr.get("record")
    # 2026-10-29 phase 5 (initiatives/step_bounds.py): open Squad PRs not linked to a live
    # step, duplicate clients for one system, dead new code, delete steps that deleted nothing
    from initiatives import done_refresh, step_bounds  # noqa: PLC0415
    hy = await step_bounds.goal_hygiene(tenant_id, ini, m, ms)
    verdict = await asyncio.to_thread(judge_done, tenant_id, ini["id"], m, jev, run, hy)
    snap, _a = _a_user(tenant_id, ini["id"], "milestone_checkin")
    with plan_store._db().get_cursor() as cur:
        did = plan_store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=ini["id"], decision_type="milestone_done",
            level="milestone", feature_id=m["epic_id"], milestone_id=m["id"],
            title=f"Goal {m['n']} done? {m.get('outcome') or ''}"[:300],
            body={"merged": [s.get("title") for s in m.get("specs") or []
                             if s.get("status") != "skipped"],
                  "skipped": [s.get("title") for s in m.get("specs") or []
                              if s.get("status") == "skipped"],
                  **({"goal_run": {k: (run or {}).get(k) for k in ("verdict", "reason", "run_id",
                                                                    "criteria", "checks")}}
                     if gr["state"] != "off" else {}),
                  **({"hygiene": done_refresh.hygiene_body(hy)} if hy.get("report") else {})},
            source="merge_watch", snapshot=snap, jev=verdict)
    out = {"action": "done_asked", "decision_id": did, "jev": verdict}
    if send:   # 2026-11-01: one text builder (initiatives/done_refresh.py refreshes it in place)
        en, ar, cen, car = done_texts(ini, m, run_on=gr["state"] != "off", run=run, hy=hy,
                                      jev=verdict.get("verdict"))
        await approvals.request_decision(
            tenant_id=tenant_id, initiative=ini, decision_id=did, kind="milestone_done",
            en=en, ar=ar, card_en=cen, card_ar=car)
    log.info("project_milestone_done_asked", tenant_id=tenant_id, initiative_id=ini["id"],
             milestone=m["id"], decision_id=did, jev=verdict.get("verdict"),
             confidence=verdict.get("confidence"))
    return out


def confirm_done(tenant_id: str, initiative_id: str, decision_id: int, user_id: str,
                 attested: bool = False) -> dict:
    from initiatives import plan_store  # noqa: PLC0415
    with plan_store._db().get_cursor() as cur:
        dec = plan_store._lock_decision(cur, tenant_id, initiative_id, decision_id,
                                        "milestone_done", user_id)
        from initiatives import goal_run, store  # noqa: PLC0415
        run = goal_run.latest({"epic_id": dec["feature_id"], "id": dec["milestone_id"]}) \
            if goal_run.enabled() else None
        if (run or {}).get("verdict") == goal_run.FAILED:   # a failed real run is not done
            raise store.StoreError(
                "the real run of this goal failed — it can't be confirmed done. Tell me what to "
                "fix: /project change <what's missing> (فشل التشغيل الفعلي — الهدف مش خالص)")
        hyg = ((dec.get("body_json") or {}) if isinstance(dec.get("body_json"), dict) else {}
               ).get("hygiene") or {}
        if hyg and hyg.get("ok") is False:   # 2026-10-29 phase 5: clean up first
            raise store.StoreError(
                "this goal isn't clean yet — " + "; ".join(hyg.get("reasons") or [])[:300]
                + ". Close the stray PRs (/prs or «نضّف الـPRs») / remove the dead code, or tell me: "
                "/project change <project> نضّف (الهدف مش خالص لحتى ننضّف)")
        from v2 import done_honesty as _dh  # noqa: PLC0415 — not_run / Jev 'no'
        plan_store._activate(cur, dec["id"], user_id, _dh.confirm_outcome(run, dec, attested))
    plan_store.set_phase(tenant_id, int(dec["milestone_id"]), status="complete")
    log.info("project_milestone_done", tenant_id=tenant_id, initiative_id=initiative_id,
             milestone=dec["milestone_id"])
    return {"milestone_id": int(dec["milestone_id"])}


async def project_done(tenant_id: str, ini: dict) -> dict:
    from initiatives import notify, plan_store  # noqa: PLC0415
    plan_store.set_initiative_status(tenant_id, ini["id"], "done")
    _snap, a_user = _a_user(tenant_id, ini["id"], "plan_approval")
    name = ini.get("name") or ini["id"]
    await notify.send(tenant_id, a_user, f"🎉 Project '{name}': all goals are done.",
                      f"🎉 مشروع «{name}»: كل الأهداف خلصت.", kind="project_done",
                      initiative_id=ini["id"])
    # 2026-10-31: a project with an approved Product Brief ends its PHASE with a demo
    # (summary, screenshots, the acceptance check) and the next phase waits for the owner
    from initiatives import discovery_flow  # noqa: PLC0415
    demo = await discovery_flow.phase_done(tenant_id, ini, a_user)
    return {"action": "project_done", **({"demo": demo} if demo else {})}


async def budget_blocked(tenant_id: str, ini: dict, m: dict, budget: Optional[int]) -> dict:
    from initiatives import notify, plan_store  # noqa: PLC0415
    seen = plan_store.events_for([m["epic_id"]], "budget_blocked")
    if not seen:
        plan_store.event(m["epic_id"], "budget_blocked", {"milestone": m["id"], "budget": budget})
        _snap, a_user = _a_user(tenant_id, ini["id"], "plan_approval")
        name = ini.get("name") or ini["id"]
        await notify.send(tenant_id, a_user,
                          f"Project '{name}': the spending cap is reached — I paused new work.",
                          f"مشروع «{name}»: وصل المشروع لسقف الصرف — وقفت الشغل الجديد.",
                          kind="budget_blocked", initiative_id=ini["id"])
    return {"action": "budget_blocked"}


# ── /project approve | go | change — whichever gate is waiting ───────────

def pending_gate(tenant_id: str, initiative_id: str) -> Optional[dict]:
    from initiatives import plan_store  # noqa: PLC0415
    return plan_store.pending(tenant_id, initiative_id)


def done_confirmed_text(next_m: Optional[dict], lang: str = "en") -> str:
    """Reply to the A confirming a goal done. PURE. After the LAST goal there
    is nothing to prepare — never promise 'the next one' (sandbox run)."""
    if next_m is None:
        return _t("✅ Goal confirmed done — that was the last goal. Wrapping up the project.",
                  "✅ تأكد إنو الهدف خلص — هاد كان آخر هدف. عم سكّر المشروع.", lang)
    nxt = next_m.get("outcome") or next_m.get("title") or ""
    return _t(f"✅ Goal confirmed done. Next goal: {nxt} — I'll split it into steps and "
              "check in with you before anything starts.",
              f"✅ تأكد إنو الهدف خلص. الهدف الجاي: {nxt} — رح قسّمه لخطوات وأرجعلك "
              "قبل ما نبلّش.", lang)


async def approve(tenant_id: str, ini: dict, user: dict, lang: str = "en",
                  attested: bool = False) -> Optional[str]:
    """Approve the waiting plan / check-in / done gate. None = nothing waiting."""
    from initiatives import execution, plan_store, store  # noqa: PLC0415
    gate = pending_gate(tenant_id, ini["id"])
    if not gate:
        return None
    iid, dt = ini["id"], gate["decision_type"]
    if dt == "plan_approval":
        from initiatives import discovery  # noqa: PLC0415 — 2026-10-31
        if discovery.blocks_plan(store.get(tenant_id, iid) or ini):
            raise store.StoreError("brief_open")
        res = plan_store.approve_plan(tenant_id=tenant_id, initiative_id=iid,
                                      decision_id=gate["id"], user_id=user["id"])
        from initiatives import decision_change  # noqa: PLC0415 — a change round ends here
        decision_change.close_round(tenant_id, store.get(tenant_id, iid) or ini)
        first = [s for s in (res["plan"]["features"][0]["milestones"][0].get("specs") or [])]
        ms = plan_store.tree(tenant_id, iid)
        await execution.plan_time_warnings(tenant_id, iid, ms[0]["specs"] if ms else first)
        execution.schedule_tick(tenant_id, iid, key=f"plan:{gate['id']}")
        mode = execution.dispatch_mode(tenant_id)
        _pb = __import__("entitlements").check(tenant_id, "projects_build")
        tail_en = "" if mode == "on" else (" — preview only.\n" + _pb.message if not _pb.allowed
                                          else " (shadow: nothing is sent to your repos yet — dry run)")
        tail_ar = "" if mode == "on" else (
            " — معاينة فقط. بالخطة المجانية المشروع بيوقف عند الخطة، رقّي الخطة إلى Starter حتى يبلّش "
            "البناء: " + __import__("branding").admin_url() + "/costs" if not _pb.allowed
            else " (تجريبي: ما في شي بينبعت لمستودعاتك لسا)")
        return _t(f"✅ Plan approved — {res['milestones']} goal(s); the first one has "
                  f"{res['specs']} step(s). Work starts now{tail_en}.",
                  f"✅ انعتمدت الخطة — {res['milestones']} هدف؛ الأول فيه {res['specs']} خطوة. "
                  f"عم بلّش هلّق{tail_ar}.", lang)
    if dt == "milestone_checkin":
        try:
            res = confirm_checkin(tenant_id, iid, gate["id"], user["id"])
        except store.StoreError as e:
            if not getattr(e, "split_errors", None):
                raise
            return resplit_invalid(tenant_id, ini, gate, user, e.split_errors, lang)
        ms = plan_store.tree(tenant_id, iid)
        mine = next((m for m in ms if m["id"] == res["milestone_id"]), None)
        if mine:
            await execution.plan_time_warnings(tenant_id, iid, mine["specs"])
        execution.schedule_tick(tenant_id, iid, key=f"checkin:{gate['id']}")
        return _t(f"✅ Go — {res['specs']} step(s) for the next goal are starting.",
                  f"✅ يلا — بلّشت {res['specs']} خطوة للهدف الجاي.", lang)
    if dt == "milestone_done":
        confirm_done(tenant_id, iid, gate["id"], user["id"], attested=attested)
        execution.schedule_tick(tenant_id, iid, key=f"done:{gate['id']}")
        return done_confirmed_text(plan_store.next_milestone(plan_store.tree(tenant_id, iid)),
                                   lang)
    return None


def resplit_invalid(tenant_id: str, ini: dict, gate: dict, user: dict, errors: list,
                    lang: str = "en") -> str:
    """✅ Go on a check-in whose split can't start (2026-10-28, Alex pressed
    «يلا» again and again — every press was refused with an English error and
    the card came back unchanged). The press is taken as 'go, but fix it': the
    old check-in closes, the goal is re-split with the problems as the note,
    and a fresh check-in follows. The A always gets this line."""
    from initiatives import plan_store, store  # noqa: PLC0415
    iid = ini["id"]
    note = ("Automatic re-split — the previous split could not start: "
            + "; ".join(str(x) for x in errors[:4]))[:1500]
    plan_store.reject(tenant_id, iid, gate["id"], user["id"], "milestone_checkin", note)
    ms = plan_store.tree(tenant_id, iid)
    m = next((x for x in ms if int(x["id"]) == int(gate.get("milestone_id") or 0)), None)
    if m:
        t = asyncio.create_task(ensure_checkin(tenant_id, store.get(tenant_id, iid) or ini, m, ms,
                                               note=note))
        _RESPLITS.add(t)
        t.add_done_callback(_RESPLITS.discard)
    log.info("project_checkin_resplit", tenant_id=tenant_id, initiative_id=iid,
             decision_id=gate["id"], milestone=gate.get("milestone_id"), errors=len(errors))
    return _t("🔧 Got it — but the steps for the next goal didn't fit together, so nothing "
              "could start. I'm re-splitting the goal "
              "now; the corrected steps reach you in a minute or two — press ✅ Go on them and "
              "work starts.",
              "🔧 وصلت — بس خطوات الهدف الجاي ما كانت مركّبة صح، فما كان في شي "
              "يبلّش. عم قسّم الهدف من جديد هلّق؛ الخطوات المصلّحة بتوصلك خلال "
              "دقيقة أو دقيقتين — اضغط ✅ يلا عليها وبيبلّش الشغل.", lang)


_RESPLITS: set = set()


async def change(tenant_id: str, ini: dict, user: dict, note: str,
                 lang: str = "en") -> Optional[str]:
    """The A asks for a change at the waiting gate. None = nothing waiting."""
    from initiatives import execution, plan_store, store  # noqa: PLC0415
    gate = pending_gate(tenant_id, ini["id"])
    if not gate:
        return None
    if not store.may_decide(gate, user["id"]):
        raise store.StoreError("not_accountable")
    iid, dt = ini["id"], gate["decision_type"]
    if dt == "plan_approval":
        # 2026-10-29 phase 4: «مصادر التصميم: + path, - path» corrects the resolved
        # design-system sources before the redraft
        from initiatives import design_inherit, design_sources  # noqa: PLC0415
        corr = design_sources.parse_correction(note)
        if corr:
            design_sources.save_correction(tenant_id, iid, corr)
            design_inherit.clear_cache()
        plan_store.reject(tenant_id, iid, gate["id"], user["id"], dt, note)
        schedule_plan(tenant_id, iid, requested_by=user["id"], note=note,
                      key=f"change:{gate['id']}")
        return _t("✏️ Noted — redrafting the plan with your change…",
                  "✏️ تمام — عم عيد كتابة الخطة مع تعديلك…", lang)
    lvl = dict(level="milestone", feature_id=gate.get("feature_id"),
               milestone_id=gate.get("milestone_id"))
    plan_store.record_note(tenant_id=tenant_id, initiative_id=iid, user_id=user["id"],
                           title=note[:300], source=f"{dt}:{gate['id']}", **lvl)
    plan_store.reject(tenant_id, iid, gate["id"], user["id"], dt, note)
    if dt == "milestone_checkin":
        ms = plan_store.tree(tenant_id, iid)
        m = next((x for x in ms if x["id"] == int(gate["milestone_id"])), None)
        if m:
            asyncio.create_task(ensure_checkin(tenant_id, store.get(tenant_id, iid) or ini, m, ms,
                                               note=note))
        return _t("✏️ Saved as a decision — re-splitting the next goal with it…",
                  "✏️ انحفظ كقرار — عم قسّم الهدف الجاي من جديد…", lang)
    if dt == "milestone_done":
        _add_followup(tenant_id, gate, note)
        execution.schedule_tick(tenant_id, iid, key=f"followup:{gate['id']}")
        return _t("✏️ Got it — I added a follow-up step for what's missing.",
                  "✏️ تمام — زدت خطوة لتكميل الناقص.", lang)
    return None


def _add_followup(tenant_id: str, gate: dict, note: str) -> None:
    from initiatives import plan_store  # noqa: PLC0415
    with plan_store._db().get_cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(order_idx), -1) + 1 AS n FROM epic_specs "
                    "WHERE phase_id = %s", (int(gate["milestone_id"]),))
        n = int((cur.fetchone() or {}).get("n") or 0)
        plan_store._spec_rows(cur, epic_id=int(gate["feature_id"]),
                              phase_id=int(gate["milestone_id"]),
                              specs=[{"title": f"Follow-up: {note[:150]}", "brief": note[:3000],
                                      "repo": "", "depends_on": [], "files": []}], start=n)
