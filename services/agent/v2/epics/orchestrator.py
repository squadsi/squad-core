"""v2/epics/orchestrator.py — M3.2: the epic phase loop (single-step, restart-safe).

Advances an approved epic one tick at a time (swept like the auto-review loop),
all state in the DB so it survives restarts/deploys. Per tick, for the epic's
ACTIVE phase:
  • dispatch `planned` specs up to a concurrency cap, REPO-DISJOINT (two specs in
    the same repo would collide at the 8 PM merge → defer one) — fable's fix;
  • advance each in-flight spec ONE step via the headless driver (driver.py):
    the single synthetic_approve, PR capture, or park+ping;
  • when every spec's PR(s) are merged, complete the phase and activate the next;
  • enforce the per-epic budget ceiling (SQ_EPICS_BUDGET_CENTS) — over → block+ping.

The async glue touches the live orchestrator, so it is fully guarded/no-raise and
. The DECISIONS (budget, disjoint dispatch selection, phase
status) are PURE and unit-tested. Re-reviewed by fable before any activation.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.log_privacy import text_tag
from observability.logging import get_logger
from v2.epics import driver, merge_watch

_log = get_logger("squadcode.epics.orchestrator")

DEFAULT_CONCURRENCY = 2  # intake-storm guard (PR #62 class)


# ── PURE decisions (unit-tested) ─────────────────────────────────────

def budget_ok(spent_cents: int, budget_cents: Optional[int]) -> bool:
    """True if under the per-epic ceiling. No ceiling set (None/0) → unbounded."""
    if not budget_cents or budget_cents <= 0:
        return True
    return (spent_cents or 0) < budget_cents


def select_dispatchable(specs: list[dict], *, cap: int, in_flight: int,
                        repo_disjoint: bool = True) -> list[dict]:
    """Pick `planned` specs to dispatch this tick: up to (cap - in_flight) slots.
    repo_disjoint (legacy, v2/same_repo.py flag off): never co-dispatch two specs
    in the same repo. on, callers pass False — each
    spec has its own branch + workspace and merge conflicts are the developer's
    job (Alex 2026-11-10). Specs with no repo are treated as independent."""
    slots = max(0, cap - max(0, in_flight))
    picked: list[dict] = []
    used_repos: set[str] = set()
    for s in specs:
        if len(picked) >= slots:
            break
        if s.get("status") != "planned":
            continue
        repo = (s.get("repo") or "").strip()
        if repo_disjoint and repo and repo in used_repos:
            continue
        picked.append(s)
        if repo:
            used_repos.add(repo)
    return picked


def phase_status_from_specs(spec_statuses: list[str]) -> str:
    """Roll spec statuses into a phase status: blocked > active > complete.
    A partial_success/failed/blocked spec blocks the phase (founder overrides)."""
    if not spec_statuses:
        return "planned"
    if any(s in ("blocked", "failed", "partial_success") for s in spec_statuses):
        return "blocked"
    if all(s in ("merged", "skipped") for s in spec_statuses):  # skipped = dropped by the A
        return "complete"
    return "active"


# ── Impure glue (guarded, gated) ─────────────────────────────────────

def epics_enabled() -> bool:
    return True


def _update_spec(spec_id_row: int, **fields) -> None:
    if not fields:
        return
    try:
        import json

        import db
        sets, vals = [], []
        for k, v in fields.items():
            if k == "pr_urls":
                sets.append("pr_urls=%s"); vals.append(json.dumps(v))
            else:
                sets.append(f"{k}=%s"); vals.append(v)
        sets.append("updated_at=now()")
        vals.append(spec_id_row)
        # a step the merge webhook already marked merged / the A skipped never
        # moves back (a tick that read it in flight a moment earlier would
        # otherwise re-open it as 'pr_open' — initiatives/merge_sync)
        guard = (" AND status NOT IN ('merged', 'skipped')"
                 if fields.get("status") in ("pr_open", "failed", "blocked", "planned") else "")
        with db.get_cursor() as cur:
            cur.execute(f"UPDATE epic_specs SET {', '.join(sets)} WHERE id=%s{guard}", vals)
    except Exception as e:  # noqa: BLE001
        _log.warning("epics _update_spec failed: %s", type(e).__name__)


async def _ping_founder(epic_id: int, text: str) -> None:
    """Surface a park/block to the founder — recorded as an epic_event AND
    DELIVERED to the epic owner's real channel (fable fix: an epic_event with no
    consumer is invisible). Best-effort, never raises."""
    owner = ""
    try:
        import json

        import db
        with db.get_cursor() as cur:
            cur.execute("INSERT INTO epic_events (epic_id, kind, data_json) "
                        "VALUES (%s, 'founder_ping', %s)",
                        (epic_id, json.dumps({"text": text[:2000]})))
            cur.execute("SELECT created_by FROM epics WHERE id=%s", (epic_id,))
            row = cur.fetchone()
            owner = (row or {}).get("created_by") or ""
        _log.info("epics founder_ping epic=%s: %s", epic_id, text_tag(text))
    except Exception as e:  # noqa: BLE001
        _log.debug("epics ping record skipped: %s", type(e).__name__)
    if not owner:
        return
    try:
        from shared import wa_send  # the founder's REAL channel, not the epic sink
        await wa_send(owner, f"🧭 Epic #{epic_id} — {text}", "web", owner)
    except Exception as e:  # noqa: BLE001
        _log.debug("epics ping deliver skipped: %s", type(e).__name__)


def _sess_data(sess: Optional[dict]) -> dict:
    """session.data as a dict — tolerating the JSON-string shape some rows carry
    (guards the AttributeError fable flagged)."""
    d = (sess or {}).get("data")
    if isinstance(d, dict):
        return d
    if isinstance(d, str) and d.strip():
        try:
            import json
            j = json.loads(d)
            return j if isinstance(j, dict) else {}
        except (ValueError, TypeError) as e:
            _log.debug("epics _sess_data parse skipped: %s", type(e).__name__)
            return {}
    return {}


# A session still at 'intake' with no spec this long after the claim was never
# fed its brief (the process died between create_session and handle_message).
INTAKE_GRACE_S = 600


def interrupted_dispatch(sess: Optional[dict], *, ever: bool,
                         now: Optional[float] = None) -> str:
    """PURE: how to resume a claimed ('dispatched') epic-spec with no spec yet.
    'create' — no session was ever created; 'feed' — the session sits at
    'intake' past the grace window; '' — nothing to resume (normal flow)."""
    if sess is None:
        return "" if ever else "create"
    if (sess.get("state") or "") != "intake":
        return ""
    ts = sess.get("updated_at") or sess.get("created_at")
    try:
        import time as _time
        age = (now or _time.time()) - ts.timestamp()
    except Exception as e:  # noqa: BLE001 — unknown age → never re-feed
        _log.debug("epics interrupted_dispatch: unknown session age (%s)", type(e).__name__)
        return ""
    return "feed" if age >= INTAKE_GRACE_S else ""


def _session_ever(phone: str, tenant_id: str) -> bool:
    """True if ANY v2 session (any state) exists for this epic phone. Fails
    SAFE (True) — on error we never re-dispatch (no duplicate work)."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT 1 FROM v2_sessions WHERE phone = %s AND tenant_id = %s LIMIT 1",
                        (phone, tenant_id))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.warning("epics _session_ever failed: %s", type(e).__name__)
        return True


