"""Success gate (2026-10-29) — no ✅ / 'completed' without build + CI evidence.

Incident: spec_07cc82d842044b68 (Example-Academy/v1API#389 + newpanel#78) was set
'completed', PR body "✅ Ready for review", Slack ✅ — while the tenant build check
was OFF, GitHub CI 'Run Tests' was red, red→green was inconclusive (old & new
'pass' on code that doesn't compile), acceptance 1/6 verified + 5 unverifiable
scored 100% → admit, Jev false_completion was flagged 8x, a failed repair kept
the 'prior success', the planner ran 4 milestones without a structured plan, the
zombie-PR sweep opened #389 mid-spec and the spec cost rollup read 18c (~$9 real).
"""
from __future__ import annotations

import asyncio
import json
import os

os.environ.setdefault("DATABASE_URL", "postgresql://probe:***@127.0.0.1:1/probe")
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2.orchestration import success_gate as sg  # noqa: E402

pytestmark = pytest.mark.unit

PR389 = "https://github.com/Example-Academy/v1API/pull/389"
PR78 = "https://github.com/Example-Academy/newpanel/pull/78"

# The real check-runs on #389's head (2026-10-29 09:51): Run Tests failed; our own
# squadcode/contract-compliance context must not count either way.
RUNS_389 = [
    {"name": "Run Tests", "status": "completed", "conclusion": "failure"},
    {"name": "squadcode/contract-compliance", "status": "completed", "conclusion": "success"},
]


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.delenv("SQ_SUCCESS_GATE_CI_WAIT_S", raising=False)
    monkeypatch.delenv("SQ_SUCCESS_GATE_NO_CI_GRACE_S", raising=False)
    # 2026-11-09 gate-thread-anchor (default on): late sends go through the request's
    # session; these watcher tests own a request session with an anchor in chat C1.
    from v2.orchestration import gate_send_policy as _gsp
    monkeypatch.setattr(_gsp, "session_of_spec", lambda spec: {
        "id": "sess_x", "phone": "u1", "channel": "slack", "chat_id": "C1",
        "data": {"anchor": {"channel": "slack", "chat_id": "C1", "root": "1.1", "msg_id": "1.1"}}})


def _ci(state, failing=()):
    return {"state": state, "failing": list(failing), "pending": [], "passed": [],
            "pr_state": "open", "merged": False}


# ── classify_ci ──────────────────────────────────────────────────────────
def test_classify_ci_red_ignores_own_context():
    c = sg.classify_ci(RUNS_389, [])
    assert c["state"] == "red" and c["failing"] == ["Run Tests"]


def test_classify_ci_own_context_alone_is_not_evidence():
    c = sg.classify_ci([{"name": "squadcode/contract-compliance", "status": "completed",
                         "conclusion": "success"}],
                       [{"context": "squadcode/contract-compliance", "state": "success"}])
    assert c["state"] == "none"


def test_classify_ci_pending_and_green_and_status_failure():
    assert sg.classify_ci([{"name": "build", "status": "in_progress"}], [])["state"] == "pending"
    assert sg.classify_ci([{"name": "build", "status": "completed", "conclusion": "success"}],
                          [])["state"] == "green"
    assert sg.classify_ci([], [{"context": "ci/jenkins", "state": "error"}])["state"] == "red"


# ── evaluate (the single decision) ───────────────────────────────────────
def test_incident_replay_389_is_not_success():
    prs = [{"url": PR389, "project_id": "p_api"}, {"url": PR78, "project_id": "p_panel"}]
    v = sg.evaluate(prs=prs, builds={"p_api": {"verdict": "toggle_off"},
                                     "p_panel": {"verdict": "toggle_off"}},
                    ci={PR389: sg.classify_ci(RUNS_389, []), PR78: _ci("none")},
                    blockers=[{"kind": sg.JEV_FALSE_COMPLETION}], started_at=0, now=3600,
                    redgreen={"3": {"old_passed": True, "new_passed": True}})
    assert v["status"] == sg.CI_RED and v["positive"] is False
    assert v["failing"][0]["checks"] == ["Run Tests"]
    kinds = {b["kind"] for b in v["blockers"]}
    assert sg.REDGREEN_NOT_BUILT in kinds and sg.JEV_FALSE_COMPLETION in kinds


