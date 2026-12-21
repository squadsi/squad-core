"""sq-banner-pr (owner 2026-11-24, Acme SQ-c047072c / acmeapp#150 from ASK-CP8VYY): the PR draft block
was English for an Arabic /build-from-/ask request, and said «Squad has not built this change yet» while Squad's
deferred build was running."""
from __future__ import annotations

import asyncio
import time

import pytest

from v2 import request_lang as rl
from v2.orchestration import final_no_wait as fnw
from v2.orchestration import hold_build_state as hbs
from v2.orchestration import hold_no_chores as nc
from v2.orchestration import pr_ready_gate as prg

Q = "كيف بقدر ضيف بانر للفانل ؟\n\nنفّذ الحل الموضّح في الجواب المحفوظ."


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in (rl.FLAG, hbs.FLAG, nc.FLAG):
        monkeypatch.setenv(f, "on")
    monkeypatch.setattr(rl, "on", lambda tenant_id="": True)
    monkeypatch.setattr(hbs, "on", lambda: True)


# ── 2. the build's state in the hold ───────────────────────────────────────
def _an(state, at, tries=1, verdict="", why=""):
    b = {"state": state, "at": at, "tries": tries}
    if state == "done":
        b.update(verdict=verdict, why=why)
    return {"final_nowait": {"builds": {"p1": b}, "finalize_done_at": at}}



# ── 4. the build self-heal's fix ships (it was left uncommitted) ───────────
def _repo(tmp_path):
    import subprocess
    ws = tmp_path / "ws"
    ws.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=ws, capture_output=True, text=True, check=True)  # noqa: E731
    run("init", "-q")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "init")
    (ws / "src").mkdir()
    (ws / "src" / "runner.ts").write_text("this.bannerConfig = res.bannerConfig ?? null;\n")
    (ws / ".gitignore").write_text("ignored/\n")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "pr head")
    return ws, run
