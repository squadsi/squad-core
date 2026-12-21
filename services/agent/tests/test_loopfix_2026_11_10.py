"""loopfix 2026-11-10 — a background job never loops on the same failure.

Live case: project "Super Agent" re-indexed every 15 min for 2.5 days (empty delta → tenant-less
SHA bump raised NotNullViolation, swallowed → SHA stuck → drift sweep re-enqueued; every run
regenerated the workspace docs). Synthetic, always-failing repo here: one attempt per SHA +
back-off, no doc regeneration after a failed / no-op index, ONE breaker alert, tenant budget.
"""
from __future__ import annotations

import pathlib
import time as _time
import types

import pytest

from job_queue import bg_guard

_AGENT = pathlib.Path(__file__).resolve().parent.parent
_FLAGS = {"SQ_BG_BACKOFF_S": "3600,21600,86400",
          "SQ_BG_BREAKER_FAILS": "5", "SQ_BG_BREAKER_USD": "2", "SQ_BG_TENANT_DAILY_USD": "5"}


class _Mem:
    def __init__(self):
        self.d: dict = {}
        self.claims: set = set()

    def get(self, k):
        v = self.d.get(k)
        return dict(v) if v else None

    def set(self, k, v):
        if v is None:
            self.d.pop(k, None)
        else:
            self.d[k] = dict(v)

    def claim(self, k, ttl):
        if k in self.claims:
            return False
        self.claims.add(k)
        return True


@pytest.fixture
def g(monkeypatch):
    for k, v in _FLAGS.items():
        monkeypatch.setenv(k, v)
    mem = _Mem()
    monkeypatch.setattr(bg_guard, "_store", mem)
    alerts: list = []
    monkeypatch.setattr(bg_guard, "_alert", lambda text, send=None: alerts.append(text))
    monkeypatch.setattr(bg_guard, "spend_without_output", lambda pid, tid: 0.0)
    monkeypatch.setattr(bg_guard, "tenant_background_usd", lambda tid: 0.0)
    clock = [1_800_000_000.0]
    monkeypatch.setattr(bg_guard, "time", types.SimpleNamespace(
        time=lambda: clock[0], strftime=_time.strftime, gmtime=_time.gmtime))
    return types.SimpleNamespace(mem=mem, alerts=alerts, clock=clock)


# ── the synthetic always-failing repo through the REAL drift sweep ─────────

def _sweep_env(monkeypatch, head: list, enq_at: list, g):
    import identity.github_token as gt
    import identity.resolver as res
    import job_queue.cron_lock as cl
    import job_queue.enqueue as enq
    import v2.atlas_freshness as af
    from job_queue import brain_sweeps as bs
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(bs, "_redis", lambda: None)
    # The index NEVER advances: last_indexed_sha stays "aaaa" whatever runs.
    monkeypatch.setattr(bs, "_index_rows", lambda: [
        {"project_id": "proj_fail", "tenant_id": "tenant_x", "name": "Always Failing", "repos": {"r": "o/r"},
         "repo_name": "r", "full_repo": "o/r", "last_indexed_sha": "aaaa", "last_indexed_branch": "main",
         "indexed_at": None}])
    monkeypatch.setattr(gt, "require_github_token", lambda t: "tok")

    async def _head(full, tok, br, **k):
        return head[0]
    monkeypatch.setattr(af, "_ls_remote_head_sha", _head)

    async def _enq(pid, proj, admins, force_full=False):
        enq_at.append((g.clock[0], head[0]))
    monkeypatch.setattr(enq, "enqueue_indexing", _enq)
    monkeypatch.setattr(res, "load_json", lambda name: {"proj_fail": {"tenant_id": "tenant_x", "repos": {"r": "o/r"}}})
    return bs


@pytest.mark.asyncio
async def test_always_failing_repo_one_attempt_per_sha_then_backoff(monkeypatch, g):
    head, enq_at = ["bbbb"], []
    bs = _sweep_env(monkeypatch, head, enq_at, g)
    t0 = g.clock[0]
    held = []
    for _ in range(26 * 4):                       # 26 h of 15-min sweeps
        out = await bs.atlas_drift_sweep()
        held.append(out.get("held"))
        g.clock[0] += 900
    # legacy behaviour = 104 enqueues; now: first try, then 1h, then 6h later — nothing else in 26 h
    assert [round(t - t0) for t, _ in enq_at] == [0, 3600, 3600 + 21600]
    assert {"proj_fail": "backoff"} in [{k[:9]: v for k, v in (h or {}).items()} for h in held]
    memo = g.mem.get("bg_memo:proj_fail/r")
    assert memo["sha"] == "bbbb" and memo["attempts"] == 3
    # a NEW head SHA is tried at once and resets the back-off
    head[0] = "cccc"
    await bs.atlas_drift_sweep()
    assert enq_at[-1] == (g.clock[0], "cccc") and g.mem.get("bg_memo:proj_fail/r")["attempts"] == 0


def test_caught_up_index_clears_the_memo(g):
    assert bg_guard.drift_decide("p", "r", "s1") == (True, "new_sha")
    bg_guard.drift_caught_up("p", "r")
    assert g.mem.get("bg_memo:p/r") is None


