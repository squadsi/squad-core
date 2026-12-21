"""freezefix 2026-11-09 — worker GIL-starvation freezes (owner 20:05).

Forensic out/forensic-worker-freeze-2026-11-09.md: indexing / route-truth parsing of
a huge repo (Example Studyportal) ran in THREADS of the worker; a regex that never
releases the GIL starved the event loop, the heartbeat and the deadman for 240+ s ->
deadman os._exit (6 restarts on 11-09). These tests pin the fix:

  1 deadman-stack-dump faulthandler names the stuck code during a stall
  2 heavy-parse-subprocess heavy parse in a child with a hard kill; the loop and
                               the heartbeat keep ticking; timeout -> UNKNOWN / index.timeout
  3 route-truth-budgets 150 KB files, no generated/minified assets, negative cache
  4 atlas-refresh-stagger 03:30 refresh: max 2 lanes, small repos first
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from job_queue import atlas_stagger as stag
from job_queue import deadman as dm
from job_queue import heavy_parse as hp
from v2.contracts import route_truth as rt

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ME = __name__


# ── synthetic pathological work (module level: the child imports it by name) ──

def gil_hog(n: int) -> int:
    """Catastrophic backtracking: sre holds the GIL for the whole match."""
    re.match(r"(a+)+$", "a" * n + "b")
    return n


def quick(x: int, *, y: int = 0, progress_callback=None) -> dict:
    if progress_callback:
        progress_callback("Indexing (1/2)")
        progress_callback("Indexing (2/2)")
    return {"ok": True, "files_indexed": x + y, "pid": os.getpid()}


def index_hog(project_id: str, repo_name: str, full_repo: str, **kw) -> dict:
    """index_repo-shaped: a Studyportal-sized parse that never ends."""
    gil_hog(34)
    return {"ok": True, "files_indexed": 1}


def boom() -> None:
    raise ValueError("synthetic failure")


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(hp, "_ALLOWED", {**hp._ALLOWED, _ME: frozenset({"gil_hog", "quick", "boom", "index_hog"})})


def _ticks_during(fn, *a, **k):
    """Run fn in a thread while an asyncio loop ticks every 50 ms; return
    (result_or_exc, ticks, max_gap_s) — the heartbeat's view of the worker."""
    async def main():
        stamps = []
        task = asyncio.ensure_future(asyncio.to_thread(fn, *a, **k))
        while not task.done():
            stamps.append(time.monotonic())
            await asyncio.sleep(0.05)
        try:
            res = task.result()
        except Exception as e:  # noqa: BLE001
            res = e
        gaps = [b - a for a, b in zip(stamps, stamps[1:])] or [0.0]
        return res, len(stamps), max(gaps)
    return asyncio.run(main())


# ── 2: the child process ────────────────────────────────────────────────────

def test_isolatable_only_for_the_real_allowlisted_function(monkeypatch):
    from indexer import scanner
    assert hp.isolatable(scanner.index_repo)
    assert hp.isolatable(rt._fetch_repo_facts_local)
    assert not hp.isolatable(lambda: None)
    assert not hp.isolatable(quick)                 # not allowlisted
    monkeypatch.setattr(scanner, "index_repo", lambda *a, **k: {"ok": True})
    assert not hp.isolatable(scanner.index_repo)   # a test double runs in-process


def test_child_runs_and_returns_result_with_progress_relayed(isolated):
    seen = []
    out = hp.call(quick, 2, y=3, progress_callback=seen.append, timeout_s=60, label="t")
    assert out["files_indexed"] == 5
    assert out["pid"] != os.getpid()                # really another process
    assert seen == ["Indexing (1/2)", "Indexing (2/2)"]


def test_child_exception_is_reported_not_raised_raw(isolated):
    with pytest.raises(hp.ChildFailed, match="ValueError: synthetic failure"):
        hp.call(boom, timeout_s=60, label="t")


def test_pathological_regex_in_a_thread_starves_the_loop():
    """The incident, reproduced small: the same hog in a worker THREAD freezes the loop."""
    _res, _ticks, gap = _ticks_during(gil_hog, 26)          # ~2 s of GIL-held matching
    assert gap > 0.8, f"expected the loop to starve, max tick gap {gap:.2f}s"


def test_pathological_regex_in_the_child_keeps_the_loop_ticking_and_is_killed(isolated):
    """The fix: same hog (would run for minutes) in the child — the loop keeps
    ticking (heartbeat alive), and the child is SIGKILLed at its budget."""
    t0 = time.monotonic()
    res, ticks, gap = _ticks_during(hp.call, gil_hog, 34, timeout_s=3, label="hog")
    took = time.monotonic() - t0
    assert isinstance(res, hp.Timeout), res
    assert took < 15
    assert gap < 0.6, f"loop starved for {gap:.2f}s with the child isolated"
    assert ticks >= 30