def test_build_off_and_no_ci_is_unverified_not_success():
    prs = [{"url": PR78, "project_id": "p"}]
    early = sg.evaluate(prs=prs, builds={"p": {"verdict": "toggle_off"}}, ci={PR78: _ci("none")},
                        blockers=[], started_at=0, now=10)
    assert early["status"] == sg.AWAITING_CI and not early["positive"]
    late = sg.evaluate(prs=prs, builds={"p": {"verdict": "toggle_off"}}, ci={PR78: _ci("none")},
                       blockers=[], started_at=0, now=sg.no_ci_grace_s() + 1)
    assert late["status"] == sg.NO_CI and not late["positive"]


def test_pending_ci_waits_then_times_out_bounded():
    prs = [{"url": PR389, "project_id": "p"}]
    v = sg.evaluate(prs=prs, builds={}, ci={PR389: _ci("pending")}, blockers=[],
                    started_at=0, now=60)
    assert v["status"] == sg.AWAITING_CI
    v = sg.evaluate(prs=prs, builds={}, ci={PR389: _ci("pending")}, blockers=[],
                    started_at=0, now=sg.ci_wait_s() + 1)
    assert v["status"] == sg.NO_CI and not v["positive"]


def test_sandbox_green_or_ci_green_is_positive():
    prs = [{"url": PR389, "project_id": "p"}]
    v = sg.evaluate(prs=prs, builds={"p": {"verdict": "green"}}, ci={PR389: _ci("pending")},
                    blockers=[], started_at=0, now=5)
    assert v["status"] == sg.VERIFIED and v["positive"]
    v = sg.evaluate(prs=prs, builds={}, ci={PR389: _ci("green")}, blockers=[],
                    started_at=0, now=5)
    assert v["positive"]


def test_sandbox_red_is_red_even_without_ci():
    v = sg.evaluate(prs=[{"url": PR389, "project_id": "p"}], builds={"p": {"verdict": "red"}},
                    ci={PR389: _ci("none")}, blockers=[], started_at=0, now=5)
    assert v["status"] == sg.CI_RED and not v["positive"]


def test_every_pr_needs_evidence():
    prs = [{"url": PR389, "project_id": "a"}, {"url": PR78, "project_id": "b"}]
    v = sg.evaluate(prs=prs, builds={"a": {"verdict": "green"}},
                    ci={PR389: _ci("green"), PR78: _ci("pending")}, blockers=[],
                    started_at=0, now=5)
    assert v["status"] == sg.AWAITING_CI and not v["positive"]


@pytest.mark.parametrize("kind", [sg.JEV_FALSE_COMPLETION, sg.REPAIR_FAILED,
                                  sg.PLAN_STRICT_EXHAUSTED])
def test_hard_blockers_force_non_success_even_with_green_ci(kind):
    v = sg.evaluate(prs=[{"url": PR389, "project_id": "p"}], builds={"p": {"verdict": "green"}},
                    ci={PR389: _ci("green")}, blockers=[{"kind": kind}], started_at=0, now=5)
    assert v["status"] == sg.BLOCKED and v["positive"] is False


def test_no_pr_is_never_positive():
    v = sg.evaluate(prs=[], builds={}, ci={}, blockers=[], started_at=0, now=5)
    assert not v["positive"]


# ── state + chokepoint ───────────────────────────────────────────────────
def test_final_state_downgrades_only_clean_completed():
    bad = {"status": sg.NO_CI, "positive": False}
    assert sg.final_state("completed", bad) == "completed_unverified"
    assert sg.final_state("partial_success", bad) == "partial_success"
    assert sg.final_state("completed", {"status": sg.VERIFIED, "positive": True}) == "completed"