def _seed_epic_lang(sess: Any, phone: str) -> None:
    """Pipeline messages of an epic session follow the PROJECT language
    (session_manager.seed_session_lang_tag → driver.epic_lang). Best-effort."""
    try:
        from v2.orchestration import session_manager
        sid = (sess or {}).get("id") if isinstance(sess, dict) else None
        if sid:
            session_manager.seed_session_lang_tag(sid, phone)
    except Exception as e:  # noqa: BLE001
        _log.debug("epics seed lang skipped: %s", type(e).__name__)


async def advance_epic_spec(spec: dict, *, tenant_id: str, workspace_id: str,
                            orch: Any, ping: Any = None, on_spec_id: Any = None) -> dict:
    """ONE step for one epic-spec. Idempotent per tick; never raises. Returns
    {action, ...}. Actions: dispatched | skip_claimed | approved | captured |
    parked | failed_no_session | wait | error.

    Projects (Phase 3): `ping` replaces the founder ping (an initiative epic
    routes parks/failures to its RACI A — initiatives/execution.py) and
    `on_spec_id` is called once with the real spec id (R2.1 stamping)."""
    out: dict[str, Any] = {"action": "wait", "spec": spec.get("id")}
    _ping = ping or _ping_founder
    try:
        epic_id = spec["epic_id"]
        row_id = spec["id"]
        phone = driver.epic_phone(epic_id, row_id)
        # 2026-10-29 gate invariant (initiatives/gate_guard.py): a project
        # step never STARTS (claim, resumed brief, auto-approved spec) while a
        # decision of its project is open. Classic epics have no project → [].
        from initiatives import gate_guard
        from v2.orchestration import session_manager
        blockers = gate_guard.blocking_for_epic(epic_id, int(row_id))  # this step's (2026-11-02)
        out["blocked_by"] = gate_guard.ids(blockers)

        # 1) planned → claim + dispatch (create session, feed the brief).
        if spec.get("status") == "planned":
            if blockers:
                out["action"] = "held_for_decision"
                return out
            if not driver.claim_dispatch(row_id):   # the CAS re-checks in SQL
                out["action"] = "skip_claimed"
                return out
            late = gate_guard.blocking_for_epic(epic_id, int(row_id))
            if late:
                # a decision committed between our read and the claim — undo
                # the claim before anything starts, and tell Ops (a race we
                # want to see, even though nothing ran)
                _update_spec(row_id, status="planned")
                gate_guard.violated(where="claim_race_reverted", epic_spec=int(row_id),
                                    decisions=gate_guard.ids(late),
                                    detail="claim reverted before the brief was fed")
                out["action"] = "held_for_decision"
                return out
            _seed_epic_lang(session_manager.create_session(
                phone, tenant_id, workspace_id, channel="epic", chat_id=phone), phone)
            await orch.handle_message(phone, spec.get("brief") or "", "epic",
                                      phone, tenant_id, workspace_id)
            out["action"] = "dispatched"
            return out

        # 2) in-flight → read session + spec state, act via the driver policy.
        sess = session_manager.get_active_session(phone, tenant_id)
        spec_gen_id = spec.get("spec_id") or _sess_data(sess).get("spec_id")
        # Interrupted dispatch (deploy/restart between the claim and the brief
        # reaching the pipeline). The claim is a CAS, so exactly one tick owns
        # the epic-spec; resume it instead of failing it / waiting forever:
        #   a) claimed, but NO session was ever created → create + feed;
        #   b) session created but the brief never fed (still 'intake' with no
        #      spec after the grace window) → feed the brief once more.
        if spec.get("status") == "dispatched" and not spec_gen_id:
            resume = interrupted_dispatch(sess, ever=(sess is not None
                                                      or _session_ever(phone, tenant_id)))
            if resume and blockers:
                out["action"] = "held_for_decision"
                return out
            if resume == "create":
                _seed_epic_lang(session_manager.create_session(
                    phone, tenant_id, workspace_id, channel="epic", chat_id=phone), phone)
            if resume:
                await orch.handle_message(phone, spec.get("brief") or "", "epic",
                                          phone, tenant_id, workspace_id)
                out["action"] = f"resumed_{resume}"
                return out
        # Fix 2 (zombie guard): the session ended before producing a spec (a
        # no-projects / generation / clarify close) → don't wait forever; fail +
        # ping so the epic surfaces instead of hanging silently.
        if sess is None and not spec_gen_id:
            # 2026-11-02: OUR restart interrupted it (recovery stamped the session) → Squad
            # re-dispatches the step itself, max 2 (initiatives/resume_interrupted.py) —
            # never an owner question, never skipped.
            from initiatives import resume_interrupted as _ri
            if blockers and _ri.decide(_ri.last_session(phone, tenant_id), 0,
                                       _ri.enabled(tenant_id)):
                out["action"] = "held_for_decision"
                return out
            if _ri.plan_retry(tenant_id, epic_id, int(row_id), phone,
                              spec.get("initiative_id") or ""):
                _seed_epic_lang(session_manager.create_session(
                    phone, tenant_id, workspace_id, channel="epic", chat_id=phone), phone)
                await orch.handle_message(phone, spec.get("brief") or "", "epic",
                                          phone, tenant_id, workspace_id)
                out["action"] = "resumed_interrupted"
                return out
            _update_spec(row_id, status="failed")
            await _ping(
                epic_id, f"Epic-spec {row_id} could not start (its session ended "
                "before a spec was generated) — check the brief / repo access.")
            out["action"] = "failed_no_session"
            return out
        if spec_gen_id and not spec.get("spec_id"):
            _update_spec(row_id, spec_id=spec_gen_id)
            if on_spec_id is not None:
                try:
                    on_spec_id(spec_gen_id)
                except Exception as e:  # noqa: BLE001 — stamping is best-effort
                    _log.debug("epics on_spec_id skipped: %s", type(e).__name__)
        spec_state = ""
        if spec_gen_id:
            from v2.spec import get_spec
            srow = get_spec(spec_gen_id)
            spec_state = (srow or {}).get("state") or ""
        sess_state = (sess or {}).get("state") or ""
        action = driver.driver_action(sess_state, spec_state)

        if action == "approve" and blockers:
            out["action"] = "held_for_decision"   # the generated spec waits
        elif action == "approve":
            ok = await orch.synthetic_approve(session=sess, reason="epic_auto") \
                if sess else False
            out["action"] = "approved" if ok else "approve_failed"
        elif action == "done":
            prs = driver.pr_urls_from_spec(spec_gen_id) if spec_gen_id else []
            if not prs and spec_gen_id and driver.pr_pending_for_spec(spec_gen_id):
                # work pushed, PR held (open decision) or retrying — the PR
                # sweep opens it; NOT "ended without a pull request"
                out["action"] = "pr_pending"
                return out
            _update_spec(row_id, status=("pr_open" if prs else "failed"),
                         pr_urls=prs, spec_id=spec_gen_id or None)
            out["action"] = "captured"; out["prs"] = prs
        elif action == "planner_ask" and spec.get("initiative_id") and sess:
            # a project step's planner question: Squad answers itself when it
            # can, else the project's A is asked; the answer resumes THIS session
            from initiatives import step_watch, store
            ini = store.get(tenant_id, spec["initiative_id"])
            if ini:
                out.update(await step_watch.on_planner_park(tenant_id, ini, spec, sess, orch))
        elif action == "wait" and spec.get("initiative_id") and spec_gen_id \
                and spec.get("status") == "dispatched":
            # deadman for a project step: no progress for N min → resume once,
            # then Ops + the owner (initiatives/step_watch.check_stall)
            from initiatives import step_watch, store
            ini = store.get(tenant_id, spec["initiative_id"])
            if ini:
                r = await step_watch.check_stall(tenant_id, ini, spec, sess, spec_gen_id, orch)
                if r.get("action") != "wait":
                    out.update(r)
        elif action == "park_ping":
            _update_spec(row_id, status="blocked")
            await _ping(
                epic_id, f"Epic-spec {row_id} parked at '{sess_state}' — needs you. "
                f"Resolve it, then reply `/epic resume {epic_id}`.")
            out["action"] = "parked"
    except Exception as e:  # noqa: BLE001
        _log.warning("epics advance_epic_spec failed: %s", type(e).__name__)
        out["action"] = "error"
    return out


