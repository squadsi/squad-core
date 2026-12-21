"""2026-11-02 project slowness fixes (Alex-approved): stacked steps (#1) and
card hygiene (#3) — forensics PROJECT-SLOWNESS-FORENSICS-2026-11-02."""
import asyncio

import pytest

from initiatives import execution, gate_guard, stack, step_bounds
from initiatives.execution import is_progress_text, question_message, select_for_dispatch

ACK = "✅ Got it — drafting your plan now. I'll send it here shortly."
CLAR = ("🤔 Quick question to get this right:\n\n1. I think this maps to: funnelSteps() "
        "(optin-wizard). Is that the right spot?")


# ── #3a: a progress ack never becomes a decision card (card #414) ─────────

def test_exact_ack_text_is_progress():
    assert is_progress_text(ACK)
    assert is_progress_text("🔎 أتصفّح مشاريعك...")
    assert not is_progress_text(CLAR)


def test_question_message_skips_sibling_and_ack():
    evs = [{"data_json": {"phone": "epic:30:102", "message": CLAR}},
           {"data_json": {"phone": "epic:30:101", "message": "Here's my plan for: x"}},
           {"data_json": {"phone": "epic:30:101", "message": ACK}},
           {"data_json": {"phone": "epic:30:102", "message": ACK}}]
    assert question_message(evs, "epic:30:102") == CLAR
    assert question_message([{"data_json": {"phone": "epic:30:102", "message": ACK}}],
                            "epic:30:102") == ""


def test_make_ping_never_quotes_the_ack(monkeypatch):
    from initiatives import approvals, plan_store
    asked = []
    evs = [{"data_json": {"phone": "epic:30:102", "message": CLAR}},
           {"data_json": {"phone": "epic:30:101", "message": ACK}}]
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: evs)
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)

    async def _ask(**kw):
        asked.append(kw)
    monkeypatch.setattr(approvals, "ask_open_question", _ask)
    ping = execution.make_ping("t", {"id": "ini"}, {"id": 102, "title": "Show rejected"})
    asyncio.run(ping(30, "Epic-spec 102 parked at 'awaiting_clarification'"))
    q = asked[0]["question"]
    assert "drafting your plan" not in q and "funnelSteps()" in q
    assert "drafting your plan" not in asked[0]["question_ar"]


# ── #3b: no "new table / migration" hold on a UI-only step (card #413) ────

ES102 = {"id": 102, "title": "Show rejected step names in the Main App funnel publish dialog",
         "repo": "Acme Main App",
         "brief": "Update the funnel builder publish action in Main App so that the dialog lists "
                  "each rejected step by name.",
         "file_scopes": ["services/public-funnel (existing Angular service)",
                         "Funnel builder publish component in Main App (path to confirm)"]}
ES101 = {"id": 101, "title": "Add read-only validation report for existing funnels in Backend V1",
         "repo": "Acme Backend V1", "brief": "Add a read-only endpoint in Backend V1.",
         "file_scopes": ["Funnel controller in Backend V1 (path to confirm)"]}


def test_ui_only_step():
    assert step_bounds.ui_only(ES102, {"kinds": ["ui", "test"]})
    assert not step_bounds.ui_only(ES101, {"kinds": ["endpoint", "test"]})
    assert not step_bounds.ui_only({**ES102, "file_scopes": ["src/Migrations/AddFunnel.cs"]},
                                   {"kinds": ["ui", "test"]})
    assert not step_bounds.ui_only({**ES102, "file_scopes": ["the funnel table"]},
                                   {"kinds": ["ui", "test"]})
    assert step_bounds.ui_only({**ES102, "file_scopes": ["src/app/x.component.html",
                                                          "src/app/x.component.ts"]},
                               {"kinds": ["ui", "test"]})


def test_precheck_skips_ui_only_step(monkeypatch):
    from initiatives import entities as ent
    from initiatives import reuse
    monkeypatch.setattr(ent, "spec_precheck_answered", lambda *a: False)
    monkeypatch.setattr(step_bounds, "recorded_bounds", lambda steps: {102: {"kinds": ["ui", "test"]}})

    def _boom(*a, **k):
        raise AssertionError("the pre-check must not run for a UI-only step")
    monkeypatch.setattr(ent, "load", _boom)
    assert asyncio.run(reuse.precheck("t", {"id": "ini"}, ES102)) == {}


# ── #3c: an open question holds only its own step ──────────────────────

