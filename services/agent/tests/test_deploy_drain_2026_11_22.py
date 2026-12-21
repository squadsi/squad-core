"""sq-final-msg-fix, added scope (parent 2026-11-22): 090c75b6's deploy restarted the worker at 09:44:18 (SIGTERM;
120 s grace, died 09:46:09) right after the guard said idle; spec_6683ad14's Backend v1 step STARTED inside the grace
(pool clone 09:44:54) and died before `git checkout -b` — the checkout stayed on main. Pins: the deploy drain (no
step starts between the guard's idle and the restart), in-flight todo steps count as busy, and a new worker never
reuses a pool checkout left on a base branch."""
import asyncio
import os
import subprocess

import pytest

from reliability import deploy_drain as dd
from reliability import deploy_guard as dg
from v2 import base_branch_guard as bbg


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


def test_step_waits_while_a_deploy_drains_then_starts():
    states = iter([True, True, False])
    slept = []

    async def sleep(s):
        slept.append(s)
    asyncio.run(dd.wait_if_draining("Backend v1:ms_b1390f96", check=lambda: next(states), sleep=sleep))
    assert slept == [15.0, 15.0]


def test_no_drain_no_wait():
    async def sleep(s):
        pytest.fail("must not wait")
    asyncio.run(dd.wait_if_draining("x", check=lambda: False, sleep=sleep))


def test_drained_runs_the_step_after_the_wait(monkeypatch):
    order = []

    async def wait(what):
        order.append(("wait", what))
    monkeypatch.setattr(dd, "wait_if_draining", wait)

    async def step(**kw):
        order.append(("step", kw["milestone"]["id"]))
        return "ok"
    assert asyncio.run(dd.drained(step, project={"name": "Backend v1"}, milestone={"id": "ms_1"})) == "ok"
    assert order == [("wait", "Backend v1:ms_1"), ("step", "ms_1")]


def test_drain_db_error_is_not_draining(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_cursor", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert dd.active() is False


class _FakeDB:
    def __init__(self, milestones):
        self.milestones = milestones

    def fetch_all(self, sql, params=None):
        if "FROM milestones" in sql:
            return self.milestones
        return []


def test_idle_readiness_with_reserve_starts_the_drain(monkeypatch):
    monkeypatch.setattr(dg, "_db", lambda: _FakeDB([]))
    begun = []
    monkeypatch.setattr(dd, "begin", lambda sha="": begun.append(sha) or True)
    assert dg.readiness(reserve=True, sha="090c75b6")["ok"] is True
    assert begun == ["090c75b6"]
    begun.clear()
    dg.readiness()                       # a plain look never drains
    assert begun == []


def test_busy_readiness_never_drains(monkeypatch):
    monkeypatch.setattr(dg, "_db", lambda: _FakeDB([{"id": "ms_1", "status": "planning", "session_id": "s"}]))
    monkeypatch.setattr(dg, "override", lambda: None)
    monkeypatch.setattr(dd, "begin", lambda sha="": pytest.fail("must not drain while busy"))
    assert dg.readiness(reserve=True)["ok"] is False


def _repo(tmp_path, name, *, commit_ahead=False):
    origin = tmp_path / f"{name}_origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / f"{name}_seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    (seed / "a.txt").write_text("a")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-qm", "a"], check=True, env=env)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"], check=True)
    ws = tmp_path / "spec_pool" / "spec_6683ad14cc59403e" / name
    ws.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(ws)], check=True)
    if commit_ahead:
        (ws / "b.txt").write_text("b")
        subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
        subprocess.run(["git", "-C", str(ws), "commit", "-qm", "b"], check=True, env=env)
    return ws


def test_worker_start_drops_a_fresh_checkout_left_on_main(tmp_path):
    ws = _repo(tmp_path, "proj_27940e9afbc2")
    res = bbg.sweep_pool_checkouts(str(tmp_path / "spec_pool"))
    assert res == {"removed": 1, "moved": 0} and not ws.exists()


def test_worker_start_keeps_local_commits_on_a_recovered_work_branch(tmp_path):
    ws = _repo(tmp_path, "proj_x", commit_ahead=True)
    res = bbg.sweep_pool_checkouts(str(tmp_path / "spec_pool"))
    head = subprocess.run(["git", "-C", str(ws), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    assert res == {"removed": 0, "moved": 1} and head.startswith("squad/recovered-")


def test_worker_start_leaves_work_branches_alone(tmp_path):
    ws = _repo(tmp_path, "proj_y")
    subprocess.run(["git", "-C", str(ws), "checkout", "-qb", "squad/20261122-x"], check=True)
    assert bbg.sweep_pool_checkouts(str(tmp_path / "spec_pool")) == {"removed": 0, "moved": 0} and ws.exists()