def test_completed_write_requires_positive_gate_record():
    assert sg.allowed_completed_write({"id": "spec_x", "analysis": {}}) == "completed_unverified"
    assert sg.allowed_completed_write(
        {"analysis": {"success_gate": {"status": "awaiting_ci", "positive": False}}}
    ) == "completed_unverified"
    assert sg.allowed_completed_write(
        {"analysis": {"success_gate": {"status": "verified", "positive": True}}}) == "completed"
    # the same write carries the positive record (the CI-green upgrade)
    assert sg.allowed_completed_write(
        {"analysis": {}}, {"success_gate": {"positive": True}}) == "completed"


class _Cur:
    def __init__(self, log, row):
        self.log, self.row, self.rowcount = log, row, 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchone(self):
        return self.row


def test_update_spec_chokepoint_rewrites_completed(monkeypatch):
    from v2 import spec as spec_mod
    from v2 import write_guards as wg
    log = []
    prev = {"id": "spec_x", "state": "executing", "analysis": {}}
    monkeypatch.setattr(spec_mod, "get_spec", lambda sid: dict(prev))
    monkeypatch.setattr(spec_mod, "list_milestones_for_spec", lambda sid: [])
    monkeypatch.setattr(wg, "guard_spec_completion", lambda *a, **k: None)
    monkeypatch.setattr(spec_mod.db, "get_cursor",
                        lambda *a, **k: _Cur(log, {"id": "spec_x", "state": "x"}))
    monkeypatch.setattr(spec_mod._tr, "audit_update_state", lambda *a, **k: None)
    spec_mod.update_spec("spec_x", state="completed")
    sql, params = log[0]
    assert "UPDATE specs SET state = %s" in sql
    assert params[0] == "completed_unverified"


# ── customer surfaces ────────────────────────────────────────────────────
def test_customer_messages_never_show_a_check_mark():
    for st in (sg.CI_RED, sg.AWAITING_CI, sg.NO_CI, sg.BLOCKED, sg.RED_AFTER_POSITIVE):
        v = {"status": st, "prs": [{"url": PR389}], "failing": [{"url": PR389,
             "checks": ["Run Tests"]}], "blockers": [{"kind": sg.REPAIR_FAILED}]}
        for lang in ("ar", "en"):
            msg = sg.customer_message(v, lang)
            assert msg and "✅" not in msg
    ar = sg.customer_message({"status": sg.NO_CI, "prs": [{"url": PR78}]}, "ar")
    assert "لم يُتحقَّق من البناء" in ar
    red = sg.customer_message({"status": sg.CI_RED, "failing": [
        {"url": PR389, "checks": ["Run Tests"]}]}, "en")
    assert "Run Tests" in red and PR389 in red


def test_status_reaction_maps_gate_cards():
    from v2 import request_status as rs
    assert rs.classify(sg.customer_message({"status": sg.NO_CI}, "ar"))[0] == rs.ATTENTION
    assert rs.classify(sg.customer_message(
        {"status": sg.CI_RED, "failing": []}, "en"))[0] == rs.ATTENTION
    assert rs.classify(sg.verified_message({"prs": [{"url": PR389}]}, "ar"))[0] == rs.DONE


def test_final_summary_never_says_done_without_gate():
    from v2.orchestration.spec_pipeline import _format_final_summary
    rows = [{"ok": True, "pr_url": PR389, "project_name": "v1API", "milestone_id": "m1"}]
    msg = _format_final_summary(rows, build_gate={"status": sg.CI_RED, "positive": False})
    assert "✅ Done" not in msg and "⚠️ Applied — but not yet verified" in msg
    ok = _format_final_summary(rows, build_gate=None)
    assert "✅ Done" in ok


def test_pr_body_header_needs_build_evidence():
    from pr_lifecycle.pr import render_pr_body
    first = render_pr_body(spec_title="t", spec_id="spec_x", final=True).splitlines()[0]
    assert "✅" not in first and "not verified" in first
    assert "✅ Ready for review" in render_pr_body(spec_title="t", spec_id="s", final=True,
                                                   build_verified=True)