def test_heartbeat_cron_keeps_feeding_the_deadman_during_isolated_hog(isolated):
    from job_queue import worker as W

    class _R:
        def __init__(self):
            self.n = 0

        async def set(self, *a, **k):
            self.n += 1

    async def main():
        r = _R()
        hog = asyncio.ensure_future(hp.acall(gil_hog, 34, timeout_s=3, label="hog"))
        beats = []
        while not hog.done():
            await W.worker_heartbeat({"redis": r})
            beats.append(dm._LAST_HEARTBEAT_MONO)
            await asyncio.sleep(0.1)
        with pytest.raises(hp.Timeout):
            hog.result()
        return r.n, max(b - a for a, b in zip(beats, beats[1:]))
    n, gap = asyncio.run(main())
    assert n >= 15 and gap < 0.6


def test_index_timeout_returns_partial_error_and_logs(isolated, monkeypatch):
    booked = []
    monkeypatch.setattr(hp, "_book_index_failure", lambda *a: booked.append(a))
    monkeypatch.setattr(hp, "index_timeout_s", lambda: 2)
    res = hp.index_repo_bounded(index_hog, "proj_x", "portal", "Example-Academy/Studyportal", token="t")
    assert res["ok"] is False and res.get("timeout") is True
    assert booked and booked[0][2] == "index.timeout"


def test_index_wrapper_passes_through_a_test_double():
    calls = []

    def fake(pid, name, full, **kw):
        calls.append((pid, name, full, kw))
        return {"ok": True, "files_indexed": 7}
    res = asyncio.run(hp.aindex_repo(fake, "p", "r", "o/r", token="t", branch=None, force_full=False))
    assert res["files_indexed"] == 7 and calls[0][3]["force_full"] is False


def test_index_timeout_default_is_generous_but_bounded(monkeypatch):
    monkeypatch.delenv("SQ_INDEX_SUBPROCESS_TIMEOUT_S", raising=False)
    assert hp.index_timeout_s() == 5400
    monkeypatch.setenv("SQ_INDEX_SUBPROCESS_TIMEOUT_S", "10")
    assert hp.index_timeout_s() == 300


def test_worker_and_jobs_route_index_repo_through_the_child():
    for rel in ("job_queue/worker.py", "background/jobs.py", "routers/indexing.py"):
        src = open(os.path.join(_AGENT, rel)).read()
        assert "aindex_repo(index_repo" in src, rel
        assert "lambda: index_repo(" not in src, rel


# ── 2+3: route truth ────────────────────────────────────────────────────────

@pytest.fixture
def rt_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("SQ_ROUTE_TRUTH_CACHE", str(tmp_path / "rtc"))
    return tmp_path


def test_route_truth_timeout_is_unknown_logged_and_negative_cached(rt_cache, monkeypatch):
    calls = []

    def fake_call(fn, *a, **k):
        calls.append((fn, k.get("timeout_s"), k.get("read_s")))
        raise hp.Timeout("killed")
    monkeypatch.setattr(hp, "call", fake_call)
    logged = []
    monkeypatch.setattr(rt._log, "warning", lambda ev, **k: logged.append(ev))
    assert rt.fetch_repo_facts("Example-Academy/Studyportal", "a" * 40, "tok") is None
    assert calls[0][0] is rt._fetch_repo_facts_local and calls[0][1] == 180.0
    assert calls[0][2] <= 160.0                    # the read deadline fires before the kill
    assert "route_truth.extract_timeout" in logged
    assert rt.neg_get("Example-Academy/Studyportal")["reason"].startswith("extract >")
    # the next PR head does not retry the over-budget repo
    assert rt.fetch_repo_facts("Example-Academy/Studyportal", "b" * 40, "tok") is None
    assert len(calls) == 1


def test_route_truth_child_failure_is_unknown(rt_cache, monkeypatch):
    def fake_call(*a, **k):
        raise hp.ChildFailed("exit -9")
    monkeypatch.setattr(hp, "call", fake_call)
    assert rt.fetch_repo_facts("o/r", "a" * 40, "tok") is None
    assert rt.neg_get("o/r") is None               # a crash is not "over budget"


