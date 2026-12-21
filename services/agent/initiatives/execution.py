"""initiatives/execution.py — Projects Phase 3c: milestone execution.

The epic tick for PROJECT features runs on the durable queue (job
"initiative.tick", one per executing project, self-rescheduling every
SQ_PROJECTS_TICK_S, default 300 s) — the asyncio epic loop skips initiative
epics. Per tick, for the project's NEXT milestone (project order):

  1. bind every feature to the CURRENT RACI A of plan_approval (the first-class
     initiator — replaces the synthetic founder phone for every human touchpoint);
  2. not checked in → start the check-in gate (initiatives/gates.py) and wait;
  3. refresh PR merges (merge watch) — all specs merged → "milestone done?"
     gate (Jev shadow + the A's confirmation);
  4. otherwise dispatch planned specs into the NORMAL spec pipeline:
       deps satisfied (dependency merged), ≤ SQ_PROJECTS_MAX_PARALLEL in flight
       (memory valve decides), independent steps on the SAME repo run at once,
       each on its own branch from the default branch (v2/same_repo.py, Alex
       2026-11-10; flag off → one step per repo), stop while ≥ SQ_PROJECTS_MAX_OPEN_PRS
       PRs wait unmerged, project budget cap (SQ_PROJECTS_BUDGET_CENTS →
       SQ_EPICS_BUDGET_CENTS), a spec with an open question is held (R3.6);
     each brief gets the relevant active decisions injected (R6.5) and is
     checked for contradiction first (Jev shadow → a question, never a guess).

Dispatch mode (SQ_PROJECTS_DISPATCH = off | dry_run | on, default dry_run):
real dispatch needs BOTH the env "on" AND the tenant in projects on. In
shadow (or dry_run) the tick only RECORDS what it would dispatch
(epic_events "dry_dispatch") — no session, no spec, no PR, no customer repo
is touched.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Optional

from initiatives import flag
from observability.logging import get_logger

log = get_logger(__name__)

JOB_TICK = "initiative.tick"
IN_FLIGHT = ("dispatched", "executing")
OPEN_PR = ("pr_open",)
DONE = ("merged", "skipped")  # skipped: dropped by the A (no PR) — alembic 094


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, str(default)) or default)))
    except ValueError:
        log.warning("projects_env_int_invalid", name=name)
        return default


def tick_seconds() -> int:
    return _int_env("SQ_PROJECTS_TICK_S", 300, 30, 3600)


def max_parallel() -> int:
    # 2026-11-10 same-repo parallel: ceiling 2 → 8; the memory valve
    # (capacity_valve.effective_cap headroom) decides the live cap
    return _int_env("SQ_PROJECTS_MAX_PARALLEL", 4, 1, 8)


def max_open_prs() -> int:
    return _int_env("SQ_PROJECTS_MAX_OPEN_PRS", 3, 1, 20)


DISPATCH_KEY = "SQ_PROJECTS_DISPATCH"
_DISPATCH_MODES = ("off", "dry_run", "on")


def _dispatch_setting(tenant_id: str) -> str:
    """SQ_PROJECTS_DISPATCH: feature_flags (tenant > global) → env → dry_run.
    The flag store lets ONE (internal) tenant run real dispatch without a
    restart and without touching any other tenant. Never raises."""
    if tenant_id:
        try:
            from flags import service as _flags  # noqa: PLC0415
            v = str(_flags.get(DISPATCH_KEY, tenant_id=tenant_id, default="") or "").strip().lower()
            if v in _DISPATCH_MODES:
                return v
        except Exception as e:  # flag store down → env
            log.debug("projects_dispatch_flag_read_failed", error=repr(e))
    env = (os.getenv(DISPATCH_KEY, "dry_run") or "dry_run").strip().lower()
    return env if env in _DISPATCH_MODES else "dry_run"


def dispatch_mode(tenant_id: str) -> str:
    """Real dispatch needs projects_DISPATCH=on AND the tenant at projects on."""
    setting = _dispatch_setting(tenant_id)
    if setting == "off":
        return "off"
    if setting == "on" and flag.is_on(tenant_id):
        from entitlements import check as _ent_check  # noqa: PLC0415 — Free = preview only
        return "on" if _ent_check(tenant_id, "projects_build").allowed else "dry_run"
    return "dry_run"


# ── PURE decisions ───────────────────────────────────────────────────────

def _t(s: str) -> str:
    return (s or "").strip().lower()


def deps_satisfied(spec: dict, merged: set) -> bool:
    return all(_t(d) in merged for d in spec.get("depends_on") or [] if _t(d))


def select_for_dispatch(specs: list[dict], *, merged: set, held: set = frozenset(),
                        cap: int = 2, open_pr_cap: int = 3, stack: bool = False,
                        same_repo: bool = False) -> tuple:
    """(picked, reason). specs = the milestone's epic_specs.
    same_repo (2026-11-10, v2/same_repo.py): no repo blocks — independent steps
    of one repo run at once, each on its own branch; only deps, holds, the cap
    and the open-PR cap decide.
    Legacy (same_repo False): stack (2026-11-02, initiatives/stack.py): a repo
    whose only activity is an open PR awaiting merge does not block — the step
    stacks on that PR's branch. A repo with a step being EDITED (dispatched /
    executing) always blocks."""
    from v2.epics.orchestrator import select_dispatchable  # noqa: PLC0415
    in_flight = [s for s in specs if s.get("status") in IN_FLIGHT]
    open_prs = [s for s in specs if s.get("status") in OPEN_PR]
    if len(open_prs) >= open_pr_cap:
        return [], "prs_piling_up"
    busy = set() if same_repo else {
        (s.get("repo") or "").strip() for s in in_flight + (open_prs if not stack else [])}
    busy -= {""}
    planned = [s for s in specs if s.get("status") == "planned"]
    ready = [s for s in planned if int(s.get("id") or 0) not in held
             and deps_satisfied(s, merged) and (s.get("repo") or "").strip() not in busy]
    picked = select_dispatchable(ready, cap=cap, in_flight=len(in_flight),
                                 repo_disjoint=not same_repo)
    if picked:
        return picked, "ok"
    if not planned:
        return [], "nothing_planned"
    if len(in_flight) >= cap:
        return [], "at_capacity"
    if all(int(s.get("id") or 0) in held for s in planned):
        return [], "waiting_on_answers"
    return [], "waiting_on_dependencies_or_repo"


def simulate_waves(specs: list[dict], *, merged: Optional[set] = None, cap: int = 2,
                   open_pr_cap: int = 3, held: set = frozenset(), max_waves: int = 50,
                   same_repo: bool = False) -> list:
    """PURE dry-run: the dispatch order if every dispatched spec merged before
    the next tick — [[titles of wave 1], [wave 2], ...]. Specs that can never
    start (unknown/forward deps, held) are reported as a final ['(stuck) …']."""
    merged = set(merged or set())
    state = [dict(s) for s in specs]
    waves = []
    for _ in range(max_waves):
        picked, _reason = select_for_dispatch(state, merged=merged, held=held, cap=cap,
                                              open_pr_cap=open_pr_cap, same_repo=same_repo)
        if not picked:
            break
        waves.append([p["title"] for p in picked])
        ids = {p.get("id") for p in picked}
        for s in state:
            if s.get("id") in ids:
                s["status"] = "merged"
                merged.add(_t(s["title"]))
    stuck = [s["title"] for s in state if s.get("status") == "planned"]
    if stuck:
        waves.append([f"(stuck) {t}" for t in stuck])
    return waves


def roll_up(specs: list[dict]) -> str:
    from v2.epics.orchestrator import phase_status_from_specs  # noqa: PLC0415
    return phase_status_from_specs([s.get("status") for s in specs])


# ── scheduling (durable queue) ───────────────────────────────────────────

def schedule_tick(tenant_id: str, initiative_id: str, *, delay_s: float = 0,
                  key: str = "", kick: str = "", retry: int = 0) -> Optional[dict]:
    """Enqueue one tick. Periodic ticks dedupe per time bucket; kicks pass a key
    (+ kick = why, e.g. "merge:49": a busy project lock re-queues it shortly
    instead of dropping it — initiatives/merge_sync.py)."""
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        bucket = int((time.time() + delay_s) // tick_seconds())
        payload: dict = {"tenant_id": tenant_id, "initiative_id": initiative_id}
        if kick:
            payload.update(kick=kick, retry=int(retry))
        return dq.enqueue(JOB_TICK, payload,
                          idempotency_key=f"{JOB_TICK}:{initiative_id}:{key or bucket}",
                          tenant_id=tenant_id, max_attempts=2, delay_s=delay_s)
    except Exception as e:
        log.warning("project_tick_enqueue_failed", tenant_id=tenant_id,
                    initiative_id=initiative_id, error=str(e)[:300])
        return None


# ── identity: the RACI A is the initiator ────────────────────────────────

def initiator(tenant_id: str, initiative_id: str) -> Optional[str]:
    from initiatives import store  # noqa: PLC0415
    return store.resolve_cell(tenant_id, "initiative", initiative_id, "plan_approval").get("A")


_PROGRESS_RX = re.compile(
    r"^\s*(?:✅ Got it — drafting your plan now|⏳ Still drafting|✅ تمام، بلّشت|🔎 أتصفّح)")


def is_progress_text(text: str) -> bool:
    """A progress / status line ("✅ Got it — drafting your plan now…", "🔍 …",
    "⏳ Still drafting…") — never the question of a decision card. PURE."""
    t = (text or "").strip()
    if not t:
        return True
    try:
        from v2 import request_status  # noqa: PLC0415
        _status, suppress, _force = request_status.classify(t)
    except Exception as e:  # noqa: BLE001 — classifier down: keep the text
        log.debug("project_progress_classify_failed", error=str(e)[:120])
        return False
    # suppress = a pure status bubble (a line that asks something never is)
    return bool(suppress) or bool(_PROGRESS_RX.match(t))


def question_message(events: list, phone: str, *, look_back: int = 20) -> str:
    """The text a step's decision card may quote: the newest spec_msg of THAT
    step (its session phone 'epic:<epic>:<step>') that is not a progress /
    status line; '' when there is none. PURE."""
    for ev in list(events or [])[-200:][::-1][:max(1, look_back * 10)]:
        d = (ev or {}).get("data_json") or {}
        if not isinstance(d, dict):
            continue
        if d.get("phone") and phone and d.get("phone") != phone:
            continue
        m = str(d.get("message") or "").strip()
        if m and not is_progress_text(m):
            return m[:600]
    return ""


def make_ping(tenant_id: str, ini: dict, epic_spec: dict):
    """The park/failure ping of an initiative epic-spec: a QUESTION to the A
    (C consulted first) — R3.6 ask, never guess — instead of a WhatsApp text
    to a synthetic founder phone. The spec is held until the answer."""
    async def _ping(epic_id: int, text: str) -> None:
        try:
            from initiatives import approvals, plan_store  # noqa: PLC0415
            # 2026-11-02 (card #414): only THIS step's own last real message —
            # never a sibling step's message, never a progress/status ack
            # ("✅ Got it — drafting your plan now…" became a decision card)
            msg = question_message(plan_store.events_for([epic_id], "spec_msg"),
                                   f"epic:{epic_id}:{epic_spec.get('id')}")
            q = (f"'{epic_spec.get('title')}' needs a decision before it can continue"
                 + (f": {msg}" if msg else f" ({text[:200]})") + ". What should I do?")
            q_ar = (f"«{epic_spec.get('title')}» بحاجة قرار قبل ما يكمّل"
                    + (f": {msg}" if msg else f" ({text[:200]})") + ". شو بتحب أعمل؟")
            await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=q, asked_by="squad", question_ar=q_ar,
                subject_kind="epic_spec", subject_key=str(epic_spec.get("id")))
            plan_store.event(epic_id, "a_question", {"epic_spec": epic_spec.get("id"),
                                                     "text": text[:500]})
        except Exception as e:
            log.warning("project_spec_ping_failed", error=str(e)[:300])
    return _ping


# ── dispatch preparation (memory + contradiction + plan-time warnings) ───

async def prepare(tenant_id: str, ini: dict, milestone: dict, es: dict, *,
                  ask: bool = True) -> dict:
    """{brief, held, injected, contradiction}. Never raises."""
    from initiatives import approvals, memory, plan_store  # noqa: PLC0415
    out: dict[str, Any] = {"brief": es.get("brief") or "", "held": False, "injected": [],
                           "tokens": 0, "contradiction": None}
    try:
        # 2026-10-27 (Acme Funnels): a step about to create a table /
        # migration / DbContext for something that already exists in another
        # repo, without an authorising decision, is HELD and the owner asked
        # (initiatives/reuse.py) — never a silent second copy
        from initiatives import reuse  # noqa: PLC0415
        chk = await reuse.precheck(tenant_id, ini, es, ask=ask)
        if chk.get("hold"):
            out.update(held=True, existing_entities=chk.get("nouns") or [])
            return out
        # 2026-10-29: the plan's assumptions this goal depends on are checked (🔎) or
        # asked (❓, one at a time) before its steps start (initiatives/assumption_check.py)
        from initiatives import assumption_check  # noqa: PLC0415
        ac = await assumption_check.precheck(tenant_id, ini, milestone, es, ask=ask)
        if ac.get("hold"):
            out.update(held=True, assumption=ac.get("assumption"))
            return out
        mem = await asyncio.to_thread(
            memory.select, tenant_id, ini["id"], text=f"{es.get('title')}\n{es.get('brief')}",
            files=es.get("file_scopes") or [], purpose="spec", ref=f"es{es.get('id')}")
        out.update(injected=mem["ids"], tokens=mem["tokens"])
        ctx = (f"Project '{ini.get('name')}' — this change is part of the goal: "
               f"{milestone.get('outcome') or milestone.get('title')}")
        # Sibling scope fence (sandbox run: spec 2 also built spec 3's filter,
        # spec 3 then found nothing to do and failed).
        from initiatives import plan as _pl  # noqa: PLC0415
        fence = _pl.scope_block(es, milestone.get("specs") or [])
        if fence:
            ctx = f"{ctx}\n\n{fence}"
        # 2026-10-29 phase 5: the step's bounds (repo + deliverable kind), checked on the PR
        from initiatives import step_bounds  # noqa: PLC0415
        sbb = step_bounds.brief_block(
            (await asyncio.to_thread(step_bounds.recorded_bounds, [es])).get(int(es.get("id") or 0))
            or step_bounds.bounds_for(es))
        if sbb:
            ctx = f"{ctx}\n\n{sbb}"
        from initiatives import env_run  # noqa: PLC0415 — B2: HUMAN RUN (artifacts only)
        erb = env_run.brief_block(es) if env_run.enabled(tenant_id) else ""
        if erb:
            ctx = f"{ctx}\n\n{erb}"
        # 2026-10-26: the spec is generated inside the project's architecture —
        # the A's binding decisions + the workspace guidance (vibe files,
        # REASONING.md first; budgeted, cited)
        from initiatives import architecture  # noqa: PLC0415
        binding = await asyncio.to_thread(architecture.binding_line, tenant_id, ini["id"])
        if binding:
            ctx = (f"{ctx}\n\nARCHITECTURE (decided by the decision-maker — binding, use "
                   f"exactly this): {binding}")
        # 2026-10-28: a UI step of a project that reuses the parent's design system
        # carries that requirement (Funnels Front goal 1 shipped a placeholder stylesheet)
        from initiatives import design_inherit  # noqa: PLC0415
        dsb = await asyncio.to_thread(design_inherit.spec_block, tenant_id, ini["id"], es)
        if dsb:
            ctx = f"{ctx}\n\n{dsb}"
        # 2026-10-29: every binding decision that concerns this step, as a constraint the
        # finished PR is checked against (initiatives/constraints.py)
        from initiatives import constraints  # noqa: PLC0415
        cb = constraints.brief_block(es, await asyncio.to_thread(constraints.collect, tenant_id,
                                                                 ini["id"]))
        if cb:
            ctx = f"{ctx}\n\n{cb}"
        from initiatives import vibe  # noqa: PLC0415
        vb = await asyncio.to_thread(vibe.block, tenant_id, ini["id"],
                                     query=f"{es.get('title')} {es.get('brief')}",
                                     cap_tokens=min(800, vibe.token_cap()))
        if vb.get("block"):
            ctx = f"{ctx}\n\n{vibe.prompt_section(vb)}"
        # EXISTING ENTITIES (from inventory) matched to the step's nouns + the
        # reuse rule: the brief states REUSE / EXTEND / NEW-because-<decision>
        from initiatives import entities  # noqa: PLC0415
        ents = await asyncio.to_thread(entities.load, tenant_id, ini["id"])
        eb = entities.brief_block(
            ents, f"{es.get('title')}\n{es.get('brief')}", es.get("repo") or "",
            reuse=await asyncio.to_thread(entities.reuse_for, tenant_id, ini["id"]),
            read_only=await asyncio.to_thread(entities.read_only_for, tenant_id, ini["id"]))
        if eb:
            ctx = f"{ctx}\n\n{eb}"
            out["entities"] = True
        from initiatives import test_guard  # noqa: PLC0415 — 2026-11-03: tests only on request
        tm = test_guard.brief_mark(await asyncio.to_thread(test_guard.requested, tenant_id,
                                                           ini["id"]), es.get("brief") or "")
        if tm:
            ctx = f"{ctx}\n\n{tm}"
        out["brief"] = memory.inject(f"{es.get('brief') or es.get('title')}\n\n{ctx}", mem["block"])
        plan_store.event(es["epic_id"], "decisions_injected",
                         {"epic_spec": es.get("id"), "decision_ids": mem["ids"],
                          "tokens": mem["tokens"]})
        con = await asyncio.to_thread(
            memory.check_contradiction, tenant_id, ini["id"], title=es.get("title") or "",
            brief=es.get("brief") or "", selected=mem["decisions"], spec_ref=f"es{es.get('id')}")
        out["contradiction"] = con
        if con.get("ask") and ask:
            n = len(con["decision_ids"][:5])
            # no decision ids in the copy (2026-10-27) — 🔎 details on the card has them
            await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, asked_by="squad",
                question=(f"Before I start '{es.get('title')}': it may go against "
                          f"{'one of your decisions' if n == 1 else f'{n} of your decisions'}. "
                          "Go ahead as planned, or change it?"),
                question_ar=(f"قبل ما بلّش «{es.get('title')}»: ممكن يتعارض مع "
                             f"{'قرار من قراراتك' if n == 1 else f'{n} من قراراتك'}. "
                             "منكمّل متل ما هو مخطط، ولا بدك تغيّره؟"),
                subject_kind="epic_spec", subject_key=str(es.get("id")))
            out["held"] = True
    except Exception as e:
        log.warning("project_prepare_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


def _repo_lookup(tenant_id: str) -> dict:
    from initiatives import store  # noqa: PLC0415
    return {r["name"].lower(): r for r in store.tenant_repos(tenant_id)}


async def plan_time_warnings(tenant_id: str, initiative_id: str, specs: list[dict]) -> dict:
    """3f: planned files linked to ANOTHER active project → that project's A is
    warned (source 'plan'; the PR-time alert of the same epic-spec is deduped)."""
    out = {"specs": 0, "new": 0}
    try:
        from initiatives import touch_alerts  # noqa: PLC0415
        repos = _repo_lookup(tenant_id)
        for es in specs:
            files = es.get("file_scopes") or es.get("files") or []
            repo = repos.get((es.get("repo") or "").lower())
            if not files or not repo or not es.get("id"):
                continue
            res = await touch_alerts.alert(
                tenant_id=tenant_id, spec={"id": f"es_{es['id']}", "initiative_id": initiative_id},
                project_id=repo["project_id"], files=list(files), source="plan",
                ref=f"planned: {es.get('title')}")
            out["specs"] += 1
            out["new"] += res.get("new") or 0
    except Exception as e:
        log.warning("project_plan_warnings_failed", tenant_id=tenant_id, error=str(e)[:300])
    return out


# ── a spec that ended without a PR → ask the A (R3.6), never stall silently ──

_SKIP_RE = re.compile(r"^\s*(skip|drop|not needed|no need|already done|done already|"
                      r"تخط|اتركه|اتركها|ما بدنا|مش لازم|مو لازم)", re.I)


def skip_answer(answer: str) -> bool:
    return bool(_SKIP_RE.search(answer or ""))


_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def _said_ar(last: str) -> str:
    """What Squad said, for the ARABIC card: only when it is Arabic itself —
    an English pipeline sentence inside the Arabic card read as broken
    (2026-10-29 owner); the English card keeps it."""
    if not last or not _ARABIC_RE.search(last):
        return ""
    latin = sum(1 for ch in last if "a" <= ch.lower() <= "z")
    arabic = len(_ARABIC_RE.findall(last))
    return last if arabic >= latin else ""


async def ask_about_failed(tenant_id: str, ini: dict, specs: list[dict], held: set,
                           out: Optional[dict] = None,
                           all_steps: Optional[list] = None) -> list:
    """A failed / blocked epic-spec without an open question blocks its goal
    forever (roll-up 'blocked', nothing to dispatch). Ask the A once: skip it,
    or say what to change and it is re-dispatched. Never raises.

    2026-10-29: a step that failed for a TRANSIENT infra reason (GitHub
    temporarily unavailable at pre-flight, a worker restart) is NOT asked:
    it is re-dispatched automatically with backoff (initiatives/transient.py;
    the step dict is reset to 'planned' so this tick dispatches it). Only when
    the automatic retries are used up does the A get the 🔁 card (+ Ops
    Attention). out (optional) collects 'infra_retried' / 'infra_waiting'."""
    asked: list[int] = []
    out = out if out is not None else {}
    try:
        from initiatives import approvals, plan_store, transient  # noqa: PLC0415
        for es in specs:
            if es.get("status") not in ("failed", "blocked") or int(es.get("id") or 0) in held:
                continue
            last = transient.last_message(es)
            st = transient.state(es, last)
            if st["kind"]:
                if st["action"] == "retry":
                    transient.retry(tenant_id, es, kind=st["kind"], attempt=st["attempts"] + 1)
                    out.setdefault("infra_retried", []).append(int(es["id"]))
                    continue
                if st["action"] == "wait":
                    out.setdefault("infra_waiting", []).append(int(es["id"]))
                    schedule_tick(tenant_id, ini["id"], delay_s=st["wait_s"] + 5,
                                  key=f"infra_retry:{es['id']}:{st['attempts']}")
                    continue
                await transient.ask_exhausted(tenant_id, ini, es, st)
                asked.append(int(es["id"]))
                continue
            # 2026-10-29 phase 5: a failed step that others need → its dependants are held
            # and ONE card lists them (🔁 retry · ✏️ re-plan · ⏭️ skip them too)
            from initiatives import step_bounds  # noqa: PLC0415
            hd = await step_bounds.hold_dependants(tenant_id, ini, es, all_steps or specs,
                                                   "failed")
            if hd.get("held") or hd.get("already"):
                asked.append(int(es["id"]))
                continue
            q = (f"'{es.get('title')}' ended without a pull request"
                 + (f" — Squad said: {last}" if last else "") + ". "
                 "Reply 'skip' to drop this step from the goal (e.g. it is already done), "
                 "or tell me what to change and I'll try it again.")
            said_ar = _said_ar(last)
            q_ar = (f"«{es.get('title')}» خلصت بلا PR"
                    + (f" — Squad قال: {said_ar}" if said_ar else "") + ". "
                    "«⏭️ تخطّى» بيشيل هالخطوة من الهدف (مثلاً إذا هي معمولة)؛ "
                    "أو قلّي شو بدك غيّر وبجرّب مرة تانية.")
            await approvals.ask_open_question(tenant_id=tenant_id, initiative=ini, question=q,
                                              question_ar=q_ar,
                                              asked_by="squad", subject_kind="epic_spec",
                                              subject_key=str(es["id"]))
            plan_store.event(es["epic_id"], "a_question", {"epic_spec": es["id"],
                                                           "text": "ended without a PR"})
            asked.append(int(es["id"]))
    except Exception as e:
        log.warning("project_failed_spec_ask_failed", tenant_id=tenant_id, error=str(e)[:300])
    return asked


# ── the tick ─────────────────────────────────────────────────────────────

def _blockers(tenant_id: str, initiative_id: str) -> list:
    """Open decisions of the project (initiatives/gate_guard.py); a failed
    read counts as a blocker (fail closed — the next tick looks again)."""
    from initiatives import gate_guard  # noqa: PLC0415
    try:
        return gate_guard.blocking(tenant_id, initiative_id)
    except gate_guard.GuardUnavailable as e:
        log.warning("project_gate_guard_unavailable", initiative_id=initiative_id,
                    error=str(e)[:200])
        return [{"id": 0, "decision_type": "unavailable"}]


async def _dispatch_real(tenant_id: str, ini: dict, m: dict, es: dict, brief: str,
                         orch: Any) -> dict:
    from initiatives import plan_store  # noqa: PLC0415
    from v2.epics import orchestrator as eo  # noqa: PLC0415
    repo = _repo_lookup(tenant_id).get((es.get("repo") or "").lower()) or {}

    def _stamp(spec_id: str) -> None:
        plan_store.stamp_spec(tenant_id, spec_id, initiative_id=ini["id"],
                              feature_id=es["epic_id"], milestone_id=m["id"])

    return await eo.advance_epic_spec({**es, "brief": brief, "initiative_id": ini["id"]},
                                      tenant_id=tenant_id,
                                      workspace_id=repo.get("workspace_id") or "", orch=orch,
                                      ping=make_ping(tenant_id, ini, es), on_spec_id=_stamp)


def recapture_prs(specs: list[dict]) -> list[int]:
    """Self-heal: an epic-spec captured as 'failed' although its spec DID open
    PR(s) (pre-fix pr_urls_from_spec read a column milestones does not have)
    → 'pr_open' with its PR urls, so the merge watch and the dependents move
    on. Mutates the given rows. Never raises."""
    healed: list[int] = []
    try:
        from v2.epics import driver  # noqa: PLC0415
        from v2.epics import orchestrator as eo  # noqa: PLC0415
        for s in specs:
            if s.get("status") != "failed" or not s.get("spec_id") or s.get("pr_urls"):
                continue
            prs = driver.pr_urls_from_spec(s["spec_id"])
            if prs:
                eo._update_spec(s["id"], status="pr_open", pr_urls=prs)
                s.update(status="pr_open", pr_urls=prs)
                healed.append(int(s["id"]))
                log.info("project_spec_recaptured", epic_spec=s["id"], prs=len(prs))
    except Exception as e:  # noqa: BLE001
        log.warning("project_recapture_failed", error=str(e)[:300])
    return healed


async def announce_merges(tenant_id: str, initiative_id: str) -> dict:
    """Record + send the progress lines of steps that just merged (inside the
    tick lock, like every progress.observe). Never raises."""
    try:
        from initiatives import progress  # noqa: PLC0415
        return await progress.observe(tenant_id, initiative_id, tick_out={})
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_announce_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return {}


async def _tell_stack(tenant_id: str, initiative_id: str, events: list) -> None:
    """The owner hears ONCE per stack event (progress ledger dedupes by key)."""
    if not events:
        return
    try:
        from initiatives import progress  # noqa: PLC0415
        await progress.flush(tenant_id, initiative_id, min_age_s=0, add=events)
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_tell_failed", initiative_id=initiative_id, error=str(e)[:200])


async def tick(tenant_id: str, initiative_id: str, *, orch: Any = None) -> dict:
    """One step for one executing project. Never raises."""
    out: dict[str, Any] = {"initiative": initiative_id, "action": "noop"}
    try:
        from initiatives import gate_guard, gates, plan_store, store  # noqa: PLC0415
        from v2.epics import orchestrator as eo  # noqa: PLC0415
        if not flag.is_active(tenant_id):
            out["action"] = "flag_off"
            return out
        ini = store.get(tenant_id, initiative_id)
        if not ini or ini.get("status") != "executing":
            out["action"] = "not_executing"
            return out
        # one thing on screen at a time (initiatives/question_queue.py): a
        # queued question / check-in whose turn came while nothing triggered
        # it (an answered gate, a question closed by the system) is shown now.
        # A no-op when something is already on screen.
        from initiatives import question_queue  # noqa: PLC0415
        await question_queue.advance(tenant_id, initiative_id)
        # 2026-11-03: an owner answer that contradicted a plan assumption → re-plan the
        # affected steps (code index + LLM) and show the plan-diff card (replan_answer.py)
        # 2026-11-03 (owner_clarity): a plan point still waiting on the owner that is
        # Squad's to settle (code-level / "you decide" / "it does not exist") is settled
        # from the owner's recorded words; its open cards close in place
        from initiatives import owner_clarity  # noqa: PLC0415
        oc_res = await owner_clarity.reevaluate(tenant_id, ini)
        if oc_res.get("settled"):
            out["clarity"] = oc_res["settled"]
        from initiatives import replan_answer  # noqa: PLC0415
        rp = await replan_answer.advance(tenant_id, ini)
        if rp:
            out["replan"] = rp
        a_id = initiator(tenant_id, initiative_id)
        plan_store.set_initiator(tenant_id, initiative_id, a_id or "")
        ms = plan_store.tree(tenant_id, initiative_id)
        m = plan_store.next_milestone(ms)
        out["initiator"] = a_id
        if not ms:
            return out
        for e in plan_store.epics_of(tenant_id, initiative_id):  # finished features
            mine = [x for x in ms if x["epic_id"] == e["id"]]
            if e["status"] == "executing" and mine and all(x["status"] == "complete" for x in mine):
                plan_store.set_epic_status(tenant_id, e["id"], "complete")
        if m is None:
            out.update(await gates.project_done(tenant_id, ini))
            return out
        out["milestone"] = {"id": m["id"], "n": m["n"], "checkin": m.get("checkin_state")}
        if m.get("checkin_state") != "confirmed":
            from initiatives import step_bounds  # noqa: PLC0415 — ✏️ re-plan after a skip
            out.update(await gates.ensure_checkin(tenant_id, ini, m, ms,
                                                  note=step_bounds.replan_note(m)))
            return out
        mode = dispatch_mode(tenant_id)
        out["mode"] = mode
        if mode == "off":
            out["action"] = "dispatch_off"
            return out
        specs = m["specs"]
        if mode == "on":
            from initiatives import merge_sync  # noqa: PLC0415
            out["recaptured"] = await asyncio.to_thread(recapture_prs, specs)
            # 2026-10-29: a finished step (PR open) is checked against every binding
            # decision BEFORE it can count as done (initiatives/constraints.py)
            from initiatives import constraints  # noqa: PLC0415
            # 2026-11-03: a step the owner's answer is re-planning gets no more PR cards (no
            # «step not done» / «merge it?» next to the plan-diff card) — replan_answer.py
            rp_held = replan_answer.held_now([s for x in ms for s in x.get("specs") or []])
            for es in [s for x in ms for s in x.get("specs") or [] if s.get("status") == "pr_open"
                       and int(s.get("id") or 0) not in rp_held]:
                cr = await constraints.on_finished(tenant_id, ini, es)
                if cr.get("held"):
                    out.setdefault("constraint_held", []).append(int(es["id"]))
            # 2026-10-29 phase 5: … and against its bounds — its own repo(s), its own kind of
            # deliverable, no other step's planned work (initiatives/step_bounds.py)
            from initiatives import step_bounds  # noqa: PLC0415
            every = [s for x in ms for s in x.get("specs") or []]
            for es in [s for s in every if s.get("status") == "pr_open"
                       and int(s.get("id") or 0) not in rp_held]:
                br = await step_bounds.on_finished(tenant_id, ini, es, every)
                if br.get("held"):
                    out.setdefault("bounds_held", []).append(int(es["id"]))
                    continue
                # 2026-11-02 B2: a step that must run on staging / production data → the owner
                from initiatives import env_run  # noqa: PLC0415
                if (await env_run.on_finished(tenant_id, ini, es, every)).get("held"):
                    out.setdefault("needs_owner_run", []).append(int(es["id"]))
                    continue
                from initiatives import no_merge  # noqa: PLC0415 — ran ✅ → merge it or not? (once)
                if (await no_merge.after_run(tenant_id, ini, es, every)).get("sent"):
                    out.setdefault("no_merge_asked", []).append(int(es["id"]))
            # a running step whose PR the bounds held: ONE card, never a silent wait (es84)
            from initiatives import step_bounds_held  # noqa: PLC0415
            for es in [s for s in every if s.get("status") == "dispatched"]:
                if (await step_bounds_held.on_held(tenant_id, ini, es)).get("asked"):
                    out.setdefault("bounds_held_asked", []).append(int(es["id"]))
            # the periodic merge poll covers EVERY open PR of the project (an
            # earlier goal's PR merged late must not stay "waiting" forever),
            # through merge_sync (CAS + the owner's merge notice + PR card)
            n_merged = len(await asyncio.to_thread(
                merge_sync.reconcile, tenant_id, initiative_id, source="tick",
                milestones=ms, kick_tick=False))
            if n_merged:
                out["merged"] = n_merged
                # the owner hears "✅ Merged" now — not after this tick's
                # dispatch + the 2-minute batch
                await announce_merges(tenant_id, initiative_id)
            # re-read the WHOLE tree: the dependency set below (merged_titles)
            # must see this tick's merges, or a dependent spec waits one more
            # tick (sandbox run: es39 dispatched 5 min after es38 merged).
            ms = plan_store.tree(tenant_id, initiative_id)
            specs = ms[m["n"] - 1]["specs"]
        roll = roll_up(specs)
        if roll == "complete":
            out.update(await gates.ensure_done(tenant_id, ini, m, ms))
            return out
        budget = plan_store.budget_cents()
        if not eo.budget_ok(plan_store.spent_cents(tenant_id, initiative_id), budget):
            out.update(await gates.budget_blocked(tenant_id, ini, m, budget))
            return out
        merged = {_t(t) for t in plan_store.merged_titles(ms)}
        held = plan_store.open_spec_questions(tenant_id, initiative_id)
        # 2026-10-29 phase 5: a skipped / failed step whose dependants are held does NOT
        # satisfy their dependency, and they wait for the owner's card (step_bounds)
        from initiatives import step_bounds  # noqa: PLC0415
        every = [s for x in ms for s in x.get("specs") or []]
        merged -= {_t(t) for t in step_bounds.unreleased_skips(every)}
        held = set(held) | step_bounds.held_ids(every)
        from initiatives import env_run  # noqa: PLC0415 — 2026-11-02: a confirmed env-run step's
        merged |= {_t(s.get("title")) for s in every  # artifact PR never holds its dependants
                   if s.get("status") == "pr_open" and env_run.enabled(tenant_id)
                   and env_run.confirmed(s)}
        if mode == "on":
            for es in [s for s in specs if s.get("status") == "skipped"]:
                hs = await step_bounds.hold_dependants(tenant_id, ini, es, every, "skipped")
                if hs.get("held"):
                    out.setdefault("dependants_held", []).extend(hs["held"])
                    held = set(held) | set(hs["held"])
                    merged.discard(_t(es.get("title")))
            infra: dict = {}
            asked = await ask_about_failed(tenant_id, ini, specs, held, out=infra,
                                           all_steps=every)
            # 18a: our superseded / duplicate PRs are closed (throttled, ours only)
            jn = await asyncio.to_thread(step_bounds.janitor, tenant_id, ini, every)
            if jn.get("closed") or jn.get("would_close"):
                out["janitor"] = jn
            # 2026-11-03 (Alex 11:16): a step PR our bot closed by mistake (no other open PR,
            # not merged) is reopened by Squad itself — right after any janitor close
            from initiatives import pr_auto_reopen  # noqa: PLC0415
            ar = await asyncio.to_thread(pr_auto_reopen.run, tenant_id, ini, every,
                                         force=bool(jn.get("closed")))
            if ar.get("reopened"):
                out["pr_auto_reopened"] = ar["reopened"]
            if asked:
                out["asked"] = asked
                held = set(held) | set(asked)
            out.update(infra)
        # 2026-10-29 gate invariant (initiatives/gate_guard.py): while ANY
        # decision of the project is open — a question shown or queued, a
        # check-in, a gate — no step starts. (Per-step holds alone let a
        # sibling step start next to an unanswered question: es65 at 03:07
        # and 05:57 on 2026-10-29.) The claim SQL enforces the same rule.
        all_open = _blockers(tenant_id, initiative_id)
        # 2026-11-02 (Alex): a question about ONE step holds only that step
        # (gate_guard.for_step); project-level decisions still hold every step
        blockers = gate_guard.for_step(all_open)
        held = set(held) | {gate_guard.step_of(r) for r in all_open} - {0}
        # capacity: SQ_PROJECTS_MAX_PARALLEL (2026-11-10: default 4, ceiling 8;
        # same-repo steps allowed — v2/same_repo.py), limited by the memory valve
        # (host MemAvailable headroom per step / builder memory.events → 1) —
        # initiatives/capacity_valve.py.
        from initiatives import capacity_valve  # noqa: PLC0415
        from v2 import same_repo as _same_repo  # noqa: PLC0415
        same_repo = _same_repo.enabled(tenant_id)
        n_live = sum(1 for s in specs if s.get("status") in IN_FLIGHT)
        cap, valve = await asyncio.to_thread(
            lambda: capacity_valve.effective_cap(max_parallel(), in_flight=n_live))
        out["same_repo"] = same_repo
        out["capacity"] = cap
        if valve:
            out["capacity_valve"] = valve
        if blockers:
            out["blocked_by"] = gate_guard.ids(blockers)[:10]
            picked, reason = [], "waiting_on_answers"
        else:
            from initiatives import stack  # noqa: PLC0415
            picked, reason = select_for_dispatch(specs, merged=merged, held=held,
                                                 cap=cap, open_pr_cap=max_open_prs(),
                                                 stack=mode == "on"
                                                 and not same_repo,
                                                 same_repo=same_repo)
        out.update(reason=reason, picked=[p["id"] for p in picked])
        done_dry = set()
        if mode == "dry_run":
            done_dry = {int((ev.get("data_json") or {}).get("epic_spec") or 0)
                        for ev in plan_store.events_for({m["epic_id"]}, "dry_dispatch")}
        steps = []
        stack_events: list = []
        for es in picked:
            if mode == "dry_run" and int(es["id"]) in done_dry:
                steps.append({"epic_spec": es["id"], "action": "dry_already_recorded"})
                continue
            if steps and gate_guard.for_step(_blockers(tenant_id, initiative_id), int(es["id"])):
                # an earlier step of THIS tick asked (pre-check / contradiction):
                # the rest waits — one question at a time, nothing starts
                steps.append({"epic_spec": es["id"], "action": "held_for_decision"})
                break
            stacked_on = None
            from v2 import test_policy as _tp  # noqa: PLC0415
            if mode == "on" and not same_repo and not _tp.removal_only(es.get("brief")):
                # an owner-requested test removal starts from the base branch, never on
                # top of another step's open PR. Same-repo parallel (default): every
                # step branches from the default branch — its deps are merged first.
                from initiatives import stack  # noqa: PLC0415
                base = stack.top_of_repo(every, (es.get("repo") or "").strip(),
                                         await asyncio.to_thread(stack.stacks_of, every))
                if base is not None:
                    stacked_on = base
            if mode == "on":   # 2026-11-03: tests only on request — the last net
                from initiatives import test_guard  # noqa: PLC0415
                tg = await asyncio.to_thread(test_guard.on_dispatch, tenant_id, ini, es)
                if tg["action"] == "skipped":
                    steps.append({"epic_spec": es["id"], "action": "skipped_tests_not_requested"})
                    continue
                es = {**es, "brief": tg["brief"]}
            prep = await prepare(tenant_id, ini, m, es)
            if prep["held"]:
                steps.append({"epic_spec": es["id"], "action": "held_question"})
                continue
            if mode == "dry_run":
                plan_store.event(es["epic_id"], "dry_dispatch", {
                    "epic_spec": es["id"], "title": es.get("title"), "repo": es.get("repo"),
                    "milestone": m["id"], "initiator": a_id, "decision_ids": prep["injected"],
                    "tokens": prep["tokens"], "brief_chars": len(prep["brief"])})
                steps.append({"epic_spec": es["id"], "action": "dry_dispatch",
                              "decisions": prep["injected"]})
            elif orch is not None:
                if stacked_on is not None:
                    from initiatives import stack  # noqa: PLC0415
                    rec = await asyncio.to_thread(stack.prepare_dispatch, es, stacked_on)
                    if rec is None:   # the lower PR's branch is unreadable: next tick
                        steps.append({"epic_spec": es["id"], "action": "stack_base_unusable"})
                        continue
                    stack_events.append(stack.progress_event(ms, es, "started", stacked_on))
                r = await _dispatch_real(tenant_id, ini, m, es, prep["brief"], orch)
                steps.append({"epic_spec": es["id"], **r,
                              **({"stacked_on": int(stacked_on["id"])} if stacked_on else {})})
        if mode == "on" and orch is not None:  # step in-flight specs one driver step
            for es in [s for s in specs if s.get("status") == "dispatched"]:
                r = await _dispatch_real(tenant_id, ini, m, es, es.get("brief") or "", orch)
                steps.append({"epic_spec": es["id"], **r})
        if mode == "on":
            from initiatives import stack  # noqa: PLC0415
            rec = await asyncio.to_thread(stack.reconcile, tenant_id, ms)
            if rec.get("retargeted") or rec.get("rerun") or rec.get("changes"):
                out["stack"] = {k: v for k, v in rec.items() if k != "events"}
            stack_events += rec.get("events") or []
            await _tell_stack(tenant_id, initiative_id, [e for e in stack_events if e])
        out.update(action="advanced", steps=steps)
    except Exception as e:
        log.warning("project_tick_failed", tenant_id=tenant_id, initiative_id=initiative_id,
                    error=str(e)[:300])
        out["action"] = "error"
    log.info("project_tick", tenant_id=tenant_id, initiative_id=initiative_id,
             action=out.get("action"), reason=out.get("reason"), mode=out.get("mode"),
             capacity=out.get("capacity"), capacity_valve=out.get("capacity_valve"),
             same_repo=out.get("same_repo"))
    return out


_worker_orch: Any = None


def _orchestrator():
    """The spec orchestrator for real dispatch. In the agent process reuse the
    app singleton (main already imported); in the durable worker build our own
    SpecOrchestrator(shared.wa_send) — the same construction the worker's
    spec_gen job uses — instead of importing the whole FastAPI app module.
    Epic sessions route every pipeline message to the epic sink (shared.wa_send
    channel 'epic'), so no human is ever messaged from here."""
    global _worker_orch
    import sys  # noqa: PLC0415
    try:
        main = sys.modules.get("main")
        getter = getattr(main, "_get_spec_orchestrator", None) if main else None
        if getter is not None:
            got = getter()
            if got is not None:
                return got
        if _worker_orch is None:
            from shared import wa_send  # noqa: PLC0415
            from v2.orchestration.spec_orchestrator import SpecOrchestrator  # noqa: PLC0415
            _worker_orch = SpecOrchestrator(wa_send)
        return _worker_orch
    except Exception as e:
        log.warning("project_tick_no_orchestrator", error=str(e)[:200])
        return None


TICK_LOCK_TTL_S = 900
KICK_RETRY_S = 20
KICK_RETRIES = 30          # ≈ 10 min of retries while a long tick holds the lock


def _tick_lock(iid: str, holder: str, *, release: bool = False) -> bool:
    """One tick per project at a time (a lease-recovered tick and the next
    periodic tick must never overlap → ≤ 2 in flight holds). TTL lock in
    system_locks; a crashed holder's lock expires. Fails CLOSED (skip)."""
    try:
        from job_queue import push_lock  # noqa: PLC0415
        name = f"{JOB_TICK}:{iid}"
        if release:
            return push_lock.release(name, holder)
        return push_lock.try_acquire(name, holder, TICK_LOCK_TTL_S)
    except Exception as e:
        log.warning("project_tick_lock_failed", initiative_id=iid, error=str(e)[:200])
        return False


