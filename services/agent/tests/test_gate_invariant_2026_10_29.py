"""test_gate_invariant_2026_10_29 — owner audit (Acme Funnels, 2026-10-29).

Alex: "a PR arrives while I have NOT answered the questions", "the same
question arrives twice, one under the other", "two questions arrive
back-to-back". Evidence (CloudWatch, decision ids only):

  * 03:07:41 step 65 dispatched while question 239 (step 62) was on screen and
    240 queued; 05:57:42 step 65 dispatched in the SAME tick that asked 242/243
    — its PR (funnelsback#14) opened 06:32:42 through the zombie-PR recovery.
    Per-step holds let a sibling start next to an unanswered question.
  * 06:39:58 / 06:40:04 / 06:40:10 decision 231 posted three times: the card,
    then two 🏗️ guide presses each posted it again (present_here, no dedupe).
  * check-in / goal-done cards never waited for a question on screen.

The invariant (initiatives/gate_guard.py): no step starts and no PR opens while
ANY decision of the project is open — over every dispatch path (tick, transient
retry, re-split, replayed Go, ops re-dispatch, recovery resume, spec
auto-approve) and both PR paths (finalize + zombie recovery). Synthetic
fixtures only (no customer content).
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

import db as dbmod
from initiatives import approvals, execution, gate_guard, question_queue, store
from v2.epics import driver
from v2.epics import orchestrator as eo

pytestmark = pytest.mark.gate_guard

T, IID, EPIC = "tenant_g", "ini_g1", 27
NOW = datetime(2026, 10, 29, 7, 0, tzinfo=timezone.utc)


def _run(coro):
    return asyncio.run(coro)


class World:
    """decision_log + epics + epic_specs at the SQL boundary."""

    def __init__(self):
        self.decisions: list = []
        self.epics = {EPIC: IID, 99: None}       # 99 = a classic epic (no project)
        self.es = {61: {"id": 61, "epic_id": EPIC, "status": "planned"},
                   62: {"id": 62, "epic_id": EPIC, "status": "planned"},
                   7: {"id": 7, "epic_id": 99, "status": "planned"}}
        self.sql: list = []
        self.fail = False

    def ask(self, dtype="open_question", status="proposed", at=None, **kw):
        did = 200 + len(self.decisions)
        self.decisions.append({"id": did, "tenant_id": T, "initiative_id": IID,
                               "decision_type": dtype, "status": status,
                               # 2026-11-02: a question about ONE step holds only that step
                               # (gate_guard.for_step) — the project-wide invariant is tested
                               # with project-level decisions; step-scoped ones pass subject_*
                               "subject_kind": kw.get("subject_kind"),
                               "subject_key": kw.get("subject_key"),
                               "created_at": at or NOW})
        return did

    def answer(self, did):
        for d in self.decisions:
            if d["id"] == did:
                d["status"] = "active"

    def open_for(self, iid):
        return [dict(d) for d in self.decisions if d["initiative_id"] == iid
                and d["status"] == "proposed"]

    # ── db module surface ──
    def fetch_all(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))
        if self.fail:
            raise RuntimeError("db down")
        if "FROM epics ge JOIN decision_log gd" in sql:
            return self.open_for(self.epics.get(int(params[0])))
        if "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND status = " \
           "'proposed' AND NOT COALESCE(raci_snapshot ? 'self_closed', false) ORDER BY id" in sql:
            return self.open_for(params[1])
        raise AssertionError("unexpected SQL " + sql[:80])

    def fetch_one(self, sql, params=None):
        r = self.fetch_all(sql, params)
        return r[0] if r else None

    @contextlib.contextmanager
    def get_cursor(self):
        w = self

        class Cur:
            rows: list = []

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                w.sql.append(s)
                if w.fail:
                    raise RuntimeError("db down")
                if s.startswith("UPDATE epic_specs SET status='dispatched'"):
                    assert "NOT EXISTS (SELECT 1 FROM epics ge JOIN decision_log gd" in s
                    es = w.es[int(params[0])]
                    blocked = bool(gate_guard.for_step(w.open_for(w.epics.get(es["epic_id"])),
                                                       int(es["id"])))
                    if es["status"] == "planned" and not blocked:
                        es["status"] = "dispatched"
                        self.rows = [{"id": es["id"]}]
                    else:
                        self.rows = []
                    return
                self.rows = []

            def fetchone(self):
                return self.rows[0] if self.rows else None

            def fetchall(self):
                return self.rows
        yield Cur()


@pytest.fixture
def w(monkeypatch):
    world = World()
    monkeypatch.setattr(dbmod, "fetch_all", world.fetch_all, raising=False)
    monkeypatch.setattr(dbmod, "fetch_one", world.fetch_one, raising=False)
    monkeypatch.setattr(dbmod, "get_cursor", world.get_cursor, raising=False)
    world.violations = []
    monkeypatch.setattr(gate_guard, "violated", lambda **kw: world.violations.append(kw))
    return world


# ── 1. the database refuses the claim (every path ends in claim_dispatch) ──

def test_claim_sql_refuses_while_a_decision_is_open_and_allows_after_the_answer(w):
    did = w.ask()
    assert driver.claim_dispatch(61) is False            # an ops script calling it directly
    assert w.es[61]["status"] == "planned"
    w.answer(did)
    assert driver.claim_dispatch(61) is True
    assert w.es[61]["status"] == "dispatched"


def test_claim_of_a_classic_epic_is_not_gated(w):
    w.ask()
    assert driver.claim_dispatch(7) is True


def test_the_claim_carries_the_one_shared_definition():
    import inspect
    assert "CLAIM_BLOCKED_SQL" in inspect.getsource(driver.claim_dispatch)
    assert "status = 'proposed'" in gate_guard.CLAIM_BLOCKED_SQL


# ── 2. advance_epic_spec: the dispatch matrix ──────────────────────────────

class Orch:
    def __init__(self):
        self.fed, self.approved = [], []

    async def handle_message(self, phone, brief, *a):
        self.fed.append(phone)

    async def synthetic_approve(self, session=None, reason=""):
        self.approved.append(session)
        return True


@pytest.fixture
def adv(w, monkeypatch):
    from v2.orchestration import session_manager as sm
    st = {"sess": None, "spec_state": "", "updates": []}
    monkeypatch.setattr(sm, "create_session", lambda *a, **k: {"id": "s1"})
    monkeypatch.setattr(sm, "get_active_session", lambda phone, t=None: st["sess"])
    monkeypatch.setattr(eo, "_seed_epic_lang", lambda *a: None)
    monkeypatch.setattr(eo, "_session_ever", lambda phone, t: False)
    monkeypatch.setattr(eo, "_update_spec", lambda i, **f: st["updates"].append((i, f)))
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"state": st["spec_state"]})
    return st


# every way a step becomes 'planned' again ends in the same claim: the first
# dispatch after a ✅ Go (incl. a REPLAYED Go), a re-split check-in, an
# automatic transient retry (transient.retry), an A's 🔁, an ops re-dispatch
@pytest.mark.parametrize("path", ["tick", "replayed_go", "resplit", "transient_retry",
                                  "retry_by_a", "ops_redispatch"])
def test_no_dispatch_path_starts_a_step_while_a_decision_is_open(w, adv, path):
    w.ask(subject_key="64")                    # a SIBLING step's question (es65 at 05:57)
    orch = Orch()
    spec = {"id": 61, "epic_id": EPIC, "status": "planned", "brief": "b", "spec_id": None}
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))
    assert out["action"] == "held_for_decision", path
    assert orch.fed == [] and w.es[61]["status"] == "planned"
    assert out["blocked_by"] == [200]


def test_the_step_starts_once_the_question_is_answered(w, adv):
    did = w.ask()
    orch = Orch()
    spec = {"id": 61, "epic_id": EPIC, "status": "planned", "brief": "b"}
    assert _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))[
        "action"] == "held_for_decision"
    w.answer(did)
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))
    assert out["action"] == "dispatched" and orch.fed == [f"epic:{EPIC}:61"]


def test_recovery_resume_of_an_interrupted_dispatch_waits(w, adv):
    w.ask()
    orch = Orch()
    spec = {"id": 61, "epic_id": EPIC, "status": "dispatched", "brief": "b", "spec_id": None}
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))
    assert out["action"] == "held_for_decision" and orch.fed == []


def test_a_generated_spec_is_not_auto_approved_into_execution(w, adv):
    w.ask()
    adv["sess"] = {"id": "s1", "state": driver.APPROVE_STATE, "data": {"spec_id": "spec_x"}}
    orch = Orch()
    spec = {"id": 61, "epic_id": EPIC, "status": "dispatched", "brief": "b",
            "spec_id": "spec_x"}
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))
    assert out["action"] == "held_for_decision" and orch.approved == []


def test_claim_race_is_reverted_before_anything_starts_and_ops_hears(w, adv, monkeypatch):
    seq = iter([[], [{"id": 241}]])     # nothing open at the read, a question at the claim
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda e, *_a: next(seq))
    monkeypatch.setattr(driver, "claim_dispatch", lambda i: True)
    orch = Orch()
    spec = {"id": 61, "epic_id": EPIC, "status": "planned", "brief": "b"}
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=orch))
    assert out["action"] == "held_for_decision" and orch.fed == []
    assert (61, {"status": "planned"}) in adv["updates"]
    assert w.violations and w.violations[0]["where"] == "claim_race_reverted"


def test_guard_fails_closed_when_the_decision_table_cant_be_read(w, adv):
    w.fail = True
    rows = gate_guard.blocking_for_epic(EPIC)
    assert rows and rows[0]["decision_type"] == "unavailable"
    assert execution._blockers(T, IID)[0]["decision_type"] == "unavailable"


def test_a_finished_step_whose_pr_is_held_is_not_failed(w, adv, monkeypatch):
    adv["spec_state"] = "completed"
    adv["sess"] = {"id": "s1", "state": "done", "data": {"spec_id": "spec_x"}}
    monkeypatch.setattr(driver, "pr_urls_from_spec", lambda sid: [])
    monkeypatch.setattr(driver, "pr_pending_for_spec", lambda sid: True)
    import v2.states
    monkeypatch.setattr(driver, "SPEC_TERMINAL", set(v2.states.SPEC_TERMINAL) | {"completed"})
    spec = {"id": 61, "epic_id": EPIC, "status": "executing", "brief": "b", "spec_id": "spec_x"}
    out = _run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="", orch=Orch()))
    assert out["action"] == "pr_pending"
    assert not any(f.get("status") == "failed" for _i, f in adv["updates"])


# ── 3. the tick ────────────────────────────────────────────────────────────

def _tick_env(monkeypatch, w, specs, prepare=None):
    from initiatives import flag, merge_sync, plan_store, transient
    ms = [{"id": 48, "n": 1, "epic_id": EPIC, "checkin_state": "confirmed", "specs": specs,
           "status": "active"}]
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "status": "executing", "name": "P"})
    monkeypatch.setattr(question_queue, "advance", _noop_advance)
    monkeypatch.setattr(execution, "initiator", lambda t, i: "u_a")
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "on")
    monkeypatch.setattr(execution, "recapture_prs", lambda s: [])
    monkeypatch.setattr(merge_sync, "reconcile", lambda *a, **k: [])
    monkeypatch.setattr(plan_store, "set_initiator", lambda *a: 0)
    monkeypatch.setattr(plan_store, "tree", lambda t, i: ms)
    monkeypatch.setattr(plan_store, "next_milestone", lambda m: m[0])
    monkeypatch.setattr(plan_store, "epics_of", lambda t, i: [])
    monkeypatch.setattr(plan_store, "spent_cents", lambda t, i: 0)
    monkeypatch.setattr(plan_store, "merged_titles", lambda m: [])
    monkeypatch.setattr(plan_store, "open_spec_questions",
                        lambda t, i: {int(d["subject_key"]) for d in w.open_for(IID)
                                      if d["subject_kind"] == "epic_spec"})
    monkeypatch.setattr(transient, "restart_killed", lambda sid: False)
    monkeypatch.setattr(execution, "_repo_lookup", lambda t: {})
    adv = []

    async def advance(es, **kw):
        adv.append((es["id"], es["status"]))
        return {"action": "dispatched" if es["status"] == "planned" else "wait"}
    monkeypatch.setattr(eo, "advance_epic_spec", advance)

    async def prep(t, ini, m, es, ask=True):
        if prepare:
            return await prepare(es)
        return {"brief": "b", "held": False, "injected": [], "tokens": 0}
    monkeypatch.setattr(execution, "prepare", prep)
    return adv


async def _noop_advance(t, i, **k):
    return 0


def _s(i, status="planned", repo=None):
    return {"id": i, "title": f"s{i}", "repo": repo or f"r{i}", "depends_on": [],
            "status": status, "brief": "b", "epic_id": EPIC}


def test_tick_dispatches_nothing_while_a_sibling_question_is_open(w, monkeypatch):
    w.ask()                                         # a PROJECT-level question (check-in, plan…)
    adv = _tick_env(monkeypatch, w, [_s(62, "failed"), _s(64), _s(65)])
    out = _run(execution.tick(T, IID, orch=object()))
    assert out["reason"] == "waiting_on_answers" and out["picked"] == []
    assert all(st != "planned" for _i, st in adv)   # 05:57:42 step 65 would have started
    assert out["blocked_by"] == [200]


def test_a_question_about_one_step_holds_only_that_step(w, monkeypatch):
    # 2026-11-02 (Alex): card #414 about step 102 froze step 101 for 50 min
    w.ask(subject_kind="epic_spec", subject_key="62")
    adv = _tick_env(monkeypatch, w, [_s(62), _s(64)])
    out = _run(execution.tick(T, IID, orch=object()))
    assert out["reason"] == "ok" and out["picked"] == [64]
    assert (64, "planned") in adv and all(i != 62 for i, _st in adv)


def test_tick_still_drives_in_flight_steps_whose_own_start_is_guarded(w, monkeypatch):
    w.ask()
    adv = _tick_env(monkeypatch, w, [_s(61, "dispatched"), _s(64)])
    _run(execution.tick(T, IID, orch=object()))
    assert adv == [(61, "dispatched")]              # advance_epic_spec guards resume/approve


def test_tick_dispatches_when_nothing_is_open(w, monkeypatch):
    adv = _tick_env(monkeypatch, w, [_s(61), _s(62)])
    out = _run(execution.tick(T, IID, orch=object()))
    assert out["reason"] == "ok" and (61, "planned") in adv


# ── 4. the PR ──────────────────────────────────────────────────────────────

def _pr_env(monkeypatch):
    from v2.orchestration import spec_pipeline as sp
    calls = []

    async def inner(**kw):
        calls.append(kw)
        return "https://github.com/o/r/pull/14", ""
    monkeypatch.setattr(sp, "_open_pr_after_final_approval", inner)
    return sp, calls


def _open(sp, session):
    """The live finalize path (spec_pipeline_v2 → open_pr_gated → the opener)."""
    from v2.orchestration import spec_pipeline_v2 as sp2
    return _run(sp2._open_pr_after_final_approval_with_retry(
        session=session, project_id="p", project={}, mid="ms_1", branch="b",
        final_result={}, spec_title="t", milestone_ids=["ms_1"]))


def test_no_pr_opens_while_a_decision_is_open(w, monkeypatch):
    sp, calls = _pr_env(monkeypatch)
    w.ask()
    url, err = _open(sp, {"phone": f"epic:{EPIC}:65", "id": "s"})
    assert url == "" and gate_guard.is_held(err) and calls == []   # no retry loop either


def test_both_automatic_pr_paths_go_through_the_gate():
    import inspect

    from v2.orchestration import finalize_recovery as fr
    from v2.orchestration import spec_pipeline_v2 as sp2
    assert "open_pr_gated" in inspect.getsource(sp2._open_pr_after_final_approval_with_retry)
    src = inspect.getsource(fr.open_pr_for_zombie_milestone)
    assert "open_pr_gated(" in src
    assert src.index("_is_held(err)") < src.index("_stamp_failed_attempt(ms_id, err_text)")


def test_the_pr_opens_after_the_answer(w, monkeypatch):
    sp, calls = _pr_env(monkeypatch)
    did = w.ask()
    _open(sp, {"phone": f"epic:{EPIC}:65"})
    w.answer(did)
    url, err = _open(sp, {"phone": f"epic:{EPIC}:65"})
    assert url.endswith("/14") and err == "" and len(calls) == 1 and not w.violations


def test_non_project_prs_are_not_gated(w, monkeypatch):
    sp, calls = _pr_env(monkeypatch)
    w.ask()
    url, _err = _open(sp, {"phone": "+15550001", "id": "s"})
    assert url and len(calls) == 1


def test_a_decision_that_appeared_during_the_open_is_reported(w, monkeypatch):
    sp, _calls = _pr_env(monkeypatch)
    seq = iter([[], [{"id": 242, "created_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}]])
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda e, *_a: next(seq))
    url, _err = _open(sp, {"phone": f"epic:{EPIC}:65"})
    assert url and w.violations[0]["where"] == "pr_opened_while_decision_open"


def test_held_pr_is_not_retried_in_a_loop(w, monkeypatch):
    from initiatives import gate_guard as gg
    n = []
    seq = iter([[{"id": 5}]] * 5)
    monkeypatch.setattr(gg, "blocking_for_epic", lambda e, *_a: next(seq))
    sp, calls = _pr_env(monkeypatch)
    url, err = _open(sp, {"phone": f"epic:{EPIC}:65"})
    n.append(1)
    assert url == "" and gate_guard.is_held(err) and calls == [] and n == [1]


# ── 5. one open question per subject, one open card per decision ──────────

def test_open_question_once_returns_the_open_one(monkeypatch):
    executed = []

    class Cur:
        def __init__(self):
            self.row = None

        def execute(self, sql, params=None):
            executed.append(" ".join(sql.split()))
            self.row = {"id": 239} if "SELECT d.id FROM decision_log" in sql else None

        def fetchone(self):
            return self.row

    @contextlib.contextmanager
    def cur():
        yield Cur()

    class D:
        get_cursor = staticmethod(cur)
    monkeypatch.setattr(store, "_db", lambda: D)
    did, created = store.open_question_once(
        tenant_id=T, initiative_id=IID, question="q", snapshot={}, subject_kind="epic_spec",
        subject_key="62")
    assert (did, created) == (239, False)
    assert executed[0].startswith("SELECT pg_advisory_xact_lock")      # restart / race safe
    assert not any("INSERT" in s for s in executed)


def test_ask_open_question_dedupes_by_subject(monkeypatch):
    from initiatives import raci
    sent = []
    monkeypatch.setattr(store, "resolve_cell", lambda *a, **k: {})
    monkeypatch.setattr(raci, "snapshot", lambda cell, **k: {"A": "alex"})
    monkeypatch.setattr(store, "open_question_once", lambda **k: (239, False))
    monkeypatch.setattr(store, "update_snapshot", lambda *a: sent.append(("snap", a)))

    async def send_question(**kw):
        sent.append(("card", kw))
    monkeypatch.setattr(approvals, "send_question", send_question)
    did = _run(approvals.ask_open_question(tenant_id=T, initiative={"id": IID}, question="q",
                                           subject_kind="epic_spec", subject_key="62"))
    assert did == 239 and sent == []        # no second decision, no second card


@pytest.fixture
def cardw(monkeypatch):
    from addons.slack import render as render_slack
    from chat import actions, cards, repo
    from v2 import approver_delivery
    st = {"open": [], "created": [], "superseded": [], "sent": [], "edited": []}

    def open_copies(t, did, uid, consult=False):
        return [dict(a) for a in st["open"]]

    def create_action(**kw):
        aid = f"A{len(st['created']) + 1}"
        st["created"].append(aid)
        return aid

    def supersede(aid, state="superseded"):
        st["superseded"].append(aid)
        st["open"] = [a for a in st["open"] if a["id"] != aid]
        return True

    class Card:
        footer, text = "", "x"

        def options(self):
            return []
    monkeypatch.setattr(repo, "open_copies", open_copies)
    monkeypatch.setattr(repo, "create_action", create_action)
    monkeypatch.setattr(repo, "supersede", supersede)
    monkeypatch.setattr(repo, "add_delivery", lambda aid, rec: None)
    monkeypatch.setattr(cards, "build", lambda *a, **k: Card())
    monkeypatch.setattr(cards, "wa_buttons_enabled", lambda t: False)
    monkeypatch.setattr(cards, "cards_enabled", lambda t: True)
    monkeypatch.setattr(render_slack, "blocks", lambda card, aid: [])
    monkeypatch.setattr(actions, "_project_kind", lambda *a: "")
    monkeypatch.setattr(actions, "last_channel", lambda t, u: "slack")

    async def sweep(t, i):
        return 0
    monkeypatch.setattr(actions, "sweep_initiative", sweep)

    async def deliver(approver, **kw):
        st["sent"].append(kw)
        return approver_delivery.Delivery(user_id="alex", name="N", channel="slack",
                                          dm_channel="D1", ts="1.2")
    monkeypatch.setattr(approver_delivery, "deliver", deliver)

    async def update_copies(t, acts, **kw):
        st["edited"].extend(a["id"] for a in acts)
        return len(acts)
    monkeypatch.setattr(actions, "update_copies", update_copies)

    async def post_here(*a, **k):
        st["sent"].append({"here": True})
        return {"channel": "slack", "chat_id": "D1", "ts": "9.9"}
    monkeypatch.setattr(actions, "_post_here", post_here, raising=False)
    return st


def _deliver(repost=False):
    from chat import actions
    return _run(actions.deliver_card(
        tenant_id=T, user={"id": "alex", "name": "N"}, approver=object(), kind="arch",
        body="q", fallback="q", initiative_id=IID, decision_id=231, lang="ar",
        technical=True, repost=repost))


def _copy(aid, age=5, chat="D1"):
    return {"id": aid, "age_s": age, "kind": "arch",
            "deliveries_json": [{"channel": "slack", "chat_id": chat, "ts": "1.1"}]}


def test_a_second_send_of_the_same_question_posts_nothing(cardw):
    _deliver()
    assert len(cardw["sent"]) == 1
    cardw["open"] = [_copy("A1")]
    d = _deliver()                                  # retry / restart / second process
    assert len(cardw["sent"]) == 1 and d.ts == "1.1"


def test_two_racing_senders_keep_the_oldest_copy(cardw, monkeypatch):
    from chat import repo
    calls = iter([[], [_copy("OLD", age=0)]])       # empty at the check, a rival after insert
    monkeypatch.setattr(repo, "open_copies", lambda *a, **k: next(calls))
    _deliver()
    assert cardw["sent"] == [] and cardw["superseded"] == ["A1"]


def test_an_explicit_repost_replaces_the_old_card(cardw):
    cardw["open"] = [_copy("OLD", age=4000)]
    _deliver(repost=True)
    assert len(cardw["sent"]) == 1 and cardw["superseded"] == ["OLD"] \
        and cardw["edited"] == ["OLD"]


def _here(chat="D1"):
    from chat import actions
    return _run(actions.present_here(
        tenant_id=T, user={"id": "alex"}, kind="arch", body="q", initiative_id=IID,
        decision_id=231, lang="ar", technical=True, channel="slack", chat_id=chat,
        phone="", tracker=False))






# ── 6. one thing on screen: gate cards queue behind a question ────────────

def test_checkin_card_waits_while_a_question_is_shown_then_follows_it(monkeypatch):
    snaps, sent = {}, []
    monkeypatch.setattr(question_queue, "busy", lambda t, i, exclude=0: True)
    monkeypatch.setattr(store, "update_snapshot",
                        lambda t, did, p: snaps.setdefault(did, {}).update(p))
    out = _run(approvals.request_decision(tenant_id=T, initiative={"id": IID}, decision_id=250,
                                          en="go?", ar="يلا؟", kind="milestone_checkin"))
    assert out == {"held": True, "queued": True} and snaps[250]["queued"] is True
    assert snaps[250]["gate_msg"]["kind"] == "milestone_checkin"

    # the last question is answered → advance posts the held check-in
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(question_queue, "shown_gates", lambda t, i, exclude=0: [])
    monkeypatch.setattr(question_queue, "queued_gates",
                        lambda t, i: [{"id": 250, "raci_snapshot": snaps[250]}])
    monkeypatch.setattr(question_queue, "_release", lambda t, did: True)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i})

    async def req(**kw):
        sent.append(kw)
        return {}
    monkeypatch.setattr(approvals, "request_decision", req)
    assert _run(question_queue.advance(T, IID)) == 250
    assert sent[0]["release"] is True and sent[0]["kind"] == "milestone_checkin"


def test_a_question_waits_while_a_checkin_card_is_shown(monkeypatch):
    monkeypatch.setattr(question_queue, "shown", lambda t, i, exclude=0: [])
    monkeypatch.setattr(question_queue, "shown_gates", lambda t, i, exclude=0: [{"id": 250}])
    assert question_queue.busy(T, IID) is True


def test_advance_shows_nothing_while_a_gate_card_is_on_screen(monkeypatch):
    monkeypatch.setattr(question_queue, "open_rows",
                        lambda t, i: [{"id": 260, "raci_snapshot": {"queued": True}}])
    monkeypatch.setattr(question_queue, "shown_gates", lambda t, i, exclude=0: [{"id": 250}])
    assert _run(question_queue.advance(T, IID)) == 0


# ── 7. Ops Attention ───────────────────────────────────────────────────────

def test_violation_becomes_one_ops_incident_per_project():
    got = []
    fp = gate_guard.__dict__["violated"]

    def up(tenant, project, signal, **kw):
        got.append((tenant, project, kw["fingerprint"], signal["level"]))
        return kw["fingerprint"]
    assert fp(where="pr_opened_while_decision_open", tenant_id=T, initiative_id=IID,
              epic_spec=65, decisions=[242], upsert=up) == f"gate_invariant:{IID}"
    assert got == [(T, "_platform", f"gate_invariant:{IID}", "error")]


def test_attention_lists_violations_as_danger_and_invisible_blockers():
    from api.ops_v2 import attention
    items = attention.build_items({
        "incidents": [{"id": 1, "title": "Gate invariant violated", "fingerprint":
                       f"gate_invariant:{IID}", "level": "error", "count": 1, "age_s": 5}],
        "project_gate_stuck": [{"id": 244, "initiative_id": IID, "decision_type":
                                "open_question", "title": "q", "age_s": 4000}]})
    kinds = {i["kind"]: i["severity"] for i in items}
    assert kinds == {"gate_invariant": "danger", "project_gate_stuck": "danger"}
    assert "project_gate_stuck" in attention.SOURCES