Q102 = {"id": 414, "decision_type": "open_question", "subject_kind": "epic_spec", "subject_key": "102"}
CHECKIN = {"id": 411, "decision_type": "milestone_checkin", "subject_kind": None, "subject_key": None}


def test_question_scoped_to_its_step():
    assert gate_guard.step_of(Q102) == 102 and gate_guard.step_of(CHECKIN) == 0
    assert gate_guard.for_step([Q102]) == []                 # project-level: none
    assert gate_guard.for_step([Q102], 101) == []            # step 101 goes on
    assert gate_guard.for_step([Q102], 102) == [Q102]        # step 102 waits
    assert gate_guard.for_step([Q102, CHECKIN], 101) == [CHECKIN]   # a check-in holds all


def test_claim_sql_ignores_other_steps_questions():
    sql = gate_guard.CLAIM_BLOCKED_SQL
    assert "subject_key IS DISTINCT FROM epic_specs.id::text" in sql
    assert "status = 'discovery'" in sql


@pytest.mark.gate_guard
def test_blocking_for_epic_filters_per_step(monkeypatch):
    class _DB:
        @staticmethod
        def fetch_all(sql, params):
            return [Q102, CHECKIN]
    monkeypatch.setattr(gate_guard, "_db", lambda: _DB)
    assert gate_guard.ids(gate_guard.blocking_for_epic(30, 101)) == [411]
    assert sorted(gate_guard.ids(gate_guard.blocking_for_epic(30, 102))) == [411, 414]
    assert sorted(gate_guard.ids(gate_guard.blocking_for_epic(30))) == [411, 414]


# ── #1: stacked steps — no repo lock while a PR awaits merge ─────────────

def _s(i, status, repo="V1", deps=(), pr=True):
    return {"id": i, "epic_id": 30, "title": f"s{i}", "repo": repo, "status": status,
            "depends_on": list(deps),
            "pr_urls": [f"https://github.com/o/v1/pull/{60 + i}"] if pr and status != "planned"
            else []}


def test_open_pr_no_longer_locks_the_repo_when_stacking():
    specs = [_s(100, "pr_open"), _s(101, "planned", deps=["s98"])]
    merged = {"s98"}
    assert select_for_dispatch(specs, merged=merged)[1] == "waiting_on_dependencies_or_repo"
    picked, reason = select_for_dispatch(specs, merged=merged, stack=True)
    assert [p["id"] for p in picked] == [101] and reason == "ok"


def test_editing_step_still_locks_the_repo():
    specs = [_s(100, "dispatched", pr=False), _s(101, "planned", deps=["s98"])]
    picked, reason = select_for_dispatch(specs, merged={"s98"}, stack=True)
    assert picked == [] and reason == "waiting_on_dependencies_or_repo"


def test_dependency_must_still_be_merged():
    specs = [_s(100, "pr_open"), _s(101, "planned", deps=["s100"])]
    assert select_for_dispatch(specs, merged=set(), stack=True)[0] == []


def test_top_of_repo_is_the_newest_unstacked_open_pr():
    specs = [_s(99, "pr_open"), _s(100, "pr_open"), _s(102, "pr_open", repo="App")]
    assert stack.top_of_repo(specs, "V1")["id"] == 100
    assert stack.top_of_repo(specs, "Landing") is None
    # 100 already carries a live stacked step → the top is that step's PR
    specs.append(_s(101, "pr_open"))
    assert stack.top_of_repo(specs, "V1", {101: {"base_epic_spec": 100}})["id"] == 101


@pytest.mark.parametrize("stacked,base,done,base_pr,want", [
    ("pr_open", "merged", set(), None, "retarget"),
    ("pr_open", "merged", {"retargeted"}, None, ""),
    ("dispatched", "merged", set(), None, ""),           # its PR opens on the default branch
    ("pr_open", "pr_open", set(), {"state": "closed", "merged": False}, "rerun"),
    ("dispatched", "pr_open", set(), {"state": "closed", "merged": False}, ""),
    ("pr_open", "skipped", set(), None, "rerun"),
    ("pr_open", "pr_open", set(), {"state": "open", "changes_requested": True}, "changes"),
    ("pr_open", "pr_open", {"changes"}, {"state": "open", "changes_requested": True}, ""),
    ("pr_open", "pr_open", set(), {"state": "open"}, ""),
    ("merged", "merged", set(), None, ""),
])
def test_decide(stacked, base, done, base_pr, want):
    assert stack.decide(_s(101, stacked), _s(100, base), done, base_pr=base_pr) == want


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._b, self.content = code, body, b"x"

    def json(self):
        return self._b