def test_rewrite_pr_header_flips_status_line():
    body = "> **🔎 Ready for review — ⚠️ build not verified yet** · opened by SquadCode\nrest"
    assert sg.rewrite_pr_header(body, True).startswith("> **✅ Ready for review — CI passed**")
    assert "NOT ready" in sg.rewrite_pr_header(body, False)


# ── blockers persistence ─────────────────────────────────────────────────
def test_blockers_recorded_per_key_and_cleared():
    store = {}

    def _upd(sid, **kw):
        store.update(kw.get("analysis") or {})
    assert sg.record_blocker("spec_x", sg.REPAIR_FAILED, "todo_1", "x", update_spec=_upd)
    assert sg.record_blocker("spec_x", sg.JEV_FALSE_COMPLETION, "todo3", "y", update_spec=_upd)
    assert {b["kind"] for b in sg.blockers_of(store)} == {sg.REPAIR_FAILED,
                                                         sg.JEV_FALSE_COMPLETION}
    sg.clear_blocker("spec_x", sg.REPAIR_FAILED, "todo_1", update_spec=_upd)
    assert [b["kind"] for b in sg.blockers_of(store)] == [sg.JEV_FALSE_COMPLETION]
    sg.record_build("spec_x", "p_api", "toggle_off", update_spec=_upd)
    assert sg.builds_of(store) == {"p_api": {"verdict": "toggle_off", "at": store[
        "sg_build:p_api"]["at"]}}


# ── finalize gate + watcher ──────────────────────────────────────────────
def test_finalize_gate_persists_record_and_reads_blockers():
    stored = {}
    spec = {"id": "spec_x", "analysis": {"sg_build:p": {"verdict": "toggle_off"},
                                         "sg_blocker:repair_failed:t1": {"kind": "repair_failed"}}}

    async def _fetch(url):
        return _ci("green")
    v = asyncio.run(sg.finalize_gate(
        spec_id="spec_x", ms_results=[{"pr_url": PR389, "project_id": "p"}], lang="ar",
        get_spec=lambda s: spec, update_spec=lambda s, **kw: stored.update(kw),
        ci_fetch=_fetch))
    assert v["status"] == sg.BLOCKED and not v["positive"]
    assert stored["analysis"]["success_gate"]["status"] == sg.BLOCKED


def _watched(status, state, **rec):
    base = {"status": status, "prs": [{"url": PR389, "project_id": "p"}],
            "started_at": 0, "lang": "ar", "phone": "u1", "channel": "slack",
            "chat_id": "C1", "verified_at": 0 if status == sg.VERIFIED else None}
    base.update(rec)
    return {"id": "spec_x", "state": state, "tenant_id": "t",
            "analysis": {"success_gate": base}}


def _run_resolve(spec, ci_state, now=100, failing=()):
    out = {"updates": [], "sent": [], "ops": [], "patched": []}

    async def _fetch(url):
        return _ci(ci_state, failing)

    async def _send(ph, msg, ch, chat):
        out["sent"].append(msg)
    st = asyncio.run(sg.resolve_spec(
        spec, now=now, ci_fetch=_fetch,
        update_spec=lambda sid, **kw: out["updates"].append(kw), send=_send,
        upsert=lambda *a, **k: out["ops"].append((a, k)),
        patch_headers=lambda prs, ok: out["patched"].append(ok)))
    return st, out


def test_watcher_green_lifts_the_gate_hold_and_says_done():
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "completed_unverified",
                                    held_state="completed"), "green")
    assert st == sg.VERIFIED
    assert out["updates"][-1]["state"] == "completed"
    assert out["sent"][0].startswith("✅ خلص") and out["patched"] == [True]


def test_watcher_green_never_upgrades_a_non_gate_unverified():
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "completed_unverified"), "green")
    assert st == sg.VERIFIED and "state" not in out["updates"][-1]


def test_watcher_red_sends_failing_checks():
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "completed_unverified",
                                    held_state="completed"), "red", failing=["Run Tests"])
    assert st == sg.CI_RED and "Run Tests" in out["sent"][0]
    assert "state" not in out["updates"][-1] and out["patched"] == [False]