def _still_executing(tenant_id: str, iid: str) -> bool:
    try:
        from initiatives import store  # noqa: PLC0415
        ini = store.get(tenant_id, iid)
        return bool(flag.is_active(tenant_id) and ini and ini.get("status") == "executing")
    except Exception as e:
        log.warning("project_tick_status_failed", initiative_id=iid, error=str(e)[:200])
        return True  # unknown → keep the chain alive; tick() re-checks


async def run(job: dict, ctx) -> None:
    """durable_runner entry for initiative.tick — one tick per project.

    Deploy/restart safe: the NEXT tick is enqueued BEFORE this one runs (same
    time-bucket idempotency key, so a lease-recovered retry never doubles it),
    so a worker killed mid-tick never breaks the chain; the tick itself is
    idempotent (dispatch claim is a CAS, an interrupted dispatch is resumed by
    advance_epic_spec) and serialized per project by a TTL lock."""
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tenant_id, iid = (p.get("tenant_id") or "").strip(), (p.get("initiative_id") or "").strip()
    if not tenant_id or not iid:
        return
    if not _still_executing(tenant_id, iid):
        log.info("project_tick_job_done", job=job.get("id"), action="not_executing")
        return
    kick, retry = (p.get("kick") or "").strip(), int(p.get("retry") or 0)
    if not kick:  # a kick is extra — the periodic chain keeps its own buckets
        schedule_tick(tenant_id, iid, delay_s=tick_seconds())
    holder = f"{job.get('id') or 'tick'}:{os.getpid()}:{time.time_ns()}"
    if not _tick_lock(iid, holder):
        if kick and retry < KICK_RETRIES:  # a merge kick never gets lost behind a busy tick
            schedule_tick(tenant_id, iid, delay_s=KICK_RETRY_S, key=f"kick:{kick}:r{retry + 1}",
                          kick=kick, retry=retry + 1)
        log.info("project_tick_job_done", job=job.get("id"), action="skip_locked",
                 kick=bool(kick))
        return
    try:
        merge_kick = kick.startswith(("merge:", "inflight:"))
        if merge_kick:
            # a webhook already marked the step merged: the owner's "✅ Merged"
            # card goes out BEFORE this tick dispatches the next step
            await announce_merges(tenant_id, iid)
        orch = _orchestrator() if dispatch_mode(tenant_id) == "on" else None
        res = await tick(tenant_id, iid, orch=orch)
        if merge_kick and res.get("action") not in ("flag_off", "not_executing"):
            # this tick may just have captured the merged PR's step (its spec
            # finished after the webhook): flip it now, not at the next tick
            from initiatives import merge_sync  # noqa: PLC0415
            flipped = await asyncio.to_thread(merge_sync.reconcile, tenant_id, iid,
                                              source="kick", kick_tick=False)
            if flipped:
                res["merged_after"] = flipped
                schedule_tick(tenant_id, iid, delay_s=0, key=f"kick:merge:{flipped[0]}:after",
                              kick=f"merge:{flipped[0]}")
        from initiatives import step_kick  # noqa: PLC0415
        if step_kick.follow_up(res):
            # a step was captured at the END of this tick: dispatch the next one now
            cap = ",".join(str(s.get("epic_spec")) for s in res.get("steps") or []
                           if s.get("action") == "captured")
            schedule_tick(tenant_id, iid, delay_s=0, key=f"kick:captured:{cap}",
                          kick=f"captured:{cap}")
        if res.get("action") not in ("flag_off", "not_executing"):
            # progress updates to the A (started / PR / CI / merged / blocked),
            # still under the tick lock — never raises
            from initiatives import progress  # noqa: PLC0415
            res["progress"] = await progress.observe(tenant_id, iid, tick_out=res)
            # ONE "PRs waiting for your merge" card
            from initiatives import merge_batch_card  # noqa: PLC0415
            res["merge_card"] = await merge_batch_card.refresh(tenant_id, iid)
    finally:
        _tick_lock(iid, holder, release=True)
    log.info("project_tick_job_done", job=job.get("id"), action=res.get("action"))