def test_in_flight_job_is_not_counted_as_a_failure(g):
    class _R:
        def exists(self, k):
            return k == "arq:in-progress:indexing:p"
    assert bg_guard.drift_decide("p", "r", "s1")[0]
    g.clock[0] += 900
    assert bg_guard.drift_decide("p", "r", "s1", redis=_R()) == (False, "in_flight")
    assert g.mem.get("bg_memo:p/r")["attempts"] == 0


def test_backoff_schedule_caps_at_the_last_step(g):
    assert [bg_guard.backoff_s(n) for n in (1, 2, 3, 4, 9)] == [3600, 21600, 86400, 86400, 86400]


# ── run_indexing: no doc regeneration after a failed / no-op index; breaker ─

def _worker_env(monkeypatch, result: dict):
    import api.github_app as gh
    import indexer.context_builder as cb
    import job_queue.heavy_parse as hp
    import v2.graph_store as gs
    import workspace.index_events as ie
    import workspace.status as st
    import workspace.workspace_updater as wu
    calls = {"docs": 0, "ctx": 0, "events": []}
    monkeypatch.setattr(ie, "emit", lambda pid, phase, **k: calls["events"].append(phase))
    for fn in ("complete_project_indexing", "complete_repo_indexing", "start_repo_indexing", "update_repo_progress"):
        monkeypatch.setattr(st, fn, lambda *a, **k: None)

    async def _tok(tid):
        return "tok"
    monkeypatch.setattr(gh, "get_token_for_tenant", _tok)

    async def _idx(fn, pid, repo, full, **k):
        return dict(result)
    monkeypatch.setattr(hp, "aindex_repo", _idx)
    monkeypatch.setattr(cb, "update_project_context_files", lambda *a: calls.__setitem__("ctx", calls["ctx"] + 1))
    monkeypatch.setattr(wu, "regenerate_workspace_files", lambda *a: calls.__setitem__("docs", calls["docs"] + 1))
    monkeypatch.setattr(gs, "build_for_project", lambda *a, **k: None)
    return calls