def refresh_pr_merges(specs: list[dict], *, tenant_id: str = "") -> int:
    """For each 'pr_open' spec, poll its PRs; mark 'merged' when ALL merged.
    Returns count newly merged. Guarded."""
    merged = 0
    for s in specs:
        if s.get("status") != "pr_open":
            continue
        try:
            import json
            urls = s.get("pr_urls") or []
            if isinstance(urls, str):
                urls = json.loads(urls or "[]")
            st = merge_watch.spec_merge_status(urls, tenant_id=tenant_id)
            if st["all_merged"]:
                _update_spec(s["id"], status="merged")
                merged += 1
                if s.get("spec_id"):  # R5.5 merged_at (webhook is primary)
                    from initiatives import timestamps as _spec_ts  # noqa: PLC0415
                    _spec_ts.stamp_merged_for_spec(s["spec_id"])
        except Exception as e:  # noqa: BLE001
            # a silent skip here once left a merged step "waiting" — be loud
            _log.warning("epics refresh_pr_merges skipped: %s", type(e).__name__)
    return merged


def pick_active_phase(phases: list[dict]) -> Optional[dict]:
    """The lowest-order phase not yet complete — the one the tick works on. PURE."""
    for ph in sorted(phases, key=lambda p: p.get("order_idx", 0)):
        if ph.get("status") != "complete":
            return ph
    return None


