"""2026-11-10 same-repo parallel (Alex 13:11 UTC) — independent tasks / project steps on the
SAME repo run at the same time, each on its own branch + workspace; dependency order inside one
spec stays; resource protection = memory valve + global caps + builder /run memory admission.
v2/same_repo.py, initiatives/execution.py, v2/epics/orchestrator.py, initiatives/capacity_valve.py,
claude_runner.py, services/builder/runner.py. (default on)."""
import asyncio
import importlib.util
import inspect
import os
import subprocess
import threading
from pathlib import Path

import pytest

from initiatives import capacity_valve as cv
from initiatives import execution
from v2 import same_repo, workspace_pool
from v2.epics.orchestrator import select_dispatchable

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("SQ_PROJECTS_VALVE_MIN_MEM_MB",
              "SQ_PROJECTS_VALVE_STEP_MB", "SQ_PROJECTS_VALVE_HOLD_S", "SQ_PROJECTS_MAX_PARALLEL"):
        monkeypatch.delenv(k, raising=False)
    cv._reset_for_tests()
    yield
    cv._reset_for_tests()


def _spec(i, repo="o/app", status="planned", deps=None, title=None):
    return {"id": i, "title": title or f"s{i}", "repo": repo, "status": status,
            "depends_on": deps or []}


# ── dispatch: two independent specs on ONE repo start together ───────────

def test_two_independent_specs_same_repo_dispatch_concurrently():
    specs = [_spec(1), _spec(2), _spec(3, repo="o/v1")]
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=4, same_repo=True)
    assert reason == "ok" and [p["id"] for p in picked] == [1, 2, 3]


def test_running_and_open_pr_steps_never_lock_their_repo():
    specs = [_spec(1, status="executing"), _spec(2, status="pr_open"), _spec(3), _spec(4)]
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=4, same_repo=True)
    assert reason == "ok" and [p["id"] for p in picked] == [3, 4]


def test_flag_off_keeps_the_old_repo_lock():
    specs = [_spec(1), _spec(2), _spec(3, repo="o/v1")]
    picked, _ = execution.select_for_dispatch(specs, merged=set(), cap=4)
    assert [p["id"] for p in picked] == [1, 3]
    specs[0]["status"] = "executing"
    picked, _ = execution.select_for_dispatch(specs, merged=set(), cap=4)
    assert [p["id"] for p in picked] == [3]


def test_within_spec_dependencies_still_ordered():
    specs = [_spec(1, title="a"), _spec(2, title="b", deps=["a"]), _spec(3, title="c")]
    picked, _ = execution.select_for_dispatch(specs, merged=set(), cap=4, same_repo=True)
    assert [p["id"] for p in picked] == [1, 3]          # b waits for a's merge
    specs[0]["status"] = "pr_open"
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=4, same_repo=True)
    assert [p["id"] for p in picked] == [3] and reason == "ok"
    picked, _ = execution.select_for_dispatch(specs, merged={"a"}, cap=4, same_repo=True)
    assert [p["id"] for p in picked] == [2, 3]


def test_cap_still_limits_parallel_steps():
    specs = [_spec(i) for i in range(1, 7)]
    picked, _ = execution.select_for_dispatch(specs, merged=set(), cap=3, same_repo=True)
    assert len(picked) == 3
    specs[0]["status"] = specs[1]["status"] = specs[2]["status"] = "executing"
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=3, same_repo=True)
    assert picked == [] and reason == "at_capacity"


def test_open_pr_cap_and_holds_unchanged():
    specs = [_spec(i, status="pr_open") for i in range(3)] + [_spec(9)]
    assert execution.select_for_dispatch(specs, merged=set(), open_pr_cap=3, same_repo=True) == \
        ([], "prs_piling_up")
    picked, reason = execution.select_for_dispatch([_spec(1)], merged=set(), held={1}, same_repo=True)
    assert picked == [] and reason == "waiting_on_answers"


def test_select_dispatchable_repo_disjoint_only_on_request():
    specs = [_spec(1), _spec(2), _spec(3)]
    assert [s["id"] for s in select_dispatchable(specs, cap=3, in_flight=0)] == [1]
    assert [s["id"] for s in select_dispatchable(specs, cap=3, in_flight=0, repo_disjoint=False)] == [1, 2, 3]


def test_simulate_waves_same_repo():
    specs = [_spec(1, title="a"), _spec(2, title="b"), _spec(3, title="c", deps=["a"])]
    assert execution.simulate_waves(specs, cap=4, same_repo=True) == [["a", "b"], ["c"]]
    assert execution.simulate_waves(specs, cap=4) == [["a"], ["b"], ["c"]]


def test_tick_wiring_no_stacking_and_valve_with_in_flight():
    src = inspect.getsource(execution.tick)
    assert "same_repo = _same_repo.enabled(tenant_id)" in src
    assert "and not same_repo" in src                       # no stacking on another step's PR
    assert "same_repo=same_repo" in src
    assert "in_flight=n_live" in src
    assert 'if mode == "on" and not same_repo and not _tp.removal_only' in src


# ── memory valve: graduated, still caps ──────────────────────────────────

