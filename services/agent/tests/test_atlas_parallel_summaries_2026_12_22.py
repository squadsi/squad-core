"""Parallel atlas summaries (live pytest #14853 trial, 2026-12-22).

run_indexing took 2781 s on pytest: the vectors were done in 3 s, the rest was the
atlas pass writing ~2700 LLM symbol summaries one after another. _extract_files now
runs the upserts on a bounded pool with the same per-file bookkeeping.
"""
from __future__ import annotations

import threading
import time

import pytest

from atlas import extractors as ex


def _files(n_files=6, n_syms=4):
    return [(f"pkg/mod{i}.py", "\n".join(f"def f{j}():\n    return {j}\n" for j in range(n_syms)))
            for i in range(n_files)]


@pytest.fixture
def fake_upsert(monkeypatch):
    calls, live, peak, lock = [], [0], [0], threading.Lock()

    def _up(tenant_id, **kw):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)            # an LLM summary
        with lock:
            live[0] -= 1
            calls.append((kw["file_path"], kw["name"]))
        if kw["file_path"] == "pkg/mod2.py" and kw["name"] == "f1":
            raise RuntimeError("summary failed")
    monkeypatch.setattr(ex, "upsert_node", _up)
    monkeypatch.setattr(ex, "_xlog", lambda: __import__("logging").getLogger("t"))
    return calls, peak


def _run(files, **kw):
    fully, events = [], []
    n = ex._extract_files(files, fully, ids={"tenant_id": "t", "workspace_id": "w", "project_id": "p",
                                             "repo_name": "r"},
                          ev=lambda *a, **k: events.append(k), every=2, secs=20,
                          start=time.time(), base_total=0)
    return n, fully, events


def test_parallel_pass_matches_serial_and_is_faster(fake_upsert, monkeypatch):
    calls, peak = fake_upsert
    files = _files()
    monkeypatch.setenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "1")
    t0 = time.time()
    n1, fully1, ev1 = _run(files)
    serial_s, serial_calls = time.time() - t0, len(calls)
    assert peak[0] == 1
    calls.clear()
    peak[0] = 0
    monkeypatch.setenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "6")
    t0 = time.time()
    n6, fully6, ev6 = _run(files)
    par_s = time.time() - t0
    assert len(calls) == serial_calls and n6 == n1 == serial_calls - 1   # one failed upsert
    # the file with a failed upsert is never prune-eligible; every other file is
    assert sorted(fully6) == sorted(fully1) and "pkg/mod2.py" not in fully6 and len(fully6) == 5
    assert peak[0] > 1 and par_s < serial_s * 0.6
    assert ev6 and ev6[-1]["details"]["processed"] == len(files)


def test_concurrency_env(monkeypatch):
    monkeypatch.setenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "99")
    assert ex._summary_concurrency() == 32
    monkeypatch.setenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "0")
    assert ex._summary_concurrency() == 1
    monkeypatch.delenv("SQ_ATLAS_SUMMARY_CONCURRENCY")
    assert ex._summary_concurrency() == 6


def test_pool_tasks_carry_the_callers_context(fake_upsert, monkeypatch):
    import contextvars
    var = contextvars.ContextVar("billing_probe", default="")
    seen = []
    monkeypatch.setattr(ex, "upsert_node", lambda tenant_id, **kw: seen.append(var.get()))
    var.set("spec_42")
    monkeypatch.setenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "4")
    _run(_files(3, 2))
    assert seen and set(seen) == {"spec_42"}
