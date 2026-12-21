"""A registered project gets its first code index at once (first live PR, 2026-12-21: 15 min later)."""
import asyncio
import inspect

from indexer import first_index as fi


def test_kick_enqueues_the_project():
    got = []

    async def enq(pid, proj, admins, force_full=False):
        got.append((pid, proj["repos"], admins, force_full))

    ok = asyncio.run(fi.kick("proj_1", get_project=lambda p: {"id": p, "repos": {"app": "o/r"}, "name": "x"},
                             enqueue=enq))
    assert ok and got == [("proj_1", {"app": "o/r"}, [], False)]


def test_kick_skips_without_repos_and_never_raises():
    async def boom(*a, **k):
        raise RuntimeError("redis down")

    assert asyncio.run(fi.kick("p", get_project=lambda p: {"repos": {}}, enqueue=boom)) is False
    assert asyncio.run(fi.kick("p", get_project=lambda p: {"repos": {"a": "o/r"}}, enqueue=boom)) is False


def test_kick_unindexed_counts():
    async def enq(*a, **k):
        return None

    n = asyncio.run(fi.kick_unindexed(fetch_rows=lambda: [{"id": "a"}, {"id": "b"}],
                                      get_project=lambda p: {"repos": {"x": "o/x"}}, enqueue=enq))
    assert n == 2


def test_project_create_schedules_the_index():
    from api import admin
    src = inspect.getsource(admin.api_add_project)
    assert "background.add_task(_fi.kick, pid)" in src
    assert "BackgroundTasks" in str(inspect.signature(admin.api_add_project))


def test_github_install_kicks_unindexed():
    from tools import first_run
    assert "kick_unindexed" in inspect.getsource(first_run._github_install)


def test_first_run_check_stdout_is_pure_json(monkeypatch, capsys):
    import json
    import sys

    from api import setup as api_setup
    from tools import first_run

    async def fake_status():
        print("[setup] a log line")
        print("warning line", file=sys.stderr)
        return {"complete": True, "steps": []}

    monkeypatch.setattr(api_setup, "setup_status", fake_status)
    assert first_run.main(["check"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == {"complete": True, "steps": []}
    assert "[setup] a log line" in out.err
