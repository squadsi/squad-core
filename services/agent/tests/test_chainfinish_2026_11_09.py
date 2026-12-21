"""2026-11-09 chainfinish: success-gate late-message hotfix (owner 12:30 'stop these
messages', acmeapp#102) + deploy guard ignores orphaned spec_generating (session 0ff087be).
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

# NOTE: no module-level DATABASE_URL (it would flip other modules' collection-time
# "no DB → skip" checks); db is only reached through monkeypatched helpers here.
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from reliability import dead_specgen  # noqa: E402
from v2 import request_anchor as ra  # noqa: E402
from v2.orchestration import gate_send_policy as gsp  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402

pytestmark = pytest.mark.unit

PR102 = "https://github.com/Acme/acmeapp/pull/102"
T_GATE = datetime(2026, 11, 9, 12, 9, 10, tzinfo=timezone.utc).timestamp()
T_SWEEP = datetime(2026, 11, 9, 12, 24, 30, tzinfo=timezone.utc).timestamp()
# The #102 request (its own thread) and Alex's NEWER running request in the same DM.
S102 = {"id": "5f902364-6cc0-4263-acc5-12e9ce8a433a", "phone": "alex", "channel": "slack",
        "chat_id": "D0B2XF1HEKC", "state": "completed",
        "data": {"anchor": {"channel": "slack", "chat_id": "D0B2XF1HEKC",
                            "root": "1794223596.881939", "msg_id": "1794223596.881939"}}}
NEWER = "e9efbf47-c81d-4a20-a2b0-64935aca0e46"

_FLAGS = ("SQ_GUARD_DEAD_SPECGEN_MIN",)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("SQ_SUCCESS_GATE_CI_WAIT_S", raising=False)
    monkeypatch.delenv("SQ_SUCCESS_GATE_NO_CI_GRACE_S", raising=False)
    for f in _FLAGS:
        monkeypatch.delenv(f, raising=False)
    import flags  # the store is unreachable in unit tests → code defaults
    monkeypatch.setattr(flags, "env_or_flag", lambda name, default, **k:
                        (os.getenv(name) or "").strip().lower() or default)


def _spec102():
    rec = {"status": sg.AWAITING_CI, "prs": [{"url": PR102, "project_id": "p"}],
           "started_at": T_GATE, "lang": "ar", "phone": "alex", "channel": "slack",
           "chat_id": "D0B2XF1HEKC"}
    return {"id": "spec_743ac0395e11436d", "session_id": S102["id"], "state": "completed",
            "tenant_id": "t_acad", "analysis": {"success_gate": rec}}


def _resolve(spec, *, merged=True, ci_state="none", now=T_SWEEP, session=S102, monkeypatch=None):
    out = {"sent": [], "bound": [], "updates": []}
    if monkeypatch is not None:
        monkeypatch.setattr(gsp, "session_of_spec", lambda s: session)

    async def _fetch(url):
        return {"state": ci_state, "failing": [], "pending": [], "passed": [],
                "pr_state": "closed" if merged else "open", "merged": merged}

    async def _send(ph, msg, ch, chat):
        out["sent"].append((ph, ch, chat, msg))
        out["bound"].append(ra.current_session_id())
    st = asyncio.run(sg.resolve_spec(
        spec, now=now, ci_fetch=_fetch, send=_send,
        update_spec=lambda sid, **kw: out["updates"].append(kw),
        upsert=lambda *a, **k: None, patch_headers=lambda prs, ok: None,
        autofix=lambda *a, **k: asyncio.sleep(0)))
    return st, out


# ── #102 replay ─────────────────────────────────────────────────────────────
def test_replay_102_late_no_ci_after_merge_sends_nothing(monkeypatch):
    st, out = _resolve(_spec102(), monkeypatch=monkeypatch)
    assert st == sg.NO_CI                                  # the gate record still resolves
    assert out["updates"][-1]["analysis"]["success_gate"]["status"] == sg.NO_CI
    assert out["sent"] == []                               # … but nobody is messaged


def test_replay_102_skip_merged_alone_is_enough(monkeypatch):
    st, out = _resolve(_spec102(), monkeypatch=monkeypatch)
    assert st == sg.NO_CI and out["sent"] == []


def test_replay_102_no_ci_off_alone_is_enough(monkeypatch):
    st, out = _resolve(_spec102(), monkeypatch=monkeypatch)
    assert st == sg.NO_CI and out["sent"] == []


def test_bound_session_resolves_to_its_anchor_not_the_newer_request(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: S102 if sid == S102["id"] else None)

    def _no_fallback(*a, **k):
        raise AssertionError(f"fallback 'newest session in chat' used (would pick {NEWER})")
    monkeypatch.setattr(db, "get_cursor", _no_fallback)

    async def _inside():
        ra.bind_session(S102["id"])
        s = ra.resolve_session_sync("alex", "slack", "D0B2XF1HEKC")
        return s, ra.resolve_for_send(s, "slack", "D0B2XF1HEKC")
    s, anchor = asyncio.run(_inside())
    assert s["id"] == S102["id"] and anchor["root"] == "1794223596.881939"


def test_no_session_or_no_anchor_means_no_send(monkeypatch):
    _, out = _resolve(_spec102(), session=None, monkeypatch=monkeypatch)
    assert out["sent"] == []
    _, out = _resolve(_spec102(), session={**S102, "data": {}}, monkeypatch=monkeypatch)
    assert out["sent"] == []


def test_verified_after_merge_is_silent_but_open_pr_still_told(monkeypatch):
    st, out = _resolve(_spec102(), ci_state="green", monkeypatch=monkeypatch)
    assert st == sg.VERIFIED and out["sent"] == []
    st, out = _resolve(_spec102(), ci_state="green", merged=False, monkeypatch=monkeypatch)
    assert st == sg.VERIFIED and len(out["sent"]) == 1 and out["bound"] == [S102["id"]]


def test_red_on_open_pr_still_sent_in_its_thread(monkeypatch):
    async def _fetch(url):
        return {"state": "red", "failing": ["build"], "pending": [], "passed": [],
                "pr_state": "open", "merged": False}
    monkeypatch.setattr(gsp, "session_of_spec", lambda s: S102)
    sent = []

    async def _send(ph, msg, ch, chat):
        sent.append(ra.current_session_id())
    st = asyncio.run(sg.resolve_spec(_spec102(), now=T_SWEEP, ci_fetch=_fetch, send=_send,
                                     update_spec=lambda *a, **k: None, upsert=lambda *a, **k: None,
                                     patch_headers=lambda *a: None,
                                     autofix=lambda *a, **k: asyncio.sleep(0)))
    assert st == sg.CI_RED and sent == [S102["id"]]


def test_all_prs_closed_pure():
    a, b = {"url": "a"}, {"url": "b"}
    assert gsp.all_prs_closed([a], {"a": {"merged": True}})
    assert gsp.all_prs_closed([a, b], {"a": {"merged": True}, "b": {"pr_state": "closed"}})
    assert not gsp.all_prs_closed([a, b], {"a": {"merged": True}, "b": {"pr_state": "open"}})
    assert not gsp.all_prs_closed([a], {})        # unknown = open
    assert not gsp.all_prs_closed([], {})


# ── deploy guard: orphaned spec_generating (0ff087be) ───────────────────────
NOW = datetime(2026, 11, 9, 13, 46, tzinfo=timezone.utc)
ZOMBIE = {"id": "0ff087be-4b9d-466e-9742-4d5a253d0bd7", "state": "spec_generating",
          "updated_at": datetime(2026, 11, 9, 12, 24, 48, tzinfo=timezone.utc)}


def _dead(row, *, cost=None, lock=False):
    return dead_specgen.is_dead(row, now=NOW, last_cost=lambda sid: cost, lock_held=lambda sid: lock)


def test_zombie_0ff087be_is_dead():
    assert _dead(ZOMBIE)


def test_live_signals_keep_it_running():
    assert not _dead({**ZOMBIE, "updated_at": NOW - timedelta(minutes=10)})
    assert not _dead(ZOMBIE, cost=NOW - timedelta(minutes=5))
    assert not _dead(ZOMBIE, lock=True)
    assert not _dead({**ZOMBIE, "state": "spec_executing_parallel"})
    assert not _dead({**ZOMBIE, "updated_at": None})


def test_unreadable_liveness_counts_as_running():
    def boom(sid):
        raise ConnectionError("redis down")
    assert not dead_specgen.is_dead(ZOMBIE, now=NOW, last_cost=lambda s: None, lock_held=boom)


def test_idle_minutes_floor(monkeypatch):
    monkeypatch.setenv("SQ_GUARD_DEAD_SPECGEN_MIN", "5")
    assert dead_specgen.idle_minutes() == 20
    monkeypatch.setenv("SQ_GUARD_DEAD_SPECGEN_MIN", "45")
    assert dead_specgen.idle_minutes() == 45


def _guard_db(rows_by_call):
    class _DB:
        def __init__(self):
            self.n = 0

        def fetch_all(self, sql, params=None):
            self.n += 1
            return rows_by_call[self.n - 1]
    return _DB()