def test_watcher_timeout_without_ci_is_silent_by_default():
    # 2026-11-09 owner: the result card already says "not verified" → no late notice.
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "completed_unverified"), "none",
                           now=sg.ci_wait_s() + 5)
    assert st == sg.NO_CI and out["sent"] == []


def test_red_after_positive_raises_ops_attention():
    st, out = _run_resolve(_watched(sg.VERIFIED, "completed"), "red", failing=["Run Tests"])
    assert st == sg.RED_AFTER_POSITIVE
    assert out["ops"], "an Ops Attention incident must be opened"
    assert out["updates"][-1]["state"] == "completed_unverified"
    assert "✅" not in out["sent"][0]


def test_watcher_ignores_a_spec_that_is_not_finalized():
    # parked awaiting the customer → finalize re-gates later; never a ✅ meanwhile
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "executing"), "green")
    assert st is None and not out["updates"] and not out["sent"]


def test_pending_keeps_watching_silently():
    st, out = _run_resolve(_watched(sg.AWAITING_CI, "completed_unverified"), "pending")
    assert st is None and not out["sent"]


# ── acceptance scorer: unverifiable never counts toward 100%/admit ───────
def test_acceptance_1_verified_5_unverifiable_is_not_admit():
    from v2.orchestration import weighted_acceptance_scorer as was
    items = [{"criterion": "A", "verdict": "delivered", "weight": "must",
              "verifiability": "falsifiable"}] + [
        {"criterion": f"B{i}", "verdict": "delivered", "weight": "must",
         "verifiability": "none"} for i in range(5)]
    s = was.score_acceptance_matrix(items)
    assert s["recommendation"] != "admit" and s["recommendation"] == "unverified"
    assert s["weighted_pct"] < 100 and s["tier"] != "complete"


# ── zombie PR recovery never opens a PR for a running spec ───────────────
def test_zombie_scan_excludes_running_specs(monkeypatch):
    import db as db_mod
    from v2 import recovery_agent as ra
    log = []

    class _C(_Cur):
        def fetchall(self):
            return []
    monkeypatch.setattr(db_mod, "get_cursor", lambda *a, **k: _C(log, None))
    asyncio.run(ra._reconcile_pr_open_zombies(None))
    sql = log[0][0]
    assert "zs.state IN" in sql and "'executing'" in sql


def test_zombie_open_time_guard_fails_closed():
    def _boom(*a, **k):
        raise RuntimeError("db down")
    assert sg.spec_running_for_milestone("ms_x", fetch_one=_boom) is True
    assert sg.spec_running_for_milestone("ms_x", fetch_one=lambda *a: {"state": "executing"})
    assert not sg.spec_running_for_milestone("ms_x", fetch_one=lambda *a: {"state": "completed"})


# ── cost rollup from the ledger ──────────────────────────────────────────
def test_spec_cost_recompute_uses_precise_ledger(monkeypatch):
    from cost import meter
    log = []
    rows = iter([{"session_id": "clar_1"}, {"cents": 900}])

    class _C(_Cur):
        def fetchone(self):
            return next(rows)
    monkeypatch.setattr(meter.db, "get_cursor", lambda *a, **k: _C(log, None))
    assert meter.recompute_spec_cost("spec_x") == 900
    assert "amount_micros / 10000.0" in log[1][0]
    assert log[1][1] == {"spec": "spec_x", "sess": "clar_1"}
    assert log[2] == ("UPDATE specs SET cost_cents_running = %s WHERE id = %s", (900, "spec_x"))


def test_charge_feeds_the_spec_row(monkeypatch):
    from cost import meter
    log = []
    monkeypatch.setattr(meter.db, "get_cursor", lambda *a, **k: _Cur(log, None))
    monkeypatch.setattr(meter, "_insert_cost_row", lambda cur, row, attr: None)
    meter.charge(spec_id="spec_x", tenant_id="t", kind="misc", amount_cents=7)
    assert any("UPDATE specs SET cost_cents_running" in s and p == (7, "spec_x")
               for s, p in log)
