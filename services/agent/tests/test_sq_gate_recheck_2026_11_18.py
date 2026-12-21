"""sq-gate-recheck 2026-11-18 — anonymized from a real case (a 3-repo request: an API PR, an
agent PR and a portal PR). Squad pushed a database-migration commit to the API PR's head after
finalize; nothing re-ran the contract check there (the seed then posted "failure: no verdict
reported") and the gate kept holding the API PR as awaiting CI / "no CI" although its
"Run Tests" workflow passed on the new head. The two other repos have no CI on their base.
"""
from __future__ import annotations

import datetime as dt

import pytest

from agent.ci import ci_presence as cip
from v2.contracts import compliance_seed as cs
from v2.contracts import head_moved as hm
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import success_gate as sg


@pytest.fixture(autouse=True)
def _legacy_hold_wording(monkeypatch):
    """Pins the hold wording before pr-hold-no-chores (2026-11-22; the new wording: test_pr_quality_2026_11_22)."""


API = "https://github.com/Org/api/pull/11"
AGENT = "https://github.com/Org/agent/pull/12"
PORTAL = "https://github.com/Org/portal/pull/13"
NEW = "0d" + "f" * 38
OLD = "98" + "e" * 38
NOT_ON_BASE = {"state": "not_on_base", "base": "main", "branches": [], "workflows": 1}


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    hm._RECENT.clear()


# ── Bug 1: a check not yet run is pending, never failure; a moved head is re-checked ──
class _GH:
    def __init__(self, statuses=None):
        self.statuses = statuses or {}
        self.posted = []

    def __call__(self, method, path, token, body=None):
        if method == "POST":
            self.posted.append((path, body))
            return 201, {}
        for sha, sts in self.statuses.items():
            if f"/commits/{sha}/status" in path:
                return 200, {"statuses": sts}
        if "/pulls/11" in path:
            return 200, {"head": {"sha": NEW, "ref": "squadcode/20261118-adv-chat"}}
        return 200, {"statuses": []}


def _kw(gh, state="partial_success", calls=None):
    calls = calls if calls is not None else []

    async def recheck(repo, sha):
        calls.append(("recheck", repo, sha))
        return {"ok": True, "verdict": "pending", "written": 3}

    async def regate(spec_id):
        calls.append(("gate", spec_id))
        return sg.AWAITING_CI

    return dict(token_for=lambda r: "tok", gh=gh, spec_for_pr=lambda r, n: "spec_x",
                spec_state=lambda s: state, recheck=recheck, regate=regate)


def test_pure_unrun_and_carried():
    assert hm.is_unrun_verdict("", "")
    assert hm.is_unrun_verdict("pending", hm.PENDING_DESC)
    assert hm.is_unrun_verdict("failure", "Couldn't verify: contract verification did not complete for "
                                          "this PR (no verdict reported) — re-run the spec or close this PR.")
    assert not hm.is_unrun_verdict("failure", "Contract drift (13): client call not found")
    assert not hm.is_unrun_verdict("pending", "Not verified: 7 call(s) not tied to a service")
    assert hm.legacy_failure("failure", "Contract drift (13): client call not found")
    assert not hm.legacy_failure("failure", "Routes don't match: GET /x")
    assert not hm.legacy_failure("pending", "Contract drift")
    d = hm.carried_desc("Contract drift (13): " + "x" * 300)
    assert len(d) <= 140 and d.startswith(hm.CARRIED_PREFIX)
    assert hm.carried_desc(d).count(hm.CARRIED_PREFIX) == 1


@pytest.mark.asyncio()
async def test_squad_commit_on_pr_head_posts_pending_then_rechecks_and_regates():
    gh, calls = _GH(), []
    out = await hm.on_head_moved("Org/api", 11, NEW, "squadcode/20261118-adv-chat",
                                 before_sha=OLD, **_kw(gh, calls=calls))
    assert [b["state"] for _p, b in gh.posted] == ["pending"]
    assert gh.posted[0][0].endswith("/statuses/" + NEW)
    assert "failure" not in [b["state"] for _p, b in gh.posted]
    assert ("recheck", "Org/api", NEW) in calls and ("gate", "spec_x") in calls
    assert out["gate"] == sg.AWAITING_CI and out["done"] == ["pending", "recheck", "gate"]


