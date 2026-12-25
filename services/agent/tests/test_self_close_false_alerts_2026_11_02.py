"""2026-11-02 (owner, 15:00): Squad closes ITS OWN false-alarm card by itself when its
re-check of the SAME check passes (card #421: bounds violation → re-check PASS) — never a
real owner decision. initiatives/self_close.py. No migration (rollback-safe): the decision
row stays 'proposed', the close lives in raci_snapshot.self_closed + audit_log.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from chat import card_layout as cl
from initiatives import self_close as sc
from initiatives import step_bounds as sb

T = "tenant_7a7d587bffbc9085"          # internal tenant only
STEP = "Expose the ordered step sequence in the existing funnel read endpoint in Backend V1"
EXT = {"id": 9, "title": STEP, "brief": "Expose the ordered step sequence in the existing funnel "
       "read endpoint. Return steps ordered by position.", "repo": "funnelsback"}
PR = "https://github.com/o/funnelsback/pull/72"


def _bounds_dec(**kw):
    d = {"id": 421, "status": "proposed", "decision_type": "open_question",
         "source": "question:squad", "subject_kind": "epic_spec", "subject_key": "9",
         "initiative_id": "ini_x", "decided_by": None, "decided_at": None,
         "title": "Step not done",
         "raci_snapshot": {"A": "usr_a", "bounds_hold": {
             "violations": [{"check": "missing", "en": "its PR adds no endpoint", "ar": "x"}],
             "prs": [PR]}}}
    d.update(kw)
    return d


# ── who may be closed: the guard ─────────────────────────────────────────

def test_qualifies_squad_check_alerts():
    assert sc.qualifies(_bounds_dec()) == ("step_bounds", "")
    c = _bounds_dec(raci_snapshot={"constraint_hold": {"violations": [{"id": 3}], "prs": [PR]}})
    assert sc.qualifies(c) == ("constraints", "")
    p = _bounds_dec(raci_snapshot={"reuse": {"noun": "funnel", "epic_spec": 9, "reason": "x"},
                                   "q": {"v": 1}})
    assert sc.qualifies(p) == ("precheck", "")


@pytest.mark.parametrize("patch", [
    {"decision_type": "milestone_done", "source": "gate:done",
     "raci_snapshot": {"hygiene": {"dead": 158}}},                     # goal done? (+ hygiene)
    {"decision_type": "plan_approval", "source": "plan"},              # plan approval
    {"decision_type": "charter_approval", "source": "charter"},        # brief / charter
    {"decision_type": "milestone_checkin", "source": "checkin"},       # check-in
    {"raci_snapshot": {"planner_park": {"key": "k"}}},                 # clarification question
    {"raci_snapshot": {"infra_retry": {"kind": "x", "attempts": 3}}},  # retry choice
    {"raci_snapshot": {"dependants_hold": {"how": "skipped", "held": [3]}}},  # skip choice
    {"raci_snapshot": {"bounds_hold": {"violations": [], "prs": []},
                       "dependants_hold": {"held": [1]}}},             # mixed with a choice
    {"source": "question:user_5a446d973911b80c"},                      # not raised by Squad
    {"subject_kind": "architecture", "subject_key": "arch:db"},        # not a step alert
    {"status": "active", "decided_by": "user_5a446d973911b80c"},       # owner already answered
    {"decided_by": "user_5a446d973911b80c"},
    {"raci_snapshot": {"bounds_hold": {"violations": [], "finalize_sid": "s1"}}},  # held PR
    {"raci_snapshot": {"reuse": {"noun": "funnel", "stage": "plan"}}},  # plan-stage choice
    {"raci_snapshot": {"bounds_hold": {"violations": []},
                       "constraint_hold": {"violations": []}}},        # two alerts
    {"raci_snapshot": {"bounds_hold": {"violations": []},
                       "self_closed": {"reason": "recheck_passed"}}},  # already closed
    {"raci_snapshot": {"A": "usr_a"}},                                 # a plain question
])
def test_never_an_owner_decision(patch):
    check, why = sc.qualifies(_bounds_dec(**patch))
    assert check == "" and why


def test_never_after_owner_pressed_a_button():
    assert sc.qualifies(_bounds_dec(), [{"state": "open"}])[0] == "step_bounds"
    check, why = sc.qualifies(_bounds_dec(), [{"state": "used"}])
    assert check == "" and "pressed" in why


def test_no_migration_rollback_safe():
    """No new alembic revision (a rollback's 'alembic upgrade head' would fail on an
    unknown one) and the close never changes decision_log.status (sq_decision_guard
    fires only on UPDATE OF status)."""
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    # 2026-11-08 deploy 3 added 110 (session thread isolation: index swap only — a code
    # rollback past it runs 'alembic downgrade 109' first, which restores 088's index).
    # 2026-11-09 retire-static-admin-token added 111 (new admin_service_tokens table only —
    # a code rollback past it runs 'alembic downgrade 110' first, which drops that table).
    # 2026-11-11 docshaiku added 112 (model_pricing UPDATEs only — a code rollback past it
    # runs 'alembic downgrade 111' first, which restores the previous 7 rows exactly).
    assert max(int(p.name.split("_")[0]) for p in versions.glob("[0-9]*_*.py")) == 116  # squad-core: 116_session_cost_micros_running (one nullable ADD COLUMN; downgrade drops it), 113_squad_core_defaults, 114_provider_neutral_stage_defaults (stage-row DELETE only; downgrade is a no-op), 115_embedding_dim_from_config (vector column sizes from config; downgrade is a no-op)
    head = sc._CLOSE_SQL.split(" WHERE ")[0]
    assert "status" not in head and "decided_by =" not in head
    assert "status = 'proposed' AND decided_by IS NULL" in sc._CLOSE_SQL


def test_open_reads_skip_self_closed():
    from initiatives import gate_guard
    for q in (gate_guard.CLAIM_BLOCKED_SQL, gate_guard._SQL_OPEN_EPIC, gate_guard._SQL_OPEN):
        assert "raci_snapshot ? 'self_closed'" in q
    closed = _bounds_dec(raci_snapshot={"bounds_hold": {}, "self_closed": {"at": "z",
                                                                           "reason": "recheck_passed"}})
    assert sc.is_open(_bounds_dec()) and not sc.is_open(closed) and not sc.is_open(None)
    rows = sc.as_seen([dict(closed, decided_at=None, decided_by=None), _bounds_dec()])
    assert rows[0]["status"] == "superseded" and rows[0]["decided_by"] == sc.CLOSED_BY
    assert rows[1]["status"] == "proposed"
    from chat import actions
    assert actions._self_closed(closed) and not actions._self_closed(_bounds_dec())


def test_escalation_treats_self_closed_as_decided():
    from initiatives import escalation
    assert escalation._sc_open(_bounds_dec())
    assert not escalation._sc_open(_bounds_dec(raci_snapshot={"self_closed": {"at": "x"}}))


def test_closed_card_layout_ar_en():
    ev = {"prs": [PR], "files": ["V1/ACA.API/Features/Funnels/Handlers/GetFunnelHandler.cs"]}
    body, why = sc.closed_card("step_bounds", ev, lang="ar", project="Funnels", goal=3, step=STEP)
    p = cl.strip_bidi(body)
    assert p.startswith("✅ سكّرتها لحالي — التنبيه كان غلط")
    assert "Funnels · الهدف 3" in p
    assert "funnelsback#72" in why and "GetFunnelHandler.cs" in why and "\n" not in why
    body_en, why_en = sc.closed_card("step_bounds", ev, lang="en", project="Funnels", goal=3,
                                     step=STEP)
    assert body_en.startswith("✅ Closed it myself — the alert was wrong")
    assert why_en.startswith("I re-ran the same bounds check")
    assert "UI" in sc.why_line("precheck", {"ui_only": True}, "en")
    assert "#421" in sc.thread_line(421, STEP, "ar") and "\n" not in sc.thread_line(421, STEP, "en")


def test_due_cadence():
    now = datetime.now(timezone.utc)
    fresh = {"created_at": now - timedelta(minutes=2), "raci_snapshot": {}}
    old = {"created_at": now - timedelta(minutes=20), "raci_snapshot": {}}
    stamped = {"raci_snapshot": {"self_check": {"at": (now - timedelta(minutes=5)).isoformat()}}}
    assert not sc._due(fresh, now, 1800) and sc._due(old, now, 1800)
    assert not sc._due(stamped, now, 1800) and sc._due(stamped, now, 120)


def test_cron_registered():
    from job_queue import brain_sweeps
    seen = []
    brain_sweeps.crons(lambda fn, **kw: seen.append(getattr(fn, "__name__", str(fn))) or fn)
    assert len(seen) >= 5


# ── the flow ─────────────────────────────────────────────────────────────

class _World:
    def __init__(self, monkeypatch, dec, es, diff, *, flag="on"):
        from chat import actions, repo
        from initiatives import (
            constraints,
            escalation,
            merge_sync,
            plan_store,
            question_queue,
            step_watch,
            store,
        )
        from security import audit
        self.dec, self.es = dec, es
        self.sql, self.snaps, self.events, self.audits = [], [], [], []
        self.copies, self.notices, self.kicks, self.closed_sql = [], [], [], []
        acts = [{"id": "a1", "state": "open", "subject_json": {"lang": "ar", "body": "⛔ x"},
                 "deliveries_json": []},
                {"id": "a2", "state": "open", "subject_json": {"lang": "en", "body": "⛔ x"},
                 "deliveries_json": []}]
        w = self

        class _DB:
            def execute(self, q, p=()):
                w.sql.append((q, p))
                return 1

            def fetch_all(self, *_a, **_k):
                return []

            def fetch_one(self, q, p=()):
                w.closed_sql.append((q, p))
                return {"id": dec["id"], "initiative_id": "ini_x"}
        from flags import service
        monkeypatch.setattr(service, "get", lambda *a, **k: "")
        monkeypatch.setattr(store, "get_decision", lambda t, d: dec)
        monkeypatch.setattr(store, "update_snapshot", lambda t, d, p: self.snaps.append(p))
        monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "name": "Funnels"})
        monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: es)
        monkeypatch.setattr(plan_store, "tree", lambda t, i: [{"id": 7, "n": 3, "specs": [es]}])
        monkeypatch.setattr(plan_store, "event", lambda e, k, d: self.events.append((k, d)))
        monkeypatch.setattr(sb, "_db", lambda: _DB())
        monkeypatch.setattr(sc, "_db", lambda: _DB())
        monkeypatch.setattr(sb, "_events", lambda *a, **k: [])
        monkeypatch.setattr(constraints, "_repo_of_pr", lambda t, u, r: "funnelsback")
        monkeypatch.setattr(repo, "for_decision", lambda t, d: acts)
        monkeypatch.setattr(repo, "supersede", lambda a, state="superseded": True)
        monkeypatch.setattr(repo, "get_action", lambda a: next(x for x in acts if x["id"] == a))
        monkeypatch.setattr(repo, "_exec", lambda q, p=(), fetch=None: self.sql.append((q, p)))
        monkeypatch.setattr(audit, "record", lambda action, **kw: self.audits.append(
            (action, kw)) or 77)

        async def _upd(t, fresh, outcome=None, **k):
            self.copies += [(a["subject_json"]["lang"], a["subject_json"]["body"], outcome(a))
                            for a in fresh]
            return len(fresh)
        monkeypatch.setattr(actions, "update_copies", _upd)

        async def _notice(t, ini, en, ar):
            self.notices.append((en, ar))
            return 1
        monkeypatch.setattr(step_watch, "notice", _notice)

        async def _adv(*a, **k):
            return 0
        monkeypatch.setattr(question_queue, "advance", _adv)
        monkeypatch.setattr(merge_sync, "kick", lambda t, i, why: self.kicks.append(why))
        monkeypatch.setattr(escalation, "cancel_for_decision", lambda *a, **k: [])
        self.fetch = lambda u: diff


def _es():
    return {**EXT, "epic_id": 1, "phase_id": 7, "status": "blocked", "initiative_id": "ini_x",
            "pr_urls": [PR], "brief": EXT["brief"] + "\n\nFIX REQUIRED — the previous attempt …"}


HANDLER = [{"filename": "V1/ACA.API/Features/Funnels/Handlers/GetFunnelHandler.cs",
            "status": "modified", "patch": "+  return Ok(f.OrderBy(s => s.Order));"}]


@pytest.mark.asyncio
async def test_bounds_recheck_pass_closes_itself(monkeypatch):
    w = _World(monkeypatch, _bounds_dec(), _es(), HANDLER)
    out = await sc.recheck_and_close(T, 421, fetch=w.fetch)
    assert out["verdict"] == "pass" and out["closed"] and out["audit_id"] == 77
    # recorded: actor=system, reason=recheck_passed, evidence (the PR) — status untouched
    q, p = w.closed_sql[-1]
    assert q == sc._CLOSE_SQL
    import json
    payload = json.loads(p[0])
    assert payload["actor"] == "system" and payload["reason"] == "recheck_passed"
    assert payload["check"] == "step_bounds" and payload["evidence"]["prs"] == [PR]
    assert not any("UPDATE decision_log SET status" in s for s, _ in w.sql)
    act, kw = w.audits[-1]
    assert act == "decision.self_closed" and kw["actor"] == "system"
    assert kw["details"]["reason"] == "recheck_passed" and kw["target"] == "421"
    assert w.snaps[-1]["self_closed"]["audit_id"] == 77
    # the step goes on as after ✅ continue: blocked → pr_open, FIX block removed, tick kicked
    assert any("status = 'pr_open'" in s and "FIX REQUIRED" not in prm[0] for s, prm in w.sql)
    assert w.kicks == ["selfclose:421"]
    # every copy edited in place, AR + EN, + ONE line in the thread
    ar = next(c for c in w.copies if c[0] == "ar")
    en = next(c for c in w.copies if c[0] == "en")
    assert cl.strip_bidi(ar[1]).startswith("✅ سكّرتها لحالي — التنبيه كان غلط") and ar[2]
    assert en[1].startswith("✅ Closed it myself — the alert was wrong") and en[2]
    assert len(w.notices) == 1 and "#421" in w.notices[0][1]


@pytest.mark.asyncio
async def test_bounds_recheck_fail_stays_open(monkeypatch):
    ui = [{"filename": "src/app/funnel/steps.component.ts", "status": "modified", "patch": "+x"}]
    w = _World(monkeypatch, _bounds_dec(), _es(), ui)
    out = await sc.recheck_and_close(T, 421, fetch=w.fetch)
    assert out["verdict"] == "fail" and not out.get("closed")
    assert not w.closed_sql and not w.copies and not w.notices and not w.audits


@pytest.mark.asyncio
async def test_unverified_github_down_stays_open(monkeypatch):
    w = _World(monkeypatch, _bounds_dec(), _es(), None)
    out = await sc.recheck_and_close(T, 421, fetch=lambda u: None)
    assert out["verdict"] in ("unverified", "fail") and not out.get("closed")
    assert not w.closed_sql


@pytest.mark.asyncio
async def test_owner_decision_never_rechecked(monkeypatch):
    dec = _bounds_dec(decision_type="milestone_done", source="gate:done")
    w = _World(monkeypatch, dec, _es(), HANDLER)
    out = await sc.recheck_and_close(T, 421, fetch=w.fetch)
    assert out["verdict"] == "skipped" and not w.closed_sql and not w.snaps and not w.events


@pytest.mark.asyncio
async def test_race_owner_answered_first(monkeypatch):
    w = _World(monkeypatch, _bounds_dec(), _es(), HANDLER)
    monkeypatch.setattr(sc, "_db", lambda: type("D", (), {"fetch_one": lambda s, q, p=(): None,
                                                         "execute": lambda s, q, p=(): 1})())
    out = await sc.recheck_and_close(T, 421, fetch=w.fetch)
    assert out["verdict"] == "pass" and out["closed"] is False
    assert not w.copies and not w.notices and not w.audits


@pytest.mark.asyncio
async def test_precheck_ui_only_closes(monkeypatch):
    dec = _bounds_dec(raci_snapshot={"reuse": {"noun": "funnel", "epic_spec": 9,
                                               "reason": "new table"}, "q": {"v": 1}})
    es = {**_es(), "status": "planned", "pr_urls": []}
    w = _World(monkeypatch, dec, es, [])
    monkeypatch.setattr(sb, "recorded_bounds", lambda steps: {9: {"kinds": ["ui"]}})
    monkeypatch.setattr(sb, "ui_only", lambda es, b: True)
    out = await sc.recheck_and_close(T, 421)
    assert out["verdict"] == "pass" and out["closed"] and out["check"] == "precheck"
    import json
    assert json.loads(w.closed_sql[-1][1][0])["evidence"]["ui_only"] is True


@pytest.mark.asyncio
async def test_constraints_recheck_pass_closes(monkeypatch):
    from initiatives import constraints
    dec = _bounds_dec(raci_snapshot={"constraint_hold": {"violations": [{"id": 3, "label": "x"}],
                                                         "prs": [PR]}})
    w = _World(monkeypatch, dec, _es(), HANDLER)
    monkeypatch.setattr(constraints, "check_step", lambda t, i, es, fetch=None: {
        "checked": True, "violations": [], "unverified": []})
    out = await sc.recheck_and_close(T, 421, fetch=w.fetch)
    assert out["verdict"] == "pass" and out["closed"]
    assert any(k == constraints.EVENT and d["violations"] == [] for k, d in w.events)
    assert any("status = 'pr_open'" in s for s, _ in w.sql)


@pytest.mark.asyncio
async def test_sweep_only_due_and_enabled(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = [{"id": 1, "tenant_id": T, "created_at": now - timedelta(hours=1), "raci_snapshot": {}},
            {"id": 2, "tenant_id": T, "created_at": now - timedelta(minutes=1),
             "raci_snapshot": {}}]
    monkeypatch.setattr(sc, "_db", lambda: type("D", (), {"fetch_all": lambda s, q, p=(): rows})())
    monkeypatch.setattr(sc, "enabled", lambda t="": True)
    seen = []

    async def _rc(t, did, **k):
        seen.append(did)
        return {"decision_id": did, "verdict": "fail"}
    monkeypatch.setattr(sc, "recheck_and_close", _rc)
    out = await sc.sweep()
    assert seen == [1] and out["checked"] == 1 and out["closed"] == 0
    seen.clear()
    await sc.sweep(force=True)
    assert seen == [1, 2]