def _cap(configured=4, mem=4000.0, events=None, in_flight=0, now=1000.0):
    return cv.effective_cap(configured, now=now, mem_reader=lambda: mem,
                            events_reader=lambda: events, upsert=lambda *a, **k: None,
                            in_flight=in_flight)


def test_valve_headroom_per_new_step(monkeypatch):
    monkeypatch.setenv("SQ_PROJECTS_VALVE_MIN_MEM_MB", "1200")
    monkeypatch.setenv("SQ_PROJECTS_VALVE_STEP_MB", "1200")
    assert _cap(mem=6000.0) == (4, "")                       # room for 4 → configured stands
    cap, why = _cap(mem=3700.0)                               # (3700-1200)//1200 = 2 new
    assert cap == 2 and why.startswith("headroom 3700 MB")
    cap, _ = _cap(mem=2500.0, in_flight=2)                   # 2 running + 1 more
    assert cap == 3
    assert _cap(mem=1300.0, in_flight=0)[0] == 1              # never below 1
    assert _cap(mem=None) == (4, "")                          # unreadable → fail open


def test_valve_trip_still_drops_to_one(monkeypatch):
    monkeypatch.setenv("SQ_PROJECTS_VALVE_MIN_MEM_MB", "1229")
    cap, why = _cap(mem=900.0, in_flight=3)
    assert cap == 1 and "MemAvailable" in why
    cap, why = _cap(mem=9000.0, in_flight=3, now=1100.0)      # held for the hold period
    assert cap == 1 and why.startswith("holding")
    cv._reset_for_tests()
    _cap(events={"max": 0, "oom": 0, "oom_kill": 0})
    assert _cap(mem=9000.0, events={"max": 2, "oom": 0, "oom_kill": 0}, now=1200.0)[0] == 1


def test_valve_without_in_flight_is_legacy():
    assert cv.effective_cap(4, now=1.0, mem_reader=lambda: 1500.0, events_reader=lambda: None,
                            upsert=lambda *a, **k: None) == (4, "")


# ── isolation: distinct workspaces + branches ────────────────────────────

def test_two_specs_same_project_get_distinct_workspaces():
    a = workspace_pool.workspace_path("spec_a", "proj_1")
    b = workspace_pool.workspace_path("spec_b", "proj_1")
    assert a != b and not a.startswith(b) and not b.startswith(a)


def _git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    for i in range(30):
        (seed / f"f{i}.txt").write_text(f"v{i}\n" * 50)
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "init")
    _git(seed, "remote", "add", "origin", str(origin)); _git(seed, "push", "-q", "origin", "main")
    mirror = tmp_path / "mirror"
    _git(tmp_path, "clone", "-q", str(origin), str(mirror))
    _git(mirror, "config", "user.email", "t@t"); _git(mirror, "config", "user.name", "t")
    # untracked build outputs in the shared mirror (bin/obj) must never reach a task
    (mirror / "bin").mkdir(); (mirror / "bin" / "app.dll").write_text("x")
    (mirror / "obj").mkdir(); (mirror / "obj" / "project.assets.json").write_text("{}")
    return {"origin": str(origin), "mirror": str(mirror), "seed": seed, "tmp": tmp_path}


def _run(argv, cwd=None, env=None, deadline_seconds=None):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=deadline_seconds,
                       env={**os.environ, **(env or {})})
    return type("R", (), {"ok": r.returncode == 0, "stderr": r.stderr})()


def test_concurrent_seeds_while_mirror_is_reset_do_not_collide(repos):
    mirror, origin, tmp = repos["mirror"], repos["origin"], repos["tmp"]
    stop = threading.Event()

    def churn():   # the analysis path refreshing the shared mirror the whole time
        n = 0
        while not stop.is_set():
            (Path(mirror) / "f0.txt").write_text(f"dirty {n}\n")
            subprocess.run(["git", "reset", "-q", "--hard", "origin/main"], cwd=mirror, capture_output=True)
            subprocess.run(["git", "fetch", "-q", "origin"], cwd=mirror, capture_output=True)
            n += 1

    churner = threading.Thread(target=churn, daemon=True)
    churner.start()
    dirs = [tmp / f"ws{i}" for i in range(4)]
    for d in dirs:
        d.mkdir()
    errors = []

    def seed(d):
        try:
            assert same_repo.seed_workspace(mirror, str(d), {}, origin, run=_run) is True
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    ts = [threading.Thread(target=seed, args=(d,)) for d in dirs]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    stop.set(); churner.join(30)
    assert errors == []
    head = _git(repos["seed"], "rev-parse", "HEAD")
    for d in dirs:
        assert _git(d, "rev-parse", "HEAD") == head
        assert _git(d, "status", "--porcelain") == ""                  # no torn tree / no index.lock
        assert _git(d, "remote", "get-url", "origin") == origin
        assert not (d / "bin").exists() and not (d / "obj").exists()   # mirror build outputs not copied
        assert (d / "f0.txt").read_text() == "v0\n" * 50


