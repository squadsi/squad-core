"""test_projects_timeline — Projects Phase 4 (R5.1–R5.4, R6.1, R8.8):
timeline maths (Squad vs human time adds up, date ranges only with enough
measured specs, one-spec-per-repo waves, "if merges happen within X"),
blockers with who / since, chat rendering (language, plain audience), the
projects-timeline gate on the command / card / NL intent, and the two
open items (kind back to new cancels a running inventory; stale draft
features abandoned on re-plan). Portal API: test_projects_portal.py;
handoff: test_projects_handoff.py."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import flag, store
from initiatives import timeline as tl

T = "tenant_aca"
NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)


def h(n: float) -> datetime:
    return NOW - timedelta(hours=n)


# ── interval maths ───────────────────────────────────────────────────────

def test_union_subtract_and_split_add_up():
    iv = [(h(10), h(8)), (h(9), h(7)), (h(3), h(2))]
    assert tl.union(iv) == [(h(10), h(7)), (h(3), h(2))]
    assert tl.subtract([(h(10), h(0))], [(h(8), h(6))]) == [(h(10), h(8)), (h(6), h(0))]
    t = tl.split_time(start=h(10), end=NOW, squad_iv=[(h(10), h(4))], human_iv=[(h(6), h(1))])
    # Squad builds h10..h4 → that's Squad time even though a person is asked from h6
    assert t["squad_h"] == 6.0 and t["human_h"] == 3.0 and t["idle_h"] == 1.0
    assert abs(t["squad_h"] + t["human_h"] + t["idle_h"] - t["elapsed_h"]) < 0.05


def test_percentile_and_throughput_ready_only_with_enough_specs():
    assert tl.percentile([1, 2, 3, 4], 50) == 2.5 and tl.percentile([], 50) is None
    rows = [{"created_at": h(10 + i), "pr_opened_at": h(9 + i)} for i in range(5)]
    tp = tl.throughput(rows, min_n=8)
    assert tp["n"] == 5 and not tp["ready"] and tp["more_needed"] == 3
    rows += [{"created_at": h(30 + i), "pr_opened_at": h(28 + i), "merged_at": h(20 + i)}
             for i in range(3)]
    tp = tl.throughput(rows, min_n=8)
    assert tp["ready"] and tp["squad_p50_h"] == 1.0 and tp["merge_n"] == 3
    # >30 days = noise, never a sample
    assert tl.throughput([{"created_at": h(1000), "pr_opened_at": h(1)}], min_n=1)["n"] == 0


def _ms(specs, n=1, mid=11, status="active", checkin="confirmed", est=0):
    return {"id": mid, "n": n, "epic_id": 1, "feature_title": "F", "title": f"M{n}",
            "outcome": f"goal {n}", "status": status, "checkin_state": checkin,
            "spec_estimate": est, "specs": specs}


def _es(i, status="planned", repo="api", spec_id=None):
    return {"id": i, "title": f"spec {i}", "status": status, "repo": repo, "spec_id": spec_id,
            "pr_urls": [f"https://github.com/o/r/pull/{i}"] if status == "pr_open" else []}


TP = {"ready": True, "squad_p50_h": 1.0, "squad_p80_h": 2.0, "n": 20, "more_needed": 0}


def test_forecast_waves_one_spec_per_repo_and_merge_window():
    same = [_ms([_es(i) for i in range(1, 5)])]                  # 4 specs, 1 repo → 4 waves
    fc = tl.forecast(same, TP, now=NOW, merge_h=24, parallel=2)
    row = fc["milestones"][0]
    assert row["lanes"] == 1 and row["waves"] == 4
    # 4 × (1 h + 24 h) + 1 gate ("goal done?") × 24 h = 124 h .. 4 × (2 + 24) + 24 = 128 h
    assert row["hours_low"] == 124.0 and row["hours_high"] == 128.0
    two = [_ms([_es(1, repo="api"), _es(2, repo="web"), _es(3, repo="api"), _es(4, repo="web")])]
    assert tl.forecast(two, TP, now=NOW, merge_h=24, parallel=2)["milestones"][0]["waves"] == 2
    # an undetailed later milestone uses its estimate + a check-in gate
    later = same + [_ms([], n=2, mid=12, status="planned", checkin="pending", est=6)]
    fc = tl.forecast(later, TP, now=NOW, merge_h=24, parallel=2, project_repos=1)
    assert fc["milestones"][1]["build_specs"] == 6 and fc["milestones"][1]["human_gates"] == 2
    assert fc["eta_high"] > fc["milestones"][0]["eta_high"]


def test_forecast_never_invents_dates_before_throughput_is_known():
    fc = tl.forecast([_ms([_es(1)])], {"ready": False, "more_needed": 5}, now=NOW, merge_h=24,
                     parallel=2)
    assert fc["ready"] is False and "eta_low" not in fc and fc["more_needed"] == 5
    assert "eta_low" not in fc["milestones"][0]


def _fixture_compute(**kw):
    ini = {"id": "ini_1", "name": "Payments", "status": "executing", "created_at": h(48)}
    ms = [_ms([_es(1, "merged", spec_id="s1"), _es(2, "pr_open", spec_id="s2"),
               _es(3, "executing", repo="web", spec_id="s3"), _es(4)])]
    specs = [{"id": "s1", "created_at": h(40), "started_at": h(40), "pr_opened_at": h(38),
              "merged_at": h(30)},
             {"id": "s2", "created_at": h(20), "started_at": h(20), "pr_opened_at": h(18)},
             {"id": "s3", "created_at": h(2), "started_at": h(2)}]
    decs = [{"id": 7, "decision_type": "plan_approval", "status": "active", "created_at": h(46),
             "decided_at": h(42), "raci_snapshot": {"A": "u_alex"}},
            {"id": 9, "decision_type": "open_question", "source": "question:squad",
             "status": "proposed", "title": "Which currency?", "created_at": h(5),
             "raci_snapshot": {"A": "u_alex"}}]
    return tl.compute(ini, ms, specs, decs, [], kw.pop("tp", TP), now=NOW,
                      names={"u_alex": "Alex", "u_lead": "Lead"}, merge_owner="u_lead",
                      a_owner="u_alex", merge_h=24, parallel=2, **kw)


def test_compute_progress_blockers_and_time_add_up():
    out = _fixture_compute()
    p = out["progress"]
    assert p["milestones_total"] == 1 and p["current"]["specs_done"] == 1
    assert p["current"]["specs_total"] == 4 and p["current"]["open_prs"] == 1
    kinds = [(b["kind"], b["waiting_on"], b.get("who_name")) for b in out["blockers"]]
    assert ("unmerged_pr", "human", "Lead") in kinds
    assert ("question", "human", "Alex") in kinds
    assert ("running_spec", "squad", "Squad") in kinds
    assert out["blockers"][0]["waiting_on"] == "human"          # people first
    pr = next(b for b in out["blockers"] if b["kind"] == "unmerged_pr")
    assert pr["waiting_h"] == 18.0 and pr["since"].startswith("2026-10-25T18:00")
    t = out["time"]
    assert t["elapsed_h"] == 48.0
    assert abs(t["squad_h"] + t["human_h"] + t["idle_h"] - t["elapsed_h"]) <= 0.05 * 48
    # squad = builds of s1, s2, s3 (2 h each, disjoint) = 6 h
    assert t["squad_h"] == 6.0
    # human = plan wait 4 h + review s1 8 h + review s2 18 h (the question sits inside
    # it) minus the 2 h s3 was being built meanwhile = 28 h
    assert t["human_h"] == 28.0
    s1 = next(s for s in out["specs"] if s["spec_id"] == "s1")
    assert s1["squad_h"] == 2.0 and s1["human_h"] == 8.0


def test_budget_stop_is_a_human_blocker():
    out = _fixture_compute(budget=1000, spent=1200)
    b = next(b for b in out["blockers"] if b["kind"] == "budget")
    assert b["waiting_on"] == "human" and b["who_name"] == "Alex"


def test_review_and_kickoff_waits_are_human_time():
    ini = {"id": "ini_r", "name": "P", "status": "inventory_review", "created_at": h(10),
           "updated_at": h(5)}
    runs = [{"status": "done", "started_at": h(9), "finished_at": h(8)}]
    out = tl.compute(ini, [], [], [], runs, TP, now=NOW, names={"u": "Alex"}, a_owner="u")
    assert out["time"]["squad_h"] == 1.0 and out["time"]["human_h"] == 8.0
    assert out["blockers"][0]["kind"] == "review" and out["blockers"][0]["who_name"] == "Alex"


def test_render_languages_and_plain_audience():
    out = _fixture_compute()
    en = tl.render(out, "en", technical=True)
    assert "Timeline — Payments" in en and "Waiting on people" in en
    assert "if merges and approvals happen within 24 h" in en and "pull/2" in en
    assert "P50" in en
    ar = tl.render(out, "ar", technical=False)
    assert "الجدول الزمني" in ar and "مستنيين ناس" in ar
    assert "pull/2" not in ar and "P50" not in ar and "خطوات" in ar
    plain_en = tl.render(out, "en", technical=False)
    assert "a finished change waiting to be accepted" in plain_en and "github" not in plain_en
    early = _fixture_compute(tp={"ready": False, "more_needed": 3})
    assert "after ~3 more finished specs" in tl.render(early, "en")


class _Cur:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchone(self):
        return {"id": 77}

    def fetchall(self):
        return []


# ── flag gate ────────────────────────────────────────────────────────────

@pytest.fixture
def flags(monkeypatch):
    m = {}
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        m.get(key, default) if tenant_id == T else default)
    for k in ("SQ_PROJECTS_OPTIN_USERS",):
        monkeypatch.delenv(k, raising=False)
    return m


def _ctx(user_id="u1"):
    from commands.context import CommandContext
    return CommandContext(tenant_id=T, user_id=user_id, channel="whatsapp",
                          channel_user_id="+100", channel_chat_id="c")


INI = {"id": "ini_1", "tenant_id": T, "name": "Payments", "kind": "continuation",
       "status": "executing", "charter_json": {}}


@pytest.fixture
def cmd_env(flags, monkeypatch):
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "tenant_id": t,
                                                          "role": "owner", "name": "Alex"}
                        if t == T else None)
    monkeypatch.setattr(store, "get", lambda t, iid: dict(INI) if (t, iid) == (T, "ini_1")
                        else None)
    monkeypatch.setattr(tl, "build", lambda t, iid, **k: _fixture_compute())
    from chat import cards
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    return flags


def test_timeline_card_has_blockers_status_and_approve_for_the_a(cmd_env, monkeypatch):
    from chat import repo, ui
    from commands.handlers import project_timeline as PT
    from initiatives import gates
    made = {}
    monkeypatch.setattr(repo, "create_action", lambda **kw: made.update(kw) or "act1")
    monkeypatch.setattr(store, "pending_charter", lambda t, i: None)
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: {
        "id": 5, "decision_type": "plan_approval", "status": "proposed",
        "raci_snapshot": {"A": "u1"}})
    origin = ui.Origin(T, "u1", "slack", "u1", "D1", "en")
    card = PT.timeline_card(origin, INI, {"id": "u1", "role": "owner"}, "text")
    keys = [o["key"] for o in card["options"]]
    assert keys == ["approve", "blockers", "status"] and made["kind"] == "timeline"
    card = PT.timeline_card(origin, INI, {"id": "u2", "role": "owner"}, "text")
    assert [o["key"] for o in card["options"]] == ["blockers", "status"]   # not the A
    assert "timeline" in ui.UI_KINDS


def test_nl_when_will_x_be_done_routes_to_the_timeline():
    from chat import intents
    names = ["Payments refunds", "Billing v2"]
    v = intents.rules("when will payments refunds be done?", names=names, has_context=True)
    assert v.intent == "project_timeline" and v.confidence >= intents.HIGH
    v = intents.rules("متى رح يخلص مشروع الدفع؟", names=names, has_context=True)
    assert v.intent == "project_timeline"
    v = intents.rules("when will the login page be done?", names=names, has_context=True)
    assert not v.is_project
    assert "project_timeline" in intents.READ_ONLY


async def _done(x):
    return x


# ── open items ───────────────────────────────────────────────────────────

def test_kind_back_to_new_cancels_the_running_inventory(monkeypatch):
    from initiatives import gates, inventory
    from initiatives import kind_switch as ksw
    ini = {"id": "ini_1", "tenant_id": T, "kind": "continuation", "status": "inventory",
           "charter_json": {}}
    cur = _Cur()
    cur.fetchone = lambda: dict(ini) if not cur.sql or "FOR UPDATE" in cur.sql[-1][0] \
        else {"id": 90}

    class DB:
        def get_cursor(self):
            return contextlib.nullcontext(cur)
    monkeypatch.setattr(store, "_db", lambda: DB())
    monkeypatch.setattr(ksw, "may_switch", lambda *a: True)
    monkeypatch.setattr(gates, "schedule_plan", lambda *a, **k: {"id": "jp"})
    cancelled = []
    monkeypatch.setattr(inventory, "cancel_for", lambda t, i, reason: cancelled.append(i) or {
        "jobs": ["j1"], "runs": 1})
    out = ksw.switch(tenant_id=T, initiative_id="ini_1", to="new",
                     user={"id": "u1", "role": "owner", "tenant_id": T})
    assert out["status_after"] == "planning" and cancelled == ["ini_1"]
    assert out["inventory_cancelled"] == {"jobs": ["j1"], "runs": 1}


def test_cancel_for_cancels_jobs_and_marks_runs(monkeypatch):
    from initiatives import inventory
    from initiatives import inventory_store as istore
    from job_queue import durable as dq

    class DB:
        def fetch_all(self, sql, params=None):
            assert "payload->>'initiative_id'" in sql and params[1] == T
            return [{"id": "j1"}, {"id": "j2"}]
    monkeypatch.setattr(istore, "_db", lambda: DB())
    monkeypatch.setattr(dq, "cancel", lambda jid, reason: jid == "j1")
    monkeypatch.setattr(istore, "cancel_running", lambda t, i, err: 1)
    assert inventory.cancel_for(T, "ini_1", reason="kind") == {"jobs": ["j1"], "runs": 1}


def test_running_sweep_stops_quietly_when_cancelled(monkeypatch):
    from initiatives import inventory
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    notified = []

    async def notify_ready(*a):
        notified.append(a)
    monkeypatch.setattr(inventory, "notify_ready", notify_ready)
    monkeypatch.setattr(inventory, "_job_cancelled", lambda *a: True)

    def sweep(**kw):
        import time
        for _ in range(100):
            if kw["stop"]():
                raise inventory.Interrupted("drain requested")
            time.sleep(0.1)
        return {"summary": {}}
    monkeypatch.setattr(inventory, "sweep", sweep)

    class Ctx:
        payload = {"tenant_id": T, "initiative_id": "ini_1", "trigger": "auto"}
        stopping = None
    asyncio.run(inventory.run({"id": "j1"}, Ctx()))      # no JobInterrupted, no retry
    assert notified == []


def test_replan_abandons_unstarted_features():
    from initiatives import plan_store
    cur = _Cur()
    cur.fetchall = lambda: [{"id": 3}]
    assert plan_store.abandon_unstarted_epics(cur, T, "ini_1") == [3]
    sql, params = cur.sql[0]
    assert "status = 'abandoned'" in sql and "spec_id IS NOT NULL" in sql and params == (T, "ini_1")