class _HTTP:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, headers=None, json=None):
        self.calls.append((method, url, json))
        return _Resp(*self.routes.get((method, url.split("api.github.com")[1]), (404, {})))

    def get(self, url, headers=None):
        return self.request("GET", url)


def test_prepare_dispatch_records_the_lower_branch(monkeypatch):
    from initiatives import plan_store
    rows = []
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: rows.append((kind, data)))
    monkeypatch.setattr(stack, "_token", lambda r: "")
    http = _HTTP({("GET", "/repos/o/v1/pulls/160"): (200, {
        "state": "open", "merged": False, "head": {"ref": "squadcode/es100", "sha": "abc"},
        "base": {"ref": "newversion"}})})
    rec = stack.prepare_dispatch(_s(101, "planned"), _s(100, "pr_open"), http=http)
    assert rec["branch"] == "squadcode/es100" and rows[0][0] == stack.EV_STACK
    http2 = _HTTP({("GET", "/repos/o/v1/pulls/160"): (200, {"state": "closed", "head": {"ref": "x"}})})
    assert stack.prepare_dispatch(_s(101, "planned"), _s(100, "pr_open"), http=http2) is None


def test_reconcile_retargets_after_the_lower_merge(monkeypatch):
    from workspace import branch_resolver
    ms = [{"id": 54, "n": 3, "epic_id": 30, "specs": [_s(100, "merged"), _s(101, "pr_open")]}]
    rec = {"epic_spec": 101, "base_epic_spec": 100, "branch": "squadcode/es100",
           "base_pr": "https://github.com/o/v1/pull/160"}
    states = []
    monkeypatch.setattr(stack, "_events", lambda ids, kind: [{"data_json": rec}]
                        if kind == stack.EV_STACK else [])
    monkeypatch.setattr(stack, "_state", lambda es, st, **kw: states.append(st))
    monkeypatch.setattr(stack, "_token", lambda r: "")
    monkeypatch.setattr(branch_resolver, "github_default_branch", lambda *a, **k: "newversion")
    http = _HTTP({("PATCH", "/repos/o/v1/pulls/161"): (200, {"mergeable": None})})
    out = stack.reconcile("t", ms, http=http, now=1.0)
    assert out["retargeted"] == [101] and states == ["retargeted"]
    assert http.calls[-1] == ("PATCH", "https://api.github.com/repos/o/v1/pulls/161",
                              {"base": "newversion"})


def test_reconcile_redoes_when_the_lower_pr_closed(monkeypatch):
    ms = [{"id": 54, "n": 3, "epic_id": 30, "specs": [_s(100, "pr_open"), _s(101, "pr_open")]}]
    rec = {"epic_spec": 101, "base_epic_spec": 100, "base_pr": "https://github.com/o/v1/pull/160"}
    redone = []
    stack._review_seen.clear()
    monkeypatch.setattr(stack, "_events", lambda ids, kind: [{"data_json": rec}]
                        if kind == stack.EV_STACK else [])
    monkeypatch.setattr(stack, "redo", lambda t, es, base: redone.append(es["id"]))
    monkeypatch.setattr(stack, "_token", lambda r: "")
    http = _HTTP({("GET", "/repos/o/v1/pulls/160"): (200, {"state": "closed", "merged": False,
                                                          "head": {"ref": "x"}})})
    out = stack.reconcile("t", ms, http=http, now=1000.0)
    assert out["rerun"] == [101] and redone == [101]
    assert out["events"] and out["events"][0]["key"] == "stacked:rerun:101:100"


def test_stacked_lines_en_ar():
    from initiatives import progress
    ev = {"kind": "stacked", "why": "started", "title": "Report", "base_title": "Tests",
          "base_url": "https://github.com/o/v1/pull/68", "repo": "Acme Backend V1",
          "goal": 3, "step": 4, "steps": 6}
    en, ar = progress.line(ev, "en"), progress.line(ev, "ar")
    assert "on top of «Tests» (PR #68)" in en and "Merge PR #68 first" in en
    assert "فوق «Tests» (PR #68)" in ar
    for why in ("rerun", "changes"):
        assert progress.line({**ev, "why": why}, "en") and progress.line({**ev, "why": why}, "ar")
