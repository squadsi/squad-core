"""final request status at merge (owner decision
2026-10-21: SquadCode's responsibility ends at merge). No DB, no network."""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import MagicMock

import pytest

from addons import chat_profiles  # noqa: E402
from v2 import merged_final_state as mfs
from v2 import request_status as rs

pytestmark = pytest.mark.unit

URL1 = "https://github.com/Acme/app/pull/27"
URL2 = "https://github.com/Acme/app/pull/28"


class _Store:
    """In-memory v2_sessions/milestones/specs behind a fake db module."""

    def __init__(self, sessions, ms):
        self.sessions = sessions          # id -> row
        self.ms = ms                      # list of {session_id, pr_url, pr_branch}
        self.sql: list = []

    def fetch_all(self, sql, params=None):
        q = " ".join(sql.split())
        if q.startswith("SELECT DISTINCT session_id FROM milestones WHERE lower"):
            u = params[0]
            ids = {m["session_id"] for m in self.ms if mfs.norm_url(m["pr_url"]) == u}
            ids |= {sid for sid, s in self.sessions.items() if mfs.norm_url(s.get("pr_url") or "") == u}
            return [{"session_id": i} for i in ids]
        if "WHERE pr_branch" in q:
            return [{"session_id": m["session_id"]} for m in self.ms if m.get("pr_branch") == params[0]]
        if q.startswith("SELECT DISTINCT pr_url FROM milestones WHERE session_id"):
            return [{"pr_url": m["pr_url"]} for m in self.ms if m["session_id"] == params[0] and m["pr_url"]]
        return []

    def get_cursor(self):
        store = self

        class _C:
            row = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                q = " ".join(sql.split())
                store.sql.append((q, params))
                if q.startswith("SELECT * FROM v2_sessions"):
                    r = store.sessions.get(params[0])
                    self.row = json.loads(json.dumps(r)) if r else None
                elif "'{merge_final}'" in q:
                    d = store.sessions[params[1]].setdefault("data", {})
                    d["merge_final"] = json.loads(params[0])
                elif q.startswith("UPDATE v2_sessions SET state"):
                    store.sessions[params[0]]["state"] = "completed"

            def fetchone(self):
                return self.row

        return _C()


def _session(sid, phone="U1", channel="slack", state="completed", lang="en"):
    return {"id": sid, "phone": phone, "channel": channel, "chat_id": "C1", "tenant_id": "t1",
            "state": state, "pr_url": "",
            "data": {"anchor": {"channel": channel, "chat_id": "C1", "msg_id": "111.1",
                                "root": "111.1", "status": "done", "lang": lang}}}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("LOCAL_SHADOW_MODE", raising=False)
    sent, reacts = [], []

    def setup(sessions, ms, level="technical"):
        store = _Store(sessions, ms)
        fake = MagicMock()
        fake.fetch_all = store.fetch_all
        fake.get_cursor = store.get_cursor
        monkeypatch.setitem(sys.modules, "db", fake)
        import shared
        from v2 import audience

        async def _raw(phone, text, channel="whatsapp", chat_id=None, *, reply_to=None, session=None):
            sent.append({"to": phone, "text": text, "channel": channel, "reply_to": reply_to})
            return "ts"

        async def _set(anchor, status, *, recipient, channel, chat_id, session_id=None, force=False):
            reacts.append((session_id, status, force))
            return True

        monkeypatch.setattr(shared, "_wa_send_raw", _raw)
        monkeypatch.setattr(rs, "set_status", _set)
        monkeypatch.setattr(audience, "level_for", lambda p, t=None: level)
        return store

    return setup, sent, reacts


def _payload(url, number, merged=True, by="alice", pr_id=None, branch="squadcode/x"):
    return {"action": "closed", "number": number,
            "repository": {"full_name": "Acme/app"},
            "pull_request": {"id": pr_id or number * 1000, "number": number, "html_url": url,
                             "merged": merged, "merged_by": {"login": by} if merged else None,
                             "head": {"ref": branch}}}


def _run(p, **kw):
    return asyncio.run(mfs.handle_pull_request(p, **kw))


def test_open_session_is_closed_terminal_and_spec_completed(env):
    setup, sent, _ = env
    store = setup({"s1": _session("s1", state="executing")}, [{"session_id": "s1", "pr_url": URL1}])
    _run(_payload(URL1, 27))
    assert store.sessions["s1"]["state"] == "completed"
    assert any(q.startswith("UPDATE specs SET state = 'completed'") for q, _ in store.sql)


