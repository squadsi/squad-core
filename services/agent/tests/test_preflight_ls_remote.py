"""Preflight repo-reachability must not hard-reject a healthy task on a
transient network blip. Regression for the 2026-08-03 Acme incident:
two LIVE repos, a single `git ls-remote` timed out after 15s, and the whole
7-todo task was rejected with "repo was renamed/deleted, or the App
installation lost access" + "fix the underlying issue, then send again" —
there was nothing to fix.

Rules locked here:
  * a timeout / DNS / 5xx error classifies as `transient` (retry, never blame)
  * a definitive not-found / auth error classifies as `access` (block, correct)
  * `_ls_remote` RETRIES transient errors and fast-fails access errors
"""
from __future__ import annotations

import asyncio

import pytest

import v2.preflight_spec as pf
from v2.preflight_spec import (
    _classify_ls_remote_error,
    _ls_remote,
)


@pytest.mark.parametrize("err", [
    "timed out after 15s",
    "timed out after 25s",
    "Could not resolve host: github.com",
    "fatal: unable to access ...: Connection timed out",
    "The requested URL returned error: 500",
    "early EOF",
])
def test_transient_errors_classify_transient(err):
    assert _classify_ls_remote_error(err) == "transient"


@pytest.mark.parametrize("err", [
    "ERROR: Repository not found.",
    "remote: Repository not found.",
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    "fatal: Authentication failed for 'https://github.com/o/r.git'",
    "The requested URL returned error: 403 Forbidden",
    "remote: Permission denied",
])
def test_access_errors_classify_access(err):
    assert _classify_ls_remote_error(err) == "access"


def test_ls_remote_retries_transient_then_reports_transient(monkeypatch):
    calls = {"n": 0}

    async def fake_once(url, *, timeout):
        calls["n"] += 1
        return False, "timed out after 25s"

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(pf, "_ls_remote_once", fake_once)
    monkeypatch.setattr(pf.asyncio, "sleep", no_sleep)
    ok, err, kind = asyncio.run(_ls_remote("x", attempts=3))
    assert ok is False
    assert kind == "transient"
    assert calls["n"] == 3  # retried every attempt


def test_ls_remote_fast_fails_access_no_retry(monkeypatch):
    calls = {"n": 0}

    async def fake_once(url, *, timeout):
        calls["n"] += 1
        return False, "ERROR: Repository not found."

    monkeypatch.setattr(pf, "_ls_remote_once", fake_once)
    ok, err, kind = asyncio.run(_ls_remote("x", attempts=3))
    assert ok is False
    assert kind == "access"
    assert calls["n"] == 1  # definitive → no retry


def test_ls_remote_success_first_try(monkeypatch):
    async def fake_once(url, *, timeout):
        return True, ""

    monkeypatch.setattr(pf, "_ls_remote_once", fake_once)
    ok, err, kind = asyncio.run(_ls_remote("x", attempts=3))
    assert ok is True
    assert kind == ""
