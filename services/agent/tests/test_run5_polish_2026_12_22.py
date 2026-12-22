"""pytest #14853 run-4 follow-ups: the static-repair commit title, its cost stage, no «[low_quality_specs]» outbox line."""
from __future__ import annotations

import asyncio
import os
import subprocess

from v2 import self_heal_commit as shc


def _git(ws, *a):
    return subprocess.run(["git", *a], cwd=ws, capture_output=True, text=True, check=True)


def _repo(tmp_path):
    ws = str(tmp_path / "ws")
    os.makedirs(ws)
    _git(ws, "init", "-q")
    with open(os.path.join(ws, "a.py"), "w") as f:
        f.write("x = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return ws


def _subject(ws):
    return _git(ws, "log", "-1", "--format=%s").stdout.strip()


def test_subject_for_pure():
    assert shc.subject_for(["a.py"], {"a.py"}, False) == ("resolve new static-check errors (a.py)", "fix")
    assert shc.subject_for(["a.py", "b.py"], {"a.py", "b.py"}, True)[1] == "style"
    # a file the static repair did not touch → the build self-heal wording
    assert "build self-heal" in shc.subject_for(["a.py", "c.py"], {"a.py"}, False)[0]
    assert "build self-heal" in shc.subject_for(["a.py"], set(), False)[0]


def test_static_repair_commit_title(tmp_path):
    ws = _repo(tmp_path)
    with open(os.path.join(ws, "a.py"), "w") as f:
        f.write("x: int = 1\n")
    shc.mark_static(ws, ["a.py"])
    assert shc.commit(ws)
    assert _subject(ws) == "fix(squad): resolve new static-check errors (a.py)"
    assert not os.path.exists(os.path.join(ws, ".git", shc.STATIC_MARK))     # the marker is used once


def test_static_repair_whitespace_only_is_style(tmp_path):
    ws = _repo(tmp_path)
    with open(os.path.join(ws, "a.py"), "w") as f:
        f.write("x  =  1\n")
    shc.mark_static(ws, ["a.py"])
    assert shc.commit(ws)
    assert _subject(ws).startswith("style(squad): ")


def test_build_self_heal_title_unchanged(tmp_path):
    ws = _repo(tmp_path)
    with open(os.path.join(ws, "a.py"), "w") as f:
        f.write("x = 2\n")
    assert shc.commit(ws)
    assert "make the change build" in _subject(ws)


def test_low_quality_specs_not_in_outbox(monkeypatch):
    import ops_notify
    sent = []

    async def fake(payload):
        sent.append(payload)

    monkeypatch.setattr(ops_notify, "_send_ops", fake)
    asyncio.run(ops_notify.notify_low_quality_specs([{"spec_id": "spec_1"}]))
    assert sent == []


def test_inline_fix_charge_carries_cost_stage():
    import inspect

    from agent.ci import ratchet
    src = inspect.getsource(ratchet._inline_fix)
    i = src.index("charge_completion(\n")
    assert "scope(stage=cost_stage" in src[max(0, i - 300):i]


def test_static_checks_mark_fixer_hook_edits(tmp_path, monkeypatch):
    """run 5: the repo's pre-commit ruff --fix / ruff-format edited files during the CHECK run (before any repair
    round); those must count as static-check edits too, while edits made before the checks keep the build wording."""
    from agent.ci import preflight
    from agent.ci import static_checks as sc
    ws = _repo(tmp_path)
    with open(os.path.join(ws, "b.py"), "w") as f:
        f.write("y = 1\n")
    _git(ws, "add", "b.py")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b")

    async def fake_run(cwd, base_branch="", fixer=None):
        with open(os.path.join(cwd, "a.py"), "w") as f:      # a fixer hook / repair round edits a.py
            f.write("x: int = 1\n")
        return {"static": sc.CLEAN, "rounds": [], "iterations": 0}

    monkeypatch.setattr(sc, "run", fake_run)
    asyncio.run(preflight._static_checks(ws, build_cmd="", base_branch="main", project_id="p", original_task="",
                                         max_iterations=1, on_status=None, spec_id="", tenant_id=""))
    assert shc._static_files(ws) == {"a.py"}
    assert shc.commit(ws)
    assert _subject(ws) == "fix(squad): resolve new static-check errors (a.py)"
    # an edit that was there BEFORE the checks (build self-heal) → mixed → the build wording
    with open(os.path.join(ws, "b.py"), "w") as f:
        f.write("y = 2\n")
    asyncio.run(preflight._static_checks(ws, build_cmd="", base_branch="main", project_id="p", original_task="",
                                         max_iterations=1, on_status=None, spec_id="", tenant_id=""))
    assert shc.commit(ws)
    assert "build self-heal" in _subject(ws)