def epic_done(phases: list[dict]) -> bool:
    """PURE: the epic is complete when it has phases and all are complete."""
    return bool(phases) and all(p.get("status") == "complete" for p in phases)


def epic_spent_cents(epic_id: int) -> int:
    """Real per-epic spend: sum cost_cents_running across the epic's child specs
    (the meter — cost/meter.charge maintains specs.cost_cents_running). Best-effort,
    0 on error. NOTE: undercounts spec-gen (spec_id NULL during generation) — treat
    the ceiling as a floor-estimate, not exact (fable)."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(s.cost_cents_running),0) AS c FROM specs s "
                "JOIN epic_specs es ON es.spec_id = s.id WHERE es.epic_id=%s",
                (epic_id,))
            row = cur.fetchone()
            return int((row or {}).get("c") or 0)
    except Exception as e:  # noqa: BLE001
        _log.debug("epics spent_cents skipped: %s", type(e).__name__)
        return 0


def resume_epic(epic_id: int) -> int:
    """`/epic resume <id>`: un-block a parked epic — blocked specs → planned so the
    tick re-dispatches them. Returns count reset. Best-effort."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("UPDATE epic_specs SET status='planned', updated_at=now() "
                        "WHERE epic_id=%s AND status='blocked' RETURNING id",
                        (epic_id,))
            n = len(cur.fetchall() or [])
            cur.execute("UPDATE epic_phases SET status='active' "
                        "WHERE epic_id=%s AND status='blocked'", (epic_id,))
        _log.info("epics resume epic=%s reset=%s", epic_id, n)
        return n
    except Exception as e:  # noqa: BLE001
        _log.warning("epics resume failed: %s", type(e).__name__)
        return 0