def test_parallel_tasks_branches_commits_and_build_dirs_are_isolated(repos):
    mirror, origin, tmp = repos["mirror"], repos["origin"], repos["tmp"]
    a, b = tmp / "wa", tmp / "wb"
    a.mkdir(); b.mkdir()
    same_repo.seed_workspace(mirror, str(a), {}, origin, run=_run)
    same_repo.seed_workspace(mirror, str(b), {}, origin, run=_run)
    for d, br in ((a, "squadcode/t-a"), (b, "squadcode/t-b")):
        _git(d, "config", "user.email", "t@t"); _git(d, "config", "user.name", "t")
        _git(d, "checkout", "-q", "-b", br)
    errs = []

    def work(d, name):
        try:
            for i in range(10):
                (d / f"{name}{i}.txt").write_text(name)
                _git(d, "add", "-A"); _git(d, "commit", "-qm", f"{name} {i}")
            (d / "bin").mkdir(); (d / "bin" / f"{name}.dll").write_text(name)
            _git(d, "push", "-q", "origin", f"HEAD:refs/heads/squadcode/t-{name}")
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e))

    ts = [threading.Thread(target=work, args=(a, "a")), threading.Thread(target=work, args=(b, "b"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert errs == []
    assert not (a / "b0.txt").exists() and not (b / "a0.txt").exists()
    assert not (a / "bin" / "b.dll").exists() and not (b / "bin" / "a.dll").exists()
    refs = _git(tmp, "--git-dir", origin, "for-each-ref", "--format=%(refname)")
    assert "refs/heads/squadcode/t-a" in refs and "refs/heads/squadcode/t-b" in refs
    base = _git(repos["seed"], "rev-parse", "HEAD")      # both branch from the default branch
    for name in ("a", "b"):
        assert _git(tmp, "--git-dir", origin, "merge-base", "main", f"squadcode/t-{name}") == base


def test_seed_failure_leaves_dir_empty_for_fallback(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    with pytest.raises(RuntimeError):
        same_repo.seed_workspace(str(tmp_path / "missing"), str(d), {}, "x", run=_run)
    assert list(d.iterdir()) == []


def test_claude_runner_seeds_via_same_repo():
    src = (ROOT / "services" / "agent" / "claude_runner.py").read_text()
    assert '.seed_workspace(_local_path, tmpdir, clone_env, repo_url): return' in src
    assert ".unique_slug(slug)" in src


# ── builder /run memory admission ────────────────────────────────────────

def _builder(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACES_ROOT", str(tmp_path))
    path = ROOT / "services" / "builder" / "runner.py"
    spec = importlib.util.spec_from_file_location("samerepo_builder_runner", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _nosleep(_s):
    return None


def test_builder_lone_run_never_waits(monkeypatch, tmp_path):
    b = _builder(monkeypatch, tmp_path)
    b._runs_live = 0
    assert asyncio.run(b._await_mem_headroom(600, headroom=lambda: 10.0, sleep=_nosleep)) == 0.0


def test_builder_waits_for_headroom_while_another_run_is_live(monkeypatch, tmp_path):
    b = _builder(monkeypatch, tmp_path)
    monkeypatch.setenv("SQ_BUILDER_RUN_MEM_POLL_S", "2")
    b._runs_live = 1
    seq = iter([500.0, 800.0, 4000.0, 4000.0])
    waited = asyncio.run(b._await_mem_headroom(600, headroom=lambda: next(seq), sleep=_nosleep))
    assert waited == 4.0


def test_builder_wait_is_bounded_and_fails_open(monkeypatch, tmp_path):
    b = _builder(monkeypatch, tmp_path)
    monkeypatch.setenv("SQ_BUILDER_RUN_MEM_POLL_S", "10")
    b._runs_live = 2
    assert asyncio.run(b._await_mem_headroom(90, headroom=lambda: 1.0, sleep=_nosleep)) == 30.0  # ≤ timeout/3
    assert asyncio.run(b._await_mem_headroom(600, headroom=lambda: None, sleep=_nosleep)) == 0.0
    monkeypatch.setenv("SQ_BUILDER_RUN_MEM_GATE", "off")
    assert asyncio.run(b._await_mem_headroom(600, headroom=lambda: 1.0, sleep=_nosleep)) == 0.0


def test_builder_cgroup_headroom_counts_reclaimable_cache(monkeypatch, tmp_path):
    b = _builder(monkeypatch, tmp_path)
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "memory.max").write_text(str(5120 * 1024 * 1024))
    (cg / "memory.current").write_text(str(4096 * 1024 * 1024))
    (cg / "memory.stat").write_text(f"anon 1\ninactive_file {1024 * 1024 * 1024}\n")
    assert b._cgroup_headroom_mb(cg) == 2048.0
    (cg / "memory.max").write_text("max")
    assert b._cgroup_headroom_mb(cg) is None
    assert b._cgroup_headroom_mb(tmp_path / "nope") is None


def test_builder_run_wires_admission():
    src = (ROOT / "services" / "builder" / "runner.py").read_text()
    assert "waited = await _await_mem_headroom(timeout)" in src
    assert "timeout=max(30, int(timeout - waited))" in src