@pytest.mark.asyncio()
async def test_backfill_failure_on_head_is_replaced_by_pending_and_rerun():
    gh = _GH({NEW: [{"context": hm.CONTEXT, "state": "failure", "description":
                     "Couldn't verify: contract verification did not complete for this PR "
                     "(no verdict reported) — re-run the spec or close this PR."}]})
    calls: list = []
    await hm.on_head_moved("Org/api", 11, NEW, "squadcode/x", **_kw(gh, calls=calls))
    assert [b["state"] for _p, b in gh.posted] == ["pending"]
    assert calls[0][0] == "recheck"


@pytest.mark.asyncio()
async def test_real_treaty_failure_on_previous_head_is_carried_not_dropped():
    gh = _GH({OLD: [{"context": hm.CONTEXT, "state": "failure",
                     "description": "Contract drift (13): client call not found: POST /api/x"}]})
    await hm.on_head_moved("Org/api", 11, NEW, "squadcode/x", before_sha=OLD, **_kw(gh))
    st = gh.posted[0][1]
    assert st["state"] == "failure" and st["description"].startswith(hm.CARRIED_PREFIX)


@pytest.mark.asyncio()
async def test_head_with_a_real_verdict_is_not_rechecked_but_gate_reruns():
    gh, calls = _GH({NEW: [{"context": hm.CONTEXT, "state": "success", "description": "holds"}]}), []
    out = await hm.on_head_moved("Org/api", 11, NEW, "squadcode/x", **_kw(gh, calls=calls))
    assert gh.posted == [] and [c[0] for c in calls] == ["gate"]
    assert "verdict_present" in out["done"]


def test_after_recheck_status_and_stale_rerun():
    assert hm.after_recheck_status({"ok": True}) is None
    f = hm.after_recheck_status({"ok": False, "why": "Org/portal#7 carries a treaty violation; re-check leaves it"})
    assert f["state"] == "failure" and "portal#7" in f["description"] and len(f["description"]) <= 140
    p = hm.after_recheck_status({"ok": False, "why": "no PR head readable"})
    assert p["state"] == "pending" and p["description"].startswith(hm.COULD_NOT_RUN_DESC)
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=40)).isoformat()
    new = dt.datetime.now(dt.timezone.utc).isoformat()
    assert hm.stale_rerun("pending", hm.PENDING_DESC, old)
    assert not hm.stale_rerun("pending", hm.PENDING_DESC, new)
    assert not hm.stale_rerun("pending", hm.NO_SPEC_DESC, old)
    assert not hm.stale_rerun("pending", p["description"], old)
    assert not hm.stale_rerun("failure", hm.PENDING_DESC, old)


@pytest.mark.asyncio()
async def test_sibling_treaty_failure_is_named_on_the_head_instead_of_a_forever_rerunning_pending():
    gh = _GH()
    kw = _kw(gh)

    async def refused(repo, sha):
        return {"ok": False, "why": "Org/portal#7 carries a treaty violation; re-check leaves it"}
    kw["recheck"] = refused
    out = await hm.on_head_moved("Org/api", 11, NEW, "squadcode/x", **kw)
    assert [b["state"] for _p, b in gh.posted] == ["pending", "failure"]
    assert "portal#7" in gh.posted[1][1]["description"] and "recheck_failure" in out["done"]