def test_route_truth_really_runs_isolated_end_to_end(rt_cache, isolated, monkeypatch):
    """No client injected -> the real child runs _fetch_repo_facts_local (here it
    can't reach GitHub with a fake token: UNKNOWN, cleanly, within the budget)."""
    monkeypatch.setenv("SQ_ROUTE_TRUTH_EXTRACT_S", "60")
    seen = []
    real = hp.run_isolated
    monkeypatch.setattr(hp, "run_isolated", lambda fn, *a, **k: seen.append(fn.__name__) or real(fn, *a, **k))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")      # no network from the test child
    assert rt.fetch_repo_facts("o/r", "a" * 40, "tok") is None
    assert seen == ["_fetch_repo_facts_local"]


def _huge_repo(root):
    """Synthetic Studyportal: real service + over-budget, minified, bundled, assets."""
    os.makedirs(root / "src/app", exist_ok=True)
    os.makedirs(root / "src/assets/js", exist_ok=True)
    (root / "src/app/api.service.ts").write_text(
        "export class Api { constructor(private http: HttpClient) {}\n"
        "  list() { return this.http.get('/api/v1/courses'); } }\n")
    big = "export const DATA = [\n" + "  'aaaaaaaaaaaaaaaaaaaaaaaa',\n" * 7000 + "];\n"   # ~200 KB
    (root / "src/app/big-data.ts").write_text(big)
    (root / "src/app/vendor.min.js").write_text("a" * 1000)
    (root / "src/app/main.3f9a1c2b7d.js").write_text("x=1;\n")
    (root / "src/assets/js/jquery.js").write_text("function $(){}\n")
    (root / "src/app/flat.js").write_text("var a=" + "1+" * 30000 + "1;\n")      # minified: 1 huge line
    (root / "src/app/Model.g.cs").write_text("// <auto-generated/>\nclass X {}\n")
    return root


def test_budgets_skip_huge_generated_minified_and_vendored(tmp_path):
    root = _huge_repo(tmp_path / "repo")
    legacy = rt.files_from_dir(str(root), budgets=False)
    budget = rt.files_from_dir(str(root), budgets=True)
    assert "src/app/big-data.ts" in legacy and "src/app/flat.js" in legacy
    assert set(budget) == {"src/app/api.service.ts"}
    assert rt.extract_facts(budget)["n_files"] == 1


def test_budgets_apply_to_the_tarball_reader_too(tmp_path):
    import io
    import tarfile
    root = _huge_repo(tmp_path / "repo")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(str(root), arcname="org-portal-abc123")
    buf.seek(0)
    got = rt.files_from_tarball(buf, budgets=True)
    assert set(got) == {"src/app/api.service.ts"}


def test_generated_detector_table():
    for rel in ("dist2/main.0a1b2c3d.js", "x/polyfills.abcdef12.js", "a/b.chunk.js", "a/app.bundle.js",
                "Data/Model.Designer.cs", "proto/foo_pb.js", "src/assets/x.js", "public/sw.js"):
        assert rt._generated(rel), rel
    # pr-contract-gate (fix #4): hand-written .ts under assets/ / public/ is source
    for rel in ("src/app/main.ts", "src/app/common/http.ts", "Controllers/UsersController.cs",
                "src/libs/api/client.ts", "src/assets/x.ts", "src/app/views/public/funnel-runner/r.ts"):
        assert not rt._generated(rel), rel


def test_max_file_budget():
    assert rt._max_file(True) == 150_000 and rt._max_file(False) == 400_000


# ── 1: the stall stack dump ─────────────────────────────────────────────────

def test_stall_dump_names_the_stuck_code():
    """A GIL-holding stall prints every thread's stack through faulthandler's C
    thread — the log names the function (here pathological_regex_here)."""
    script = textwrap.dedent('''
        import re, sys
        from job_queue import deadman as dm
        dm._DUMP.update(on=True, after_s=1)
        dm._rearm_dump()
        def pathological_regex_here():
            re.match(r"(a+)+$", "a" * 27 + "b")
        pathological_regex_here()
    ''')
    p = subprocess.run([sys.executable, "-c", script], cwd=_AGENT, capture_output=True, text=True,
                       timeout=120, env={**os.environ, "PYTHONPATH": _AGENT})
    assert "pathological_regex_here" in p.stderr, p.stderr[-2000:]


def test_feed_rearms_the_dump_only_in_the_armed_worker(monkeypatch):
    import faulthandler
    armed = []
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda s, **k: armed.append((s, k.get("repeat"))))
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: armed.append("cancel"))
    monkeypatch.setattr(dm, "_DEADMAN_STARTED", False)
    dm.feed()
    assert armed == []                               # pytest / agent process: never armed
    monkeypatch.setattr(dm, "_DEADMAN_STARTED", True)
    monkeypatch.setattr(dm, "_DUMP", {"on": True, "after_s": 200, "checked": time.monotonic()})
    dm.feed()
    assert armed == [(200, True)]
    dm._DUMP["on"] = False
    dm.feed()
    assert armed[-1] == "cancel"