_PROJ = {"name": "Always Failing", "tenant_id": "tenant_x", "repos": {"r": "o/r"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("result,why", [
    ({"ok": False, "files_indexed": 0, "message": "❌ Failed to clone o/r"}, "index_failed"),
    ({"ok": True, "files_indexed": 78, "no_op": True, "message": "✅ No file changes"}, "index_unchanged"),
])
async def test_no_doc_regeneration_after_failed_or_noop_index(monkeypatch, g, result, why):
    from job_queue.worker import run_indexing
    calls = _worker_env(monkeypatch, result)
    await run_indexing({}, "proj_fail", dict(_PROJ), [])
    assert calls["docs"] == 0 and calls["ctx"] == 0
    assert "context_files.skipped" in calls["events"] and "context_files.start" not in calls["events"]


@pytest.mark.asyncio
async def test_docs_regenerate_when_the_index_changed(monkeypatch, g):
    from job_queue.worker import run_indexing
    calls = _worker_env(monkeypatch, {"ok": True, "files_indexed": 3, "message": "✅ Indexed 3 files"})
    await run_indexing({}, "proj_ok", dict(_PROJ), [])
    assert calls["docs"] == 1 and calls["ctx"] == 1 and "context_files.complete" in calls["events"]
    assert g.mem.get("bg_out:proj_ok")


@pytest.mark.asyncio
async def test_breaker_pauses_after_n_failures_with_one_alert(monkeypatch, g):
    from job_queue.worker import run_indexing
    _worker_env(monkeypatch, {"ok": False, "files_indexed": 0, "message": "❌ Failed to clone o/r"})
    for _ in range(7):
        await run_indexing({}, "proj_fail", dict(_PROJ), [])
    st = bg_guard.breaker_state("index", "proj_fail")
    assert st and st["failures"] == 5 and "5 failed runs" in st["reason"]
    assert len(g.alerts) == 1 and "Always Failing" in g.alerts[0] and "Specs and user requests still run" in g.alerts[0]
    # the drift sweep now holds the project (no enqueue), still no second alert
    head, enq_at = ["bbbb"], []
    bs = _sweep_env(monkeypatch, head, enq_at, g)
    bg_guard.drift_decide("proj_fail", "r", "bbbb")   # this HEAD was already tried
    out = await bs.atlas_drift_sweep()
    assert enq_at == [] and list(out["held"].values()) == ["breaker_open"] and len(g.alerts) == 1
    head[0] = "cccc"                                  # new input → exactly one try despite the open breaker
    await bs.atlas_drift_sweep()
    await bs.atlas_drift_sweep()
    assert [s for _, s in enq_at] == ["cccc"] and len(g.alerts) == 1
    head[0] = "bbbb"
    # a useful run (e.g. a user re-index that changed the index) closes it again
    bg_guard.record("index", "proj_fail", "tenant_x", ok=True, produced=True)
    assert bg_guard.allowed("index", "proj_fail")


def test_breaker_trips_on_spend_without_output_once(g):
    rec = bg_guard.record("index", "p", "t", ok=True, produced=False, spend=lambda *_: 2.5, project_name="Super Agent")
    assert rec and "$2.50" in rec["reason"]
    assert bg_guard.record("index", "p", "t", ok=True, produced=False, spend=lambda *_: 9.0) is None
    assert len(g.alerts) == 1 and not bg_guard.allowed("index", "p")
    assert bg_guard.docs_decision("p", [{"ok": True}])[0] is True   # other kinds untouched


# ── tenant daily background budget ────────────────────────────────────────

def test_tenant_budget_alerts_once_and_holds_background_reindex_at_2x(g):
    assert bg_guard.budget_check("tenant_x", usd=4.0)["over"] is False and g.alerts == []
    b = bg_guard.budget_check("tenant_x", usd=6.0)
    assert b["over"] and not b["hard"] and len(g.alerts) == 1 and "$6.00" in g.alerts[0]
    b = bg_guard.budget_check("tenant_x", usd=11.0)
    assert b["hard"] and len(g.alerts) == 1
    assert bg_guard.background_index_allowed("proj", "tenant_x", budget=b) == (False, "tenant_budget")
    assert bg_guard.background_index_allowed("proj", "tenant_x", budget={"hard": False}) == (True, "ok")


def test_budget_sweep_is_a_registered_cron():
    src = (_AGENT / "job_queue" / "brain_sweeps.py").read_text()
    assert "bg_guard\", fromlist=[\"_\"]).budget_sweep" in src and "arq:bg_budget_sweep" in src


# ── (e) the root cause: the empty-delta SHA bump carries the tenant ───────

class _FakeDb:
    def __init__(self, calls):
        self.calls = calls
        self.cursor = types.SimpleNamespace(execute=lambda q, p: calls.append(("update_only", p)))

    def update_meta(self, *a, **k):
        if not k.get("tenant_id"):
            raise RuntimeError('null value in column "tenant_id" of relation "index_meta"')
        self.calls.append(("upsert", k["tenant_id"], k["last_indexed_sha"]))

    def commit(self):
        self.calls.append(("commit",))

    def close(self):
        pass


def test_stamp_meta_with_tenant_upserts_and_without_tenant_advances_the_row(g):
    from indexer import coverage
    calls: list = []
    assert coverage.stamp_meta(lambda: _FakeDb(calls), "p", "r", "o/r", 78, "e890", "main", "tenant_b83f")
    assert ("upsert", "tenant_b83f", "e890") in calls
    calls.clear()
    assert coverage.stamp_meta(lambda: _FakeDb(calls), "p", "r", "o/r", 78, "e890", "main", "")
    assert calls[0][0] == "update_only" and calls[0][1][0] == "e890" and calls[-1] == ("commit",)


def test_empty_delta_path_stamps_with_the_tenant():
    src = (_AGENT / "indexer" / "scanner.py").read_text()
    blk = src[src.index("Diff is empty"):src.index("No file changes between commits")]
    assert "_coverage.stamp_meta(" in blk and "_tenant_id_for_writes" in blk
    blk = blk[blk.index("# Bump stored SHA"):]
    assert "_mdb2.update_meta(" not in blk and "except Exception:" not in blk


# ── follow-up (live 21:13): a no-op that STORED its SHA is useful output; new SHA passes an open breaker ─

def test_noop_at_head_is_useful_and_never_trips_the_spend_breaker(g):
    res = [{"ok": True, "no_op": True, "at_head": True}]
    assert bg_guard.index_useful(res) and not bg_guard.index_changed(res)
    assert bg_guard.record("index", "p", "t", ok=True, produced=bg_guard.index_useful(res),
                           spend=lambda *_: 11.43) is None
    assert bg_guard.allowed("index", "p") and g.alerts == []
    # the old silent loop: a no-op whose SHA could NOT be stored is not useful
    assert not bg_guard.index_useful([{"ok": True, "no_op": True, "at_head": False}])


def test_open_breaker_lets_a_never_tried_head_sha_through_once(g):
    bg_guard.drift_decide("p", "r", "s1")
    bg_guard.record("index", "p", "t", ok=True, produced=False, spend=lambda *_: 9.0)
    assert not bg_guard.allowed("index", "p")
    assert bg_guard.background_index_allowed("p", "t", budget={}, heads=[("r", "s1")]) == (False, "breaker_open")
    assert bg_guard.background_index_allowed("p", "t", budget={}, heads=[("r", "s2")]) == (True, "ok")


def test_clear_breaker_restarts_the_spend_window(g):
    bg_guard.record("index", "p", "t", ok=True, produced=False, spend=lambda *_: 9.0)
    bg_guard.clear_breaker("index", "p")
    assert bg_guard.allowed("index", "p") and (g.mem.get("bg_out:p") or {}).get("at") == g.clock[0]


def test_scanner_noop_paths_report_at_head():
    src = (_AGENT / "indexer" / "scanner.py").read_text()
    assert '"ok": True, "at_head": _at_head,' in src and '"no_op": True, "at_head": True,' in src