@pytest.mark.asyncio()
async def test_seed_reruns_a_rerun_that_died_with_a_worker_restart(monkeypatch):
    sched: list = []
    monkeypatch.setattr(hm, "schedule", lambda coro: (sched.append(1), coro.close()))
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=40)).isoformat()
    sts = [{"context": cs.CONTEXT, "state": "pending", "description": hm.PENDING_DESC, "created_at": old}]
    assert await cs.seed_repo(_seed_client(sts, []), "Org/api", "tok", "main") == 0
    assert sched == [1]
    fresh = [{**sts[0], "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}]
    assert await cs.seed_repo(_seed_client(fresh, []), "Org/api", "tok", "main") == 0
    assert sched == [1]


@pytest.mark.asyncio()
async def test_stranded_head_without_a_squad_request_gets_pending_not_failure():
    gh = _GH()
    kw = {**_kw(gh), "spec_for_pr": lambda r, n: ""}
    out = await hm.on_head_moved("Org/api", 11, NEW, "squadcode/x", stranded=True, **kw)
    assert out["skipped"] == "no_squad_spec" and gh.posted[0][1]["state"] == "pending"
    assert gh.posted[0][1]["description"] == hm.NO_SPEC_DESC and len(hm.NO_SPEC_DESC) <= 140
    assert hm.is_unrun_verdict("pending", hm.NO_SPEC_DESC)


@pytest.mark.asyncio()
async def test_after_squad_push_reads_the_current_head():
    gh, calls = _GH(), []
    kw = _kw(gh, calls=calls)
    out = await hm.after_squad_push(API, **kw)
    assert out["sha"] == NEW[:10] and ("recheck", "Org/api", NEW) in calls


class _Resp:
    def __init__(self, code, payload):
        self.status_code = code
        self._p = payload

    def json(self):
        return self._p


def _seed_client(statuses_for_new, posted):
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=7)).isoformat()

    class _C:
        async def get(self, url, headers=None, params=None):
            if url.endswith("/branches/main"):
                return _Resp(200, {"protection": {"required_status_checks": {"contexts": [cs.CONTEXT]}}})
            if url.endswith("/pulls"):
                return _Resp(200, [{"number": 11, "head": {"ref": "squadcode/20261118-adv-chat", "sha": NEW},
                                    "created_at": old}])
            if f"/commits/{NEW}/status" in url:
                return _Resp(200, {"statuses": statuses_for_new})
            return _Resp(404, {})

        async def post(self, url, headers=None, json=None):
            posted.append((url, json))
            return _Resp(201, {})
    return _C()


@pytest.mark.asyncio()
async def test_seed_never_posts_failure_on_a_squad_head_without_verdict_it_reruns(monkeypatch):
    sched, posted = [], []
    monkeypatch.setattr(hm, "schedule", lambda coro: (sched.append(coro.cr_frame.f_locals), coro.close()))
    n = await cs.seed_repo(_seed_client([], posted), "Org/api", "tok", "main")
    assert n == 0 and posted == []                       # head_moved posts pending + re-runs
    assert len(sched) == 1 and sched[0]["head_sha"] == NEW and sched[0]["stranded"] is True


@pytest.mark.asyncio()
async def test_seed_replaces_its_own_backfill_failure_but_keeps_a_real_failure(monkeypatch):
    monkeypatch.setattr(hm, "schedule", lambda coro: coro.close())
    posted: list = []
    sched: list = []
    monkeypatch.setattr(hm, "schedule", lambda coro: (sched.append(1), coro.close()))
    bf = [{"context": cs.CONTEXT, "state": "failure", "description": cs._BACKFILL_DESC}]
    assert await cs.seed_repo(_seed_client(bf, posted), "Org/api", "tok", "main") == 0
    assert sched == [1] and posted == []
    posted.clear()
    real = [{"context": cs.CONTEXT, "state": "failure", "description": "Contract drift (2): POST /x"}]
    assert await cs.seed_repo(_seed_client(real, posted), "Org/api", "tok", "main") == 0
    assert posted == [] and sched == [1]


# ── Bug 2: the gate reads CI on the CURRENT head, per PR ─────────────────────────────
def _ci(state, head="", passed=(), presence=None):
    out = {"state": state, "failing": [], "pending": [], "passed": list(passed), "head": head,
           "pr_state": "open", "merged": False}
    if presence:
        out["presence"] = presence
    return out


CURRENT = {API: _ci("green", NEW, ["Run Tests"]), AGENT: _ci("none", "a" * 40, presence=NOT_ON_BASE),
           PORTAL: _ci("none", "b" * 40, presence=NOT_ON_BASE)}
