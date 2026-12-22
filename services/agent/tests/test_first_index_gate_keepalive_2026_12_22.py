"""Plan on a finished first index + fewer, concrete keepalive pings (pytest #14853 trial,
2026-12-22): discovery ran on 42/317 indexed files with no word to the user, and
"Still on it…" came every 30 s for 15 min."""
from __future__ import annotations

import time

import pytest

from v2 import first_index_gate as fig
from v2 import progress_keepalive as pk


def _row(status="indexing", op="Extracting atlas 42/317", indexed_at=None, age_s=5):
    from datetime import datetime, timezone
    return {"status": status, "current_operation": op, "indexed_at": indexed_at, "repo_name": "pytest",
            "updated_at": datetime.fromtimestamp(time.time() - age_s, tz=timezone.utc).isoformat()}


def test_repo_progress_and_waiting_on():
    p = fig.repo_progress(_row())
    assert (p["first"], p["done"], p["total"]) == (True, 42, 317) and p["pct"] == pytest.approx(13.25, abs=0.01)
    names = {"p": "pytest"}
    assert [x["done"] for x in fig.waiting_on({"p": [_row()]}, names)] == [42]
    # re-index of a repo indexed before → never waits
    assert fig.waiting_on({"p": [_row(indexed_at="2026-12-22T07:00:00")]}, names) == []
    # a small repo → no wait
    assert fig.waiting_on({"p": [_row(op="Extracting atlas 10/40")]}, names) == []
    # >= 90 % done → plan now
    assert fig.waiting_on({"p": [_row(op="Extracting atlas 290/317")]}, names) == []
    # size not known yet (still cloning / embedding) → wait
    assert fig.waiting_on({"p": [_row(op="Fetching files...")]}, names)[0]["total"] == 0
    # a dead index (no update for > 10 min) never holds planning
    assert fig.waiting_on({"p": [_row(age_s=3600)]}, names) == []
    assert fig.waiting_on({"p": [_row(status="indexed")]}, names) == []


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


@pytest.mark.asyncio
async def test_waits_until_index_ready_and_shows_counts():
    clock, sent = _Clock(), []
    seq = iter(["Extracting atlas 42/317"] * 13 + ["Extracting atlas 150/317"] * 13 + ["Extracting atlas 300/317"])

    def read(pids):
        return {"p": [_row(op=next(seq))]}

    async def send(m):
        sent.append(m)

    res = await fig.wait_for_first_index({"p": {"name": "pytest"}}, send, read=read,
                                         sleep=clock.sleep, clock=clock)
    assert not res["timed_out"] and res["waited_s"] >= 250
    assert "pytest" in sent[0] and "42/317" in sent[0]
    assert any("150/317" in m for m in sent[1:])
    assert len(sent) <= 3          # first line + at most one update per 2 min, only when it moved


@pytest.mark.asyncio
async def test_gives_up_after_max_wait_with_an_honest_line(monkeypatch):
    monkeypatch.setenv("SQ_FIRST_INDEX_WAIT_MAX_S", "60")
    clock, sent = _Clock(), []

    async def send(m):
        sent.append(m)

    res = await fig.wait_for_first_index({"p": {"name": "pytest"}}, send,
                                         read=lambda pids: {"p": [_row()]}, sleep=clock.sleep, clock=clock)
    assert res["timed_out"] and "taking longer" in sent[-1]


@pytest.mark.asyncio
async def test_no_wait_when_ready_off_or_broken(monkeypatch):
    sent = []

    async def send(m):
        sent.append(m)

    ready = await fig.wait_for_first_index({"p": {"name": "x"}}, send,
                                           read=lambda pids: {"p": [_row(status="indexed")]})
    assert ready["notified"] == 0 and sent == []

    def boom(pids):
        raise RuntimeError("db down")
    assert (await fig.wait_for_first_index({"p": {}}, send, read=boom))["timed_out"] is False
    monkeypatch.setenv("SQ_FIRST_INDEX_GATE", "off")
    assert (await fig.wait_for_first_index({"p": {}}, send, read=lambda p: {"p": [_row()]}))["notified"] == 0


def test_arabic_line():
    assert "لأول مرة" in fig.render("first", "ar", {"name": "pytest", "done": 1, "total": 2})


def test_discovery_waits_for_first_index():
    import inspect

    from v2.orchestration import spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._run_discovery_phase)
    assert "wait_for_first_index(" in src
    assert src.index("wait_for_first_index(") < src.index("proj_list = [")


# ── keepalive ─────────────────────────────────────────────────────────────

def test_keepalive_backoff(monkeypatch):
    monkeypatch.delenv("PROGRESS_KEEPALIVE_S", raising=False)
    monkeypatch.delenv("PROGRESS_KEEPALIVE_MAX_S", raising=False)
    gen = pk.delays()
    gaps = [next(gen) for _ in range(8)]
    assert gaps[:4] == [30, 60, 120, 180] and set(gaps[4:]) == {180}
    # a 15-min wait after the 40 s named beats: ~7 pings, not ~30
    t, n = 40.0, 0
    gen = pk.delays()
    while True:
        t += next(gen)
        if t > 15 * 60:
            break
        n += 1
    assert n <= 7


def test_keepalive_message_is_concrete():
    assert pk.message("en", 20) == "⏳ Still drafting your plan…"
    assert pk.message("en", 6 * 60 + 5) == "⏳ Still drafting your plan — 6 min so far."
    assert "مضت 6 دقيقة" in pk.message("ar", 6 * 60)
    assert pk.message("xx", 120).startswith("⏳ Still drafting your plan — 2 min")
    assert pk.message("en", 120, "📚 Indexing pytest: 142/317 files.").endswith("142/317 files.")


def test_orchestrator_heartbeat_uses_backoff():
    import inspect

    from v2.orchestration import spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._progress_heartbeat)
    assert "_pk.delays()" in src and "_pk.message(lang, _last)" in src
    assert all(k != "progress_still_working" for _, k in so._PROGRESS_HEARTBEATS)