def test_dump_delay_stays_below_the_deadman(monkeypatch):
    monkeypatch.delenv("SQ_DEADMAN_STACK_DUMP_S", raising=False)
    assert dm.stack_dump_after_s(240) == 200
    monkeypatch.setenv("SQ_DEADMAN_STACK_DUMP_S", "900")
    assert dm.stack_dump_after_s(240) == 230
    monkeypatch.setenv("SQ_DEADMAN_STACK_DUMP_S", "1")
    assert dm.stack_dump_after_s(240) == 30


# ── 4: the staggered 03:30 refresh ──────────────────────────────────────────

class _FakeRedis:
    def __init__(self):
        self.lists, self.sets = {}, {}

    async def delete(self, k):
        self.lists.pop(k, None)

    async def rpush(self, k, *v):
        self.lists.setdefault(k, []).extend(v)

    async def lpop(self, k):
        lst = self.lists.get(k) or []
        return lst.pop(0).encode() if lst else None

    async def llen(self, k):
        return len(self.lists.get(k) or [])

    async def expire(self, *a):
        return True

    async def smembers(self, k):
        return {x.encode() for x in self.sets.get(k, set())}

    async def sadd(self, k, v):
        self.sets.setdefault(k, set()).add(v)

    async def srem(self, k, v):
        self.sets.get(k, set()).discard(v)

    async def scard(self, k):
        return len(self.sets.get(k, set()))


def test_refresh_runs_two_lanes_small_repos_first(monkeypatch):
    monkeypatch.delenv("SQ_ATLAS_REFRESH_CONCURRENCY", raising=False)
    r, started, live = _FakeRedis(), [], set()

    async def enq(pid, proj):
        started.append(pid)
        live.add("indexing:" + pid)
        return "indexing:" + pid

    async def status(_r, jid):
        return "in_progress" if jid in live else "not_found"
    rows = [{"project_id": "studyportal", "files": 4158}, {"project_id": "tiny", "files": 12},
            {"project_id": "v1api", "files": 2616}, {"project_id": "mid", "files": 300},
            {"project_id": "gone", "files": 1}]
    projects = {p: {"name": p} for p in ("studyportal", "tiny", "v1api", "mid")}

    async def main():
        res = await stag.plan(r, rows, projects, enqueue=enq, status=status)
        assert res == {"checked": 5, "planned": 4, "enqueued": 2}
        assert started == ["tiny", "mid"]
        assert (await stag.pump(r, projects=projects, enqueue=enq, status=status))["started"] == 0
        live.discard("indexing:tiny")                 # one lane finishes
        await stag.pump(r, projects=projects, enqueue=enq, status=status)
        assert started == ["tiny", "mid", "v1api"]
        live.clear()                                  # restart lost both lanes: never wedged
        await stag.pump(r, projects=projects, enqueue=enq, status=status)
        assert started[-1] == "studyportal"           # the biggest repo goes last
        return await r.llen(stag.QUEUE_KEY)
    assert asyncio.run(main()) == 0


def test_dedup_takes_no_lane():
    r = _FakeRedis()
    tried = []

    async def enq(pid, proj):
        tried.append(pid)
        return None if pid == "a" else "indexing:" + pid

    async def status(_r, jid):
        return "queued"
    projects = {p: {"name": p} for p in "abc"}
    res = asyncio.run(stag.plan(r, [{"project_id": p, "files": i} for i, p in enumerate("abc")],
                                projects, enqueue=enq, status=status))
    assert tried == ["a", "b", "c"] and res["enqueued"] == 2


def test_pump_cron_is_idle_cheap_and_registered():
    assert asyncio.run(stag.atlas_refresh_pump({"redis": _FakeRedis()})) == {"skipped": "idle"}
    from job_queue import cost_scope
    from job_queue import worker as W
    assert "atlas_refresh_pump" in cost_scope.JOBS
    names = [getattr(c, "name", "") or getattr(getattr(c, "coroutine", None), "__name__", "")
             for c in W.WorkerSettings.cron_jobs]
    assert any("atlas_refresh_pump" in str(n) for n in names)
    src = open(os.path.join(_AGENT, "job_queue/worker.py")).read()
    assert "_stag.plan(ctx[\"redis\"], stale, projects)" in src and "AS files" in src


def test_no_thread_leak_from_isolation(isolated):
    before = threading.active_count()
    hp.call(quick, 1, timeout_s=60, label="t")
    assert threading.active_count() <= before