PRS = [{"url": API, "project_id": "proj_api"}, {"url": AGENT, "project_id": "proj_agent"},
       {"url": PORTAL, "project_id": "proj_portal"}]
BUILDS = {f"sg_build:{p['project_id']}": {"verdict": "toggle_off"} for p in PRS}


def _stale_spec(status=sg.AWAITING_CI):
    rows = [{"url": API, "project_id": "proj_api", "ci": "pending", "sandbox": "toggle_off", "verdict": "pending"},
            {"url": AGENT, "project_id": "proj_agent", "ci": "none", "sandbox": "toggle_off", "verdict": "none",
             "ci_presence": NOT_ON_BASE},
            {"url": PORTAL, "project_id": "proj_portal", "ci": "none", "sandbox": "toggle_off", "verdict": "none",
             "ci_presence": NOT_ON_BASE}]
    return {"id": "spec_x", "state": "partial_success", "tenant_id": "t1",
            "analysis": {**BUILDS, sg.GATE_KEY: {"status": status, "prs": rows, "started_at": 0.0,
                                                 "reasons": [], "lang": "en"}}}


async def _fetch(url):
    return CURRENT[url]


def test_evaluate_rows_carry_the_head_and_passed_checks():
    v = sg.evaluate(prs=PRS, builds=sg.builds_of(BUILDS), ci=CURRENT, blockers=[], started_at=0, now=10)
    api = [p for p in v["prs"] if p["url"] == API][0]
    assert api["verdict"] == "green" and api["head"] == NEW and api["passed"] == ["Run Tests"]
    assert v["status"] == sg.NO_CI


@pytest.mark.asyncio()
async def test_sweep_rewrites_the_stale_per_pr_rows_from_the_current_heads():
    writes = []

    async def _quiet(*a, **k):
        return None
    await sg.resolve_spec(_stale_spec(), now=10_000.0, ci_fetch=_fetch,
                          update_spec=lambda sid, **kw: writes.append(kw), send=_quiet,
                          patch_headers=lambda *a, **k: None)
    rec = writes[-1]["analysis"][sg.GATE_KEY]
    api = [p for p in rec["prs"] if p["url"] == API][0]
    assert api["ci"] == "green" and api["verdict"] == "green" and api["head"] == NEW


@pytest.mark.asyncio()
async def test_followup_regate_delegates_and_no_longer_leaves_stale_rows():
    from v2 import followup_blocker as fb
    writes = []
    out = await fb.regate(_stale_spec(sg.BLOCKED), ci_fetch=_fetch, now=5.0,
                          update_spec=lambda sid, **kw: writes.append(kw))
    assert out == sg.AWAITING_CI
    rows = writes[-1]["analysis"][sg.GATE_KEY]["prs"]
    assert [p["verdict"] for p in rows] == ["green", "none", "none"]


def test_stored_rows_decide_per_pr_while_the_spec_waits_for_ci():
    spec = _stale_spec(sg.AWAITING_CI)
    an = spec["analysis"]
    assert [r["kind"] for r in prg.decide(an, pr_url=API)["reasons"]] == [prg.AWAITING_CI]   # its own CI pending
    assert [r["kind"] for r in prg.decide(an, pr_url=AGENT)["reasons"]] == [prg.UNVERIFIED]  # no CI on main
    an[sg.GATE_KEY]["prs"][0].update(ci="green", verdict="green")
    assert prg.decide(an, pr_url=API)["ready"] is True


def test_red_row_holds_with_its_own_checks():
    spec = _stale_spec(sg.NO_CI)
    an = spec["analysis"]
    an[sg.GATE_KEY]["prs"][0].update(ci="red", verdict="red")
    an[sg.GATE_KEY]["failing"] = [{"url": API, "checks": ["Run Tests"]}]
    d = prg.decide(an, pr_url=API)
    assert d["reasons"] == [{"kind": prg.CI_RED, "checks": ["Run Tests"]}]


def test_next_line_without_any_ci_says_what_to_do():
    assert "add a CI workflow" in cip.next_en({"state": "none"})
    assert "(today it only runs for develop)" in cip.next_en(
        {"state": "not_on_base", "base": "review", "branches": ["develop"]})
