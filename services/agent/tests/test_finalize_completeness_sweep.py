"""test_finalize_completeness_sweep — 2026-06-23.

The finalize completeness gate re-runs todos left incomplete MID-DAG
(recovery only re-checks the LAST todo, so a stall/failure the head
advanced past — e.g. spec_c730f137a idx 1+2 — is otherwise shipped
missing). It is env-gated default-OFF and re-dispatches at most one todo
per pass, capped by SQ_MAX_ATTEMPTS_PER_TODO.

DB + kickoff are mocked; these pin the gate's decision logic.
"""
from __future__ import annotations

import asyncio
import os
from unittest import mock

import v2.orchestration.spec_pipeline as sp


class _FakeCur:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, *a, **k):
        return None

    def fetchall(self):
        return self._rows


class _FakeCtx:
    def __init__(self, rows):
        self._c = _FakeCur(rows)

    def __enter__(self):
        return self._c

    def __exit__(self, *a):
        return False


def _run(coro):
    return asyncio.run(coro)


def _noop_send(*a, **k):
    return None


def test_all_complete_no_redispatch():
    try:
        rows = [{"order_idx": 0, "status": "complete"},
                {"order_idx": 1, "status": "skipped"}]
        with mock.patch("db.get_cursor", return_value=_FakeCtx(rows)):
            n = _run(sp._retry_incomplete_before_finalize(
                session={"id": "s1", "data": {}}, spec={"id": "spec"}, wa_send=_noop_send,
            ))
        assert n == 0
    finally:
        pass


def test_over_budget_does_not_redispatch():
    os.environ["SQ_MAX_ATTEMPTS_PER_TODO"] = "3"
    try:
        rows = [{"order_idx": 1, "status": "failed"}]
        sess = {"id": "s1", "data": {"finalize_sweep_retries": {"1": 3}}}
        with mock.patch("db.get_cursor", return_value=_FakeCtx(rows)), \
             mock.patch("db.get_v2_session_by_id", return_value=sess):
            n = _run(sp._retry_incomplete_before_finalize(
                session=sess, spec={"id": "spec"}, wa_send=_noop_send,
            ))
        assert n == 0  # idx 1 already at the 3/3 cap → not re-dispatched
    finally:
        os.environ.pop("SQ_MAX_ATTEMPTS_PER_TODO", None)


def test_redispatches_lowest_incomplete_under_budget():
    try:
        rows = [{"order_idx": 0, "status": "complete"},
                {"order_idx": 1, "status": "planning"},   # stuck → re-run this
                {"order_idx": 2, "status": "failed"}]
        sess = {"id": "s1", "data": {}}
        kicked = {}

        async def _fake_kick(*, session, spec, idx, feedback, wa_send):
            kicked["idx"] = idx

        with mock.patch("db.get_cursor", return_value=_FakeCtx(rows)), \
             mock.patch("db.get_v2_session_by_id", return_value=sess), \
             mock.patch.object(sp, "session_manager"), \
             mock.patch("v2.orchestration.spec_pipeline_v2._kickoff_todo_v2", _fake_kick):
            n = _run(sp._retry_incomplete_before_finalize(
                session=sess, spec={"id": "spec"}, wa_send=_noop_send,
            ))
        assert n == 1
        assert kicked.get("idx") == 1   # lowest-idx incomplete, one per pass
    finally:
        pass