def approve_epic(epic_id: int) -> bool:
    """Founder approval gate: a decomposed epic → executing so the tick starts
    building phase 1. Only advances from decomposed/awaiting_approval. Returns True
    on success. Best-effort."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE epics SET status='executing', updated_at=now() WHERE id=%s "
                "AND status IN ('decomposed','awaiting_approval') RETURNING id",
                (epic_id,))
            if cur.fetchone() is None:
                return False
            cur.execute(
                "UPDATE epic_phases SET status='active' WHERE id = ("
                "  SELECT id FROM epic_phases WHERE epic_id=%s "
                "  ORDER BY order_idx LIMIT 1)", (epic_id,))
        _log.info("epics approved epic=%s → executing", epic_id)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("epics approve failed: %s", type(e).__name__)
        return False


def _fetch_epic(epic_id: int) -> Optional[dict]:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT id, status, tenant_id, budget_cents, created_by "
                        "FROM epics WHERE id=%s", (epic_id,))
            return cur.fetchone()
    except Exception as e:  # noqa: BLE001
        _log.debug("epics _fetch_epic skipped: %s", type(e).__name__)
        return None


def _phase_specs(phase_id: int) -> list[dict]:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT id, epic_id, phase_id, status, repo, brief, "
                        "spec_id, pr_urls FROM epic_specs WHERE phase_id=%s "
                        "ORDER BY order_idx", (phase_id,))
            return list(cur.fetchall() or [])
    except Exception as e:  # noqa: BLE001
        _log.debug("epics _phase_specs skipped: %s", type(e).__name__)
        return []


async def advance_epic(epic_id: int, *, orch: Any) -> dict:
    """One step for ONE executing epic: budget-gate → find active phase → refresh
    merges → complete/advance the phase (dispatch planned repo-disjoint up to cap,
    step each in-flight spec). All DB-stated, restart-safe, never raises."""
    out: dict[str, Any] = {"epic": epic_id, "action": "noop"}
    try:
        import db
        epic = _fetch_epic(epic_id)
        if not epic or epic.get("status") != "executing":
            return out
        tenant_id = epic.get("tenant_id") or ""

        # budget ceiling — block the WHOLE epic (fable must-fix)
        if not budget_ok(epic_spent_cents(epic_id), epic.get("budget_cents")):
            with db.get_cursor() as cur:
                cur.execute("UPDATE epics SET status='blocked' WHERE id=%s", (epic_id,))
            await _ping_founder(epic_id, "budget ceiling reached — epic paused. "
                                "Raise SQ_EPICS_BUDGET_CENTS or review the spend.")
            out["action"] = "budget_blocked"
            return out

        with db.get_cursor() as cur:
            cur.execute("SELECT id, order_idx, status FROM epic_phases "
                        "WHERE epic_id=%s ORDER BY order_idx", (epic_id,))
            phases = list(cur.fetchall() or [])
        if epic_done(phases):
            with db.get_cursor() as cur:
                cur.execute("UPDATE epics SET status='complete' WHERE id=%s", (epic_id,))
            await _ping_founder(epic_id, "🎉 all phases complete — epic delivered.")
            out["action"] = "complete"
            return out
        phase = pick_active_phase(phases)
        if not phase:
            return out
        specs = _phase_specs(phase["id"])
        refresh_pr_merges(specs, tenant_id=tenant_id)
        specs = _phase_specs(phase["id"])  # re-read post-merge

        roll = phase_status_from_specs([s.get("status") for s in specs])
        if roll == "complete":
            with db.get_cursor() as cur:
                cur.execute("UPDATE epic_phases SET status='complete' WHERE id=%s",
                            (phase["id"],))
            out["action"] = "phase_complete"
            return out
        if phase.get("status") != "active":
            with db.get_cursor() as cur:
                cur.execute("UPDATE epic_phases SET status='active' WHERE id=%s",
                            (phase["id"],))

        in_flight = sum(1 for s in specs
                        if s.get("status") in ("dispatched", "executing", "pr_open"))
        to_dispatch = select_dispatchable(
            specs, cap=DEFAULT_CONCURRENCY, in_flight=in_flight)
        acted = []
        for s in to_dispatch + [s for s in specs
                                if s.get("status") in ("dispatched",)]:
            r = await advance_epic_spec(
                s, tenant_id=tenant_id, workspace_id="", orch=orch)
            acted.append(r.get("action"))
        out["action"] = "advanced"; out["steps"] = acted
    except Exception as e:  # noqa: BLE001
        _log.warning("epics advance_epic failed: %s", type(e).__name__)
        out["action"] = "error"
    return out


async def epic_tick(*, orch: Any) -> dict:
    """Sweep entry (called by the main-loop sweep like auto-review): advance every
    executing epic one step. Never raises. Returns {epics, actions}."""
    out: dict[str, Any] = {"epics": 0, "actions": []}
    if orch is None:
        return out
    try:
        import db
        with db.get_cursor() as cur:
            # Project (initiative) features run on the durable queue
            # (initiative.tick, initiatives/execution.py) — never here.
            cur.execute("SELECT id FROM epics WHERE status='executing' "
                        "AND initiative_id IS NULL ORDER BY updated_at LIMIT 20")
            ids = [r["id"] for r in (cur.fetchall() or [])]
        out["epics"] = len(ids)
        for eid in ids:
            r = await advance_epic(eid, orch=orch)
            out["actions"].append({"epic": eid, "action": r.get("action")})
    except Exception as e:  # noqa: BLE001
        _log.warning("epics tick failed: %s", type(e).__name__)
    return out


__all__ = ["budget_ok", "select_dispatchable", "phase_status_from_specs",
           "pick_active_phase", "epic_done", "epics_enabled", "advance_epic_spec",
           "advance_epic", "epic_tick", "refresh_pr_merges", "epic_spent_cents",
           "resume_epic", "approve_epic", "DEFAULT_CONCURRENCY"]