# ── follow-ups of an answered question (R3.6 / R6.4) ─────────────────────

def mark_skipped(tenant_id: str, epic_spec_id: int, brief: str) -> str:
    """Record a step the A dropped as 'skipped'. Falls back to 'merged' only
    if the DB does not know 'skipped' yet (alembic 094 not applied) — the
    goal must never stall on a deploy-order race. Returns the status set."""
    from initiatives import plan_store  # noqa: PLC0415
    try:
        plan_store.update_epic_spec(tenant_id, epic_spec_id, status="skipped", brief=brief)
        return "skipped"
    except Exception as e:  # noqa: BLE001 — CHECK violation pre-094
        log.warning("project_skip_status_fallback", epic_spec=epic_spec_id, error=str(e)[:200])
        plan_store.update_epic_spec(tenant_id, epic_spec_id, status="merged", brief=brief)
        return "merged"


def on_answer(*, tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> dict:
    """Called by store.answer_question for Phase 3 subjects. Never raises."""
    try:
        from initiatives import memory, plan_store, store  # noqa: PLC0415
        kind, key = question.get("subject_kind"), question.get("subject_key") or ""
        if kind == "epic_spec" and key.isdigit():
            # a step's planner question (initiatives/step_watch): the answer
            # resumes the parked session — no new spec, earlier steps kept
            from initiatives import step_watch  # noqa: PLC0415
            pw = step_watch.planner_answer(tenant_id, initiative_id, question, answer)
            if pw:
                schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
                return pw
            from initiatives import (
                constraints,  # noqa: PLC0415 — ✅ accept as an exception
                env_run,  # noqa: PLC0415 — B2 ✅ we ran it (results)
                step_bounds,  # noqa: PLC0415 — phase 5 cards
            )
            sba = env_run.on_answer(tenant_id, initiative_id, question, answer, user_id) or \
                step_bounds.on_answer(tenant_id, initiative_id, question, answer, user_id)
            if sba:
                schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
                return sba
            acc = constraints.on_answer(tenant_id, initiative_id, question, answer, user_id)
            if acc:
                schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
                return acc
            es = plan_store.epic_spec(tenant_id, int(key))
            if not es or es.get("initiative_id") != initiative_id:
                return {}
            brief = (f"{es.get('brief') or ''}\n\nAnswer from the decision-maker "
                     f"(decision #{question.get('id')}): {answer[:1500]}")
            from initiatives import reuse  # noqa: PLC0415 — a held step's ♻️ / ➕ / 🆕
            line = reuse.answer_line({**question, "raci_snapshot": store._load(
                question.get("raci_snapshot")) or {}}, answer)
            if line:
                brief = f"{es.get('brief') or ''}\n\n{line} (decision #{question.get('id')})"
            from initiatives import transient  # noqa: PLC0415
            if es.get("status") in ("blocked", "failed"):
                from initiatives import step_bounds_held  # noqa: PLC0415 — no zombie session
                step_bounds_held.close_parked_session(es, reason=f"answer #{question.get('id')}")
            if es.get("status") in ("blocked", "failed") and transient.retry_answer(answer):
                # 🔁 Try again (2026-10-29): the same step, a fresh spec, brief
                # unchanged — a new round of automatic retries
                transient.retry_by_a(tenant_id, es, question_id=question.get("id"),
                                     user_id=user_id)
                schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
                return {"retried_epic_spec": int(key)}
            if es.get("status") in ("blocked", "failed") and skip_answer(answer):
                # The A drops the step (e.g. a sibling spec already did it):
                # recorded as 'skipped' (never 'merged' — there is no PR); it
                # counts as done for the goal and its dependents (DONE).
                mark_skipped(tenant_id, int(key), brief)
                plan_store.event(es["epic_id"], "skipped_by_a", {
                    "epic_spec": int(key), "question_id": question.get("id"), "by": user_id})
                schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
                return {"skipped_epic_spec": int(key)}
            fields: dict = {"brief": brief}
            if es.get("status") in ("blocked", "failed"):
                step_bounds.record_superseded(es, "redone with the decision-maker's change")
                fields["status"] = "planned"  # a clarify closed the session → re-dispatch
                fields["spec_id"] = None      # a NEW spec — not the failed one again
            plan_store.update_epic_spec(tenant_id, int(key), **fields)
            schedule_tick(tenant_id, initiative_id, key=f"answer:{question.get('id')}")
            return {"resumed_epic_spec": int(key)}
        if kind == "decision_stale" and key.isdigit():
            retire = memory.answer_retires(answer)
            from security.secret_redactor import redact_text as _redact_text  # noqa: PLC0415
            if retire:
                plan_store._db().execute("UPDATE decision_log SET status = 'stale', outcome = %s, "
                           "updated_at = now() WHERE id = %s AND tenant_id = %s "
                           "AND status = 'active'",
                           (_redact_text(f"retired by A (question #{question.get('id')})"),
                            int(key), tenant_id))
            store.update_snapshot(tenant_id, int(key), {"stale_check_answer": {
                "question_id": question.get("id"), "retired": retire, "by": user_id}})
            return {"decision_retired": retire, "decision_id": int(key)}
    except Exception as e:
        log.warning("project_answer_followup_failed", tenant_id=tenant_id, error=str(e)[:300])
    return {}
