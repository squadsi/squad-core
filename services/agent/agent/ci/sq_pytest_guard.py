"""agent/ci/sq_pytest_guard.py — the pytest plugin Squad loads when it runs a repo's own test suite (stdlib + pytest).

Copied next to agent/ci/repo_test_runner.py into the run's state dir and loaded with «-p sq_pytest_guard» (never
imported by the agent). It does two things and changes nothing else about the repo's own pytest configuration:

  * a per-test time limit (SQ_TEST_TIMEOUT_S): a test still running after the limit fails with «SQUAD_TEST_HANG»
    (SIGALRM on the main thread, re-armed every 10 s if the test swallows the failure). A hang is a failure, never a
    pass (MCP python-sdk #156: a new test hung forever and its own fail_after(5) did not help). Skipped when the repo
    uses pytest-timeout itself.
  * an event log (SQ_TEST_LOG, JSON lines): start / end / report / hang per test id, so the runner knows every
    outcome even when the process has to be killed, and which test was running at that moment.

SQ_TEST_SKIP / SQ_TEST_SELECT: files with one test id per line to deselect / to keep (a restart after a hard hang,
a baseline run of only the failing ids).
"""
from __future__ import annotations

import json
import os
import signal
import threading
import time

import pytest

_T = float(os.environ.get("SQ_TEST_TIMEOUT_S") or 0)
_LOG = os.environ.get("SQ_TEST_LOG") or ""
_WID = os.environ.get("PYTEST_XDIST_WORKER") or "main"
_NOTES: list = []


def log(msg: str) -> None:
    """A note about the guard itself (never fails the run)."""
    _NOTES.append(str(msg)[:200])


def _emit(rec: dict) -> None:
    if not _LOG:
        return
    rec["w"] = _WID
    try:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        log(f"event log not written: {type(e).__name__}")


def _ids(env: str) -> set:
    path = os.environ.get(env) or ""
    if not path:
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            return {ln.strip() for ln in f if ln.strip()}
    except OSError as e:
        log(f"{env} unreadable: {type(e).__name__}")
        return set()


def pytest_collection_modifyitems(session, config, items):
    skip, keep = _ids("SQ_TEST_SKIP"), _ids("SQ_TEST_SELECT")
    if not skip and not keep:
        return
    drop = [it for it in items if it.nodeid in skip or (keep and it.nodeid not in keep)]
    if drop:
        gone = {id(it) for it in drop}
        items[:] = [it for it in items if id(it) not in gone]
        config.hook.pytest_deselected(items=drop)


def pytest_collectreport(report):
    if report.failed:
        _emit({"ev": "report", "id": report.nodeid or "<collection>", "when": "collect", "outcome": "failed",
               "text": str(getattr(report, "longreprtext", "") or "")[-1500:]})


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    _emit({"ev": "start", "id": item.nodeid, "t": time.time()})
    armed = (_T > 0 and threading.current_thread() is threading.main_thread()
             and hasattr(signal, "SIGALRM") and not item.config.pluginmanager.hasplugin("timeout"))
    old = None
    if armed:
        def _on_alarm(signum, frame):
            _emit({"ev": "hang", "id": item.nodeid, "t": time.time()})
            signal.setitimer(signal.ITIMER_REAL, 10)           # again if the test swallows the failure
            pytest.fail(f"SQUAD_TEST_HANG: still running after {int(_T)} s (Squad's per-test time limit)",
                        pytrace=False)
        old = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, _T)
    try:
        yield
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old or signal.SIG_DFL)
        _emit({"ev": "end", "id": item.nodeid, "t": time.time()})


def pytest_runtest_logreport(report):
    rec = {"ev": "report", "id": report.nodeid, "when": report.when, "outcome": report.outcome}
    if hasattr(report, "wasxfail"):
        rec["xfail"] = True
    if report.failed:
        rec["text"] = str(getattr(report, "longreprtext", "") or "")[-1500:]
    _emit(rec)