def test_bundled_sibling_milestones_share_one_pr(env):
    setup, sent, _ = env
    ms = [{"session_id": "s1", "pr_url": URL1}, {"session_id": "s1", "pr_url": URL1 + "/"}]
    setup({"s1": _session("s1")}, ms)
    assert _run(_payload(URL1, 27))[0]["decision"] == "final_merged"
    assert len(sent) == 1


def test_closed_unmerged_technical_warns_and_never_claims_done(env):
    setup, sent, reacts = env
    store = setup({"s1": _session("s1", state="executing", lang="ar")}, [{"session_id": "s1", "pr_url": URL1}])
    out = _run(_payload(URL1, 27, merged=False))
    assert out[0]["decision"] == "closed_unmerged"
    assert [s["text"] for s in sent] == ["⚠️ PR #27 انسكّر بلا merge"]
    assert reacts == [("s1", rs.ATTENTION, True)]
    assert store.sessions["s1"]["state"] == "executing"
    assert "final" not in store.sessions["s1"]["data"]["merge_final"]


def test_closed_unmerged_tech_support_reaction_only(env):
    setup, sent, reacts = env
    setup({"s1": _session("s1")}, [{"session_id": "s1", "pr_url": URL1}], level="non_technical")
    _run(_payload(URL1, 27, merged=False))
    assert sent == [] and reacts == [("s1", rs.ATTENTION, True)]


def test_replay_dedup_posts_once(env):
    setup, sent, reacts = env
    setup({"s1": _session("s1")}, [{"session_id": "s1", "pr_url": URL1}])
    _run(_payload(URL1, 27))
    out = _run(_payload(URL1, 27))
    assert out[0]["decision"] == "duplicate"
    assert len(sent) == 1 and len(reacts) == 1
    # closed-unmerged replay too
    setup({"s2": _session("s2")}, [{"session_id": "s2", "pr_url": URL2}])
    _run(_payload(URL2, 28, merged=False))
    _run(_payload(URL2, 28, merged=False))
    assert len(sent) == 2


def test_branch_fallback_and_unknown_pr(env):
    setup, sent, _ = env
    setup({"s1": _session("s1")}, [{"session_id": "s1", "pr_url": "", "pr_branch": "squadcode/abc"}])
    out = _run(_payload(URL1, 27, branch="squadcode/abc"))
    assert out and out[0]["session_id"] == "s1"
    assert _run(_payload("https://github.com/Acme/app/pull/99", 99, branch="feature/x")) == []


def test_merged_reaction_vocabulary_and_transition():
    assert chat_profiles.WHATSAPP["status_reactions"][rs.MERGED] == "🟣"
    assert chat_profiles.SLACK["status_reactions"][rs.MERGED] == "large_purple_circle"
    assert rs.MERGED in chat_profiles.TELEGRAM["status_reactions"]
    assert rs.allowed(rs.DONE, rs.MERGED)
    assert not rs.allowed(rs.MERGED, rs.WORKING)


def test_decide_is_pure_and_dedups():
    rec = {"number": 1, "repo": "a/b", "merged": True, "merged_by": "x"}
    d, mf = mfs.decide({}, [URL1], "1:closed:merged", URL1, rec)
    assert d == "final_merged"
    d2, _ = mfs.decide(mf, [URL1], "1:closed:merged", URL1, rec)
    assert d2 == "duplicate"


def test_multi_repo_labels():
    line = mfs.merged_line([{"number": 3, "repo": "o/web", "merged_by": "a"},
                            {"number": 9, "repo": "o/api", "merged_by": "a"}])
    assert line == "🟣 Merged — api#9, web#3 (by @a)"


def test_github_app_webhook_schedules_handler(monkeypatch):
    import hashlib
    import hmac

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.github_app as ga
    calls = []

    async def _h(payload, *, signed=True):
        calls.append((payload["action"], signed))
        return []

    monkeypatch.setattr(mfs, "handle_pull_request", _h)
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "s3")
    app = FastAPI()
    app.include_router(ga.router)
    body = json.dumps(_payload(URL1, 27)).encode()
    sig = "sha256=" + hmac.new(b"s3", body, hashlib.sha256).hexdigest()
    r = TestClient(app).post("/api/github/webhook", content=body,
                             headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": sig})
    assert r.status_code == 200
    assert calls == [("closed", True)]


@pytest.fixture(autouse=True)
def _owner_chat_minimal_off(monkeypatch):
    """sq-minicard (2026-11-22): these tests pin the previous owner output (owner-chat-minimal off)."""
