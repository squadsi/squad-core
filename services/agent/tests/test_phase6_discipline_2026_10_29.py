"""Phase 6 (2026-10-29) — our own discipline (Acme Funnels forensics §5.6).

19  nobody but the owner closes the owner's decisions: decision actor
    (security/decision_actor.py), the cursor stamp (db_rls), the DB guard
    (alembic 105), owner-signed ops tickets (security/owner_override.py), and
    "as the user" replays refused (click / decide / dispatcher / portal).
20  deploy safety (reliability/deploy_guard.py + the Deploy workflow gate).
21  Squad-team PRs outside a step are checked before handover (initiatives/ops_pr.py).
+   Sessions-page Kill records who / why and tells the session owner.
"""
from __future__ import annotations

import asyncio
import pathlib
import types

import pytest

from security import decision_actor as da

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_REPO = _AGENT.parents[1]


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def shell(monkeypatch):
    """This process is NOT the service (a shell / script)."""
    monkeypatch.setitem(da._SERVICE, "role", "")


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setitem(da._SERVICE, "role", "api")


@pytest.mark.decision_guard
def test_shell_has_no_actor_and_cannot_act_as_a_user(shell):
    assert da.current() == ""
    with pytest.raises(da.ReplayRefused):
        with da.as_owner("user_alex", "slack"):
            pass
    with pytest.raises(da.ReplayRefused):
        da.bind_request_owner("user_alex")
    with da.ops_ticket("ovr_1"):           # ops work is possible — the DB checks the ticket
        assert da.current() == "ops:ovr_1"


@pytest.mark.decision_guard
def test_stamp_only_on_decision_updates():
    assert da.touches_decision_status("UPDATE decision_log SET status = 'superseded' WHERE id=1")
    assert da.touches_decision_status(b"update decision_log set outcome='x'")
    assert not da.touches_decision_status("SELECT * FROM decision_log")
    assert not da.touches_decision_status("UPDATE v2_sessions SET state='x'")
    calls = []

    class Cur:
        def _sq_base_execute(self, q, p=None):
            calls.append((q, p))
    with da.ops_ticket("ovr_9"):
        da.stamp(Cur())
    assert calls == [("SELECT set_config('squad.actor', %s, true)", ("ops:ovr_9",))]


def test_shadow_cursor_stamps_before_a_decision_update():
    """The real stamp is proven against Postgres (phase6 proof, local PG): here,
    the cursor wiring itself."""
    import inspect

    import db_rls
    src = inspect.getsource(db_rls.ShadowCursor.execute)
    assert "touches_decision_status(query)" in src and ".stamp(self)" in src
    assert src.index(".stamp(self)") < src.index("super().execute")
    assert "def _sq_base_execute" in inspect.getsource(db_rls.ShadowCursor)


# ── 19: the DB guard (alembic 105) ────────────────────────────────────────

def _mig():
    import importlib.util
    p = _AGENT / "alembic" / "versions" / "105_owner_decision_guard.py"
    spec = importlib.util.spec_from_file_location("m105", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_migration_105_shape():
    m = _mig()
    assert m.revision == "105" and m.down_revision == "104"
    for sql in (m.DECISION_GUARD_FN, m.OVERRIDE_GUARD_FN, m.DECISION_GUARD_TRG,
                m.OVERRIDE_GUARD_TRG, m.INDEX, m.HEARTBEAT):
        assert "%" not in sql            # exec_driver_sql would format it
    fn = m.DECISION_GUARD_FN
    # owner / ops ticket / system / report / nothing
    for needle in ("left(actor, 6) = 'owner:'", "left(actor, 4) = 'ops:'",
                   "'owner_override.approved'", "(a.details -> 'decision_ids') @> to_jsonb(OLD.id)",
                   "(a.details ->> 'expires_at')::timestamptz > now()",
                   "an owner question is answered or closed only by the owner",
                   "only the owner approves or rejects", "decision.guard_would_block",
                   "'decision.status_change'", "RAISE EXCEPTION", "sq_guard_heartbeat",
                   "interval '15 minutes'", "actor := 'unarmed'", "OLD.status IS DISTINCT FROM 'proposed'"):
        assert needle in fn, needle
    assert "BEFORE UPDATE OF status ON decision_log" in m.DECISION_GUARD_TRG
    assert "BEFORE INSERT ON audit_log" in m.OVERRIDE_GUARD_TRG
    assert "NEW.actor := left(actor, 200)" in m.OVERRIDE_GUARD_FN


# ── 19: replays "as the user" are refused ─────────────────────────────────

@pytest.mark.decision_guard
def test_click_from_a_shell_is_refused_and_recorded(shell, monkeypatch):
    from chat import actions
    rec = []
    monkeypatch.setattr(da, "audit_replay_refused", lambda **kw: rec.append(kw))
    called = []

    async def _never(**kw):
        called.append(kw)
    monkeypatch.setattr(actions, "_click", _never)
    res = _run(actions.click(tenant_id="t", user_id="user_alex", action_id="ODb3QDR024By",
                             key="approve", channel="slack"))
    assert res.state == "replay_refused" and not res.ok and not called
    assert rec and rec[0]["user_id"] == "user_alex" and "ODb3QDR024By" in rec[0]["what"]


@pytest.mark.decision_guard
def test_click_in_the_service_runs_as_the_presser(service, monkeypatch):
    from chat import actions
    seen = []

    async def _fake(**kw):
        seen.append(da.current())
        return actions.ClickResult(True, "", "done")
    monkeypatch.setattr(actions, "_click", _fake)
    monkeypatch.setattr(actions.repo, "get_action", lambda aid: None)
    res = _run(actions.click(tenant_id="t", user_id="user_alex", action_id="a1", key="approve",
                             channel="telegram"))
    assert res.state == "done" and seen == ["owner:user_alex:telegram"]
    assert da.current() == "system"


@pytest.mark.decision_guard
def test_decide_from_a_shell_is_refused(shell, monkeypatch):
    from chat import actions
    monkeypatch.setattr(da, "audit_replay_refused", lambda **kw: None)
    res = _run(actions.decide("t", {"id": "a1", "kind": "checkin"}, {"id": "user_alex"},
                              key="approve", text="", channel="slack"))
    assert res.state == "replay_refused"


@pytest.mark.decision_guard
def test_dispatcher_refuses_a_replayed_command(shell, monkeypatch):
    from commands import dispatcher
    from commands.context import CommandContext
    ran = []

    async def handler(ctx):
        ran.append(da.current())
        from commands.result import CommandResult
        return CommandResult.ok("done")
    spec = types.SimpleNamespace(handler=handler, channels=None, scope="any", args=[],
                                 optional_args=[], freetext_param=None)
    actor = types.SimpleNamespace(user_id="user_alex", tenant_id="t")

    async def _resolve(*a, **k):
        return actor

    async def _scope(*a, **k):
        return True
    services = types.SimpleNamespace(auth=types.SimpleNamespace(resolve=_resolve,
                                                                has_scope=_scope))
    monkeypatch.setattr(dispatcher, "lookup", lambda name: spec)
    monkeypatch.setattr(dispatcher, "get_services", lambda: services)
    monkeypatch.setattr(da, "audit_replay_refused", lambda **kw: ran.append("audited"))
    ctx = CommandContext(tenant_id="t", user_id="user_alex", channel="slack")
    res = _run(dispatcher.dispatch("/fake", ctx))
    assert res.status == "denied" and ran == ["audited"]
    monkeypatch.setitem(da._SERVICE, "role", "api")
    res = _run(dispatcher.dispatch("/fake", ctx))
    assert res.status == "ok" and ran[-1] == "owner:user_alex:slack"


@pytest.mark.decision_guard
def test_portal_request_binds_the_member(service):
    import contextvars

    def _in_request():
        da.bind_request_owner("user_x", "portal")
        return da.current()
    assert contextvars.copy_context().run(_in_request) == "owner:user_x:portal"
    assert da.current() == "system"      # never leaks out of the request's context


# ── 19: owner-signed ops tickets ──────────────────────────────────────────

class _Audit:
    def __init__(self):
        self.rows = []

    def record(self, action, **kw):
        self.rows.append({"id": len(self.rows) + 1, "action": action, **kw,
                          "details": dict(kw.get("details") or {},
                                          tenant_id=kw.get("tenant_id") or "")})
        return len(self.rows)

    def find(self, action, *, target="", since_hours=72, limit=50):
        return [r for r in reversed(self.rows) if r["action"] == action
                and (not target or r.get("target") == target)][:limit]


@pytest.fixture
def audit(monkeypatch):
    from security import audit as audit_mod
    a = _Audit()
    monkeypatch.setattr(audit_mod, "record", a.record)
    monkeypatch.setattr(audit_mod, "find", a.find)
    return a


class _Cursor:
    def __init__(self, log):
        self.log = log

    def execute(self, q, p=None):
        self.log.append(q)

    def fetchone(self):
        return {"id": 1}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ── 20: deploy safety ─────────────────────────────────────────────────────

def _fake_runs(monkeypatch, steps=(), sessions=()):
    from reliability import deploy_guard as dg

    def fetch_all(sql, params=()):
        if "FROM epic_specs" in sql:
            return [dict(s) for s in steps]
        if "FROM v2_sessions" in sql:
            return [dict(s) for s in sessions]
        return []
    monkeypatch.setattr(dg._db(), "fetch_all", fetch_all)
    return dg


def test_readiness_idle_and_busy(audit, monkeypatch):
    dg = _fake_runs(monkeypatch)
    r = dg.readiness()
    assert r["ok"] and r["busy"] == []
    dg = _fake_runs(monkeypatch, steps=[{"id": 72, "status": "executing", "spec_id": "spec_x",
                                         "title": "compose proxy", "tenant_id": "t",
                                         "initiative_id": "ini_f", "created_by": "user_alex",
                                         "project": "Acme Funnels"}],
                    sessions=[{"id": "s1", "tenant_id": "t", "phone": "+1", "channel": "slack",
                               "state": "executing", "spec_id": "spec_x", "title": "dup"},
                              {"id": "s2", "tenant_id": "t", "phone": "+2", "channel": "slack",
                               "state": "spec_generating", "spec_id": "spec_y", "title": "report"}])
    r = dg.readiness()
    assert not r["ok"] and [x["id"] for x in r["busy"]] == ["72", "s2"]   # the step names its spec
    assert "step 72 (executing) Acme Funnels" in r["summary"]


def test_override_lets_the_deploy_through_and_is_recorded(audit, monkeypatch):
    from datetime import datetime, timedelta, timezone
    dg = _fake_runs(monkeypatch, sessions=[{"id": "s2", "tenant_id": "t", "phone": "+2",
                                            "channel": "slack", "state": "executing",
                                            "spec_id": "", "title": "report"}])
    exp = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
    audit.record(dg.OVERRIDE, actor="owner:user_alex:telegram", actor_name="Alex",
                 target="deploy", details={"expires_at": exp, "reason": "hotfix"})
    r = dg.readiness()
    assert r["ok"] and r["override"]["reason"] == "hotfix"
    out = dg.record_forced(sha="abc123", actor="gh", run_url="u")
    assert out["runs"] == 1
    row = audit.find(dg.FORCED)[0]
    assert row["details"]["runs"][0]["id"] == "s2"


def test_typed_override_row_without_owner_actor_does_not_count(audit, monkeypatch):
    from datetime import datetime, timedelta, timezone
    dg = _fake_runs(monkeypatch, sessions=[{"id": "s2", "tenant_id": "t", "phone": "+2",
                                            "channel": "slack", "state": "executing",
                                            "spec_id": "", "title": "r"}])
    exp = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
    audit.record(dg.OVERRIDE, actor="ops:claw", target="deploy", details={"expires_at": exp})
    assert not dg.readiness()["ok"]


def test_after_start_tells_each_owner_once(audit, monkeypatch):
    from chat import direct
    from initiatives import store
    dg = _fake_runs(monkeypatch)
    audit.record(dg.FORCED, actor="deploy:gh", target="abc",
                 details={"runs": [{"kind": "step", "id": "72", "tenant_id": "t",
                                    "owner": "user_alex", "title": "compose proxy",
                                    "project": "Acme Funnels"}]})
    claimed = set()
    monkeypatch.setattr(dg, "_claim", lambda rid: not (rid in claimed or claimed.add(rid)))
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "lang": "ar"})
    sent = []

    async def _send(t, u, en, ar, **kw):
        sent.append((u["id"], ar))
        return {"sent": True}
    monkeypatch.setattr(direct, "send_text", _send)
    assert _run(dg.after_start()) == 1
    assert _run(dg.after_start()) == 0          # another process / a second boot: nothing
    assert sent[0][0] == "user_alex" and "compose proxy" in sent[0][1] and "بيكمّل لحاله" in sent[0][1]


@pytest.mark.decision_guard
def test_deploy_override_command(service, audit, monkeypatch):
    import contextlib

    import db
    from commands.context import CommandContext
    from reliability import deploy_guard as dg
    _fake_runs(monkeypatch)
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "owner@example.com")  # the platform owner (not read from a local .env)
    log = []

    @contextlib.contextmanager
    def _cur():
        yield _Cursor(log)
    monkeypatch.setattr(db, "get_cursor", _cur)
    ctx = CommandContext(tenant_id="t", user_id="user_alex", channel="telegram")
    res = _run(dg.deploy_override_cmd(ctx, {"id": "u2", "email": "someone@x.example"},
                                      "30 hotfix", "en"))
    assert "Only the platform owner" in res.text and not audit.rows
    alex = {"id": "user_alex", "email": "owner@example.com", "name": "Alex"}
    res = _run(dg.deploy_override_cmd(ctx, alex, "30 hotfix", "en"))
    assert "own chat" in res.text and not audit.rows          # not inside his channel event
    with da.as_owner("user_alex", "telegram"):
        res = _run(dg.deploy_override_cmd(ctx, alex, "500 hotfix for the outage", "ar"))
    row = audit.find(dg.OVERRIDE)[0]
    assert row["details"]["minutes"] == dg.MAX_OVERRIDE_MIN and row["actor"].startswith("owner:")
    assert log and "set_config" in log[0] and "دقيقة" in res.text


def test_cli_for_the_eb_hook(audit, monkeypatch, capsys):
    dg = _fake_runs(monkeypatch)
    assert dg.main(["check", "abc"]) == 0 and '"ok": true' in capsys.readouterr().out.splitlines()[-1]
    dg = _fake_runs(monkeypatch, sessions=[{"id": "s2", "tenant_id": "t", "phone": "+2",
                                            "channel": "slack", "state": "executing",
                                            "spec_id": "", "title": "r"}])
    assert dg.main(["check", "abc"]) == 3 and '"ok": false' in capsys.readouterr().out
    assert dg.main([]) == 2


# ── 21: Squad-team PRs outside a step ─────────────────────────────────────

def test_ops_pr_detection(monkeypatch):
    from initiatives import ops_pr
    monkeypatch.setenv("SQ_SQUAD_BOT_LOGIN", "squadcodeai[bot]")   # squad-core: no default bot login
    monkeypatch.setattr(ops_pr, "from_pipeline", lambda url: url.endswith("/12"))
    bot = {"login": "squadcodeai[bot]"}
    assert ops_pr.is_ops_pr({"user": bot, "html_url": "https://github.com/o/funnelsfront/pull/7"})
    assert not ops_pr.is_ops_pr({"user": bot, "html_url": "https://github.com/o/r/pull/12"})
    assert not ops_pr.is_ops_pr({"user": {"login": "alex"}, "html_url": "x/pull/7"})


def test_ops_pr_webhook_registers_and_holds_paused_projects(monkeypatch):
    from initiatives import ops_pr
    monkeypatch.setenv("SQ_SQUAD_BOT_LOGIN", "squadcodeai[bot]")   # squad-core: no default bot login
    monkeypatch.setattr(ops_pr, "from_pipeline", lambda url: False)
    monkeypatch.setattr(ops_pr, "projects_for_repo",
                        lambda repo: [("t", "ini_live", "executing"), ("t", "ini_f", "paused")])
    regs = []
    monkeypatch.setattr(ops_pr, "register", lambda **kw: regs.append(kw) or "job1")
    payload = {"action": "opened", "repository": {"full_name": "o/funnelsfront"},
               "pull_request": {"user": {"login": "squadcodeai[bot]"},
                                "html_url": "https://github.com/o/funnelsfront/pull/7",
                                "head": {"ref": "squadcode/ds-fix", "sha": "abc"}}}
    assert _run(ops_pr.on_webhook(payload, signed=False)) == []      # unsigned: nothing
    assert _run(ops_pr.on_webhook(payload, signed=True)) == ["job1", "job1"]
    assert [r["run"] for r in regs] == [True, False]


def test_ops_pr_verdict():
    from initiatives import goal_run, ops_pr
    ok, why = ops_pr.verdict({"verdict": goal_run.PASSED}, {"ok": True, "ran": True,
                                                             "violations": []})
    assert ok and why == []
    ok, why = ops_pr.verdict({"verdict": goal_run.PASSED},
                             {"ok": False, "ran": True,
                              "violations": [{"check": "stylesheets",
                                              "en": "admin-colors.generated.css not loaded"}]})
    assert not ok and "admin-colors" in why[0]
    ok, why = ops_pr.verdict({"verdict": goal_run.FAILED, "reason": "boot: CORS"}, None)
    assert not ok and "FAILED" in why[0].upper()
    ok, why = ops_pr.verdict(None, None)
    assert not ok


def test_ops_pr_check_runs_the_pr_head_without_touching_the_goal_record(monkeypatch):
    from initiatives import design_check, design_inherit, design_sources, goal_run, ops_pr
    calls = {}

    async def _run_for(tid, ini, m, *, runner=None, heads=None, record=True):
        calls["run"] = (m["id"], heads, record)
        return {"verdict": goal_run.PASSED, "run_id": "r1"}

    async def _design(tid, ini, es, srcs, *, runner=None):
        calls["design"] = es["pr_urls"]
        return {"ok": False, "ran": True, "shots": ["https://x/s.png"],
                "violations": [{"check": "stylesheets", "en": "admin-colors not loaded"}]}
    monkeypatch.setattr(goal_run, "run_for_milestone", _run_for)
    monkeypatch.setattr(design_check, "check_step", _design)
    monkeypatch.setattr(design_inherit, "requirement", lambda t, i: [1])
    monkeypatch.setattr(design_sources, "resolve_for", lambda t, i, r, ini=None: [{"repo": "o/app"}])
    monkeypatch.setattr(ops_pr, "latest_goal", lambda t, i: {"id": 48, "title": "Goal 2",
                                                             "acceptance": ["a"]})
    url = "https://github.com/o/funnelsfront/pull/7"
    rec = _run(ops_pr.check("t", {"id": "ini_f", "name": "F"}, url, "squadcode/ds-fix"))
    assert calls["run"] == (48, {"o/funnelsfront": "squadcode/ds-fix"}, False)
    assert calls["design"] == [url] and not rec["ok"] and "design" in rec["reasons"][0]


def test_goal_run_heads_and_no_record(monkeypatch, tmp_path):
    from initiatives import goal_run, plan_store, store
    monkeypatch.setenv("SQ_GOAL_RUN_ROOT", str(tmp_path))
    monkeypatch.setattr(goal_run, "runs_root", lambda: str(tmp_path))
    monkeypatch.setattr(store, "initiative_repos",
                        lambda t, i, role=None: [{"project_id": "p1"}])
    monkeypatch.setattr(store._db(), "fetch_one",
                        lambda sql, p: {"repos": ["o/funnelsfront"], "default_branch": "main"})
    monkeypatch.setattr(store, "_github_names", lambda v: list(v))
    cloned = []
    monkeypatch.setattr(goal_run, "_clone", lambda gh, br, dest, tok: cloned.append((gh, br)))

    async def _exec(*a, **k):
        return {"verdict": goal_run.PASSED}
    monkeypatch.setattr(goal_run, "execute", _exec)
    monkeypatch.setattr(goal_run, "_upload_shots", lambda rec, prefix: None)
    import v2.epics.merge_watch as mw
    monkeypatch.setattr(mw, "_token_for", lambda gh: "")
    events = []
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: events.append(a))
    rec = _run(goal_run.run_for_milestone("t", {"id": "ini_f"}, {"id": 48, "epic_id": 9},
                                          heads={"o/funnelsfront": "squadcode/ds-fix"},
                                          record=False))
    assert cloned == [("o/funnelsfront", "squadcode/ds-fix")] and events == []
    assert rec["heads"] == {"o/funnelsfront": "squadcode/ds-fix"} and rec["run_id"].endswith("-ops")


# ── + Sessions-page Kill ──────────────────────────────────────────────────

def test_kill_records_who_and_tells_the_owner(audit, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.admin as admin
    import db
    from chat import direct, pending
    executed = []

    class Cur:
        def execute(self, q, p=None):
            executed.append((" ".join(q.split()), p))

        def fetchone(self):
            return {"id": "clar_880c", "tenant_id": "tenant_b83f", "phone": "+962",
                    "channel": "slack", "state_before": "clarifying"}

    import contextlib

    @contextlib.contextmanager
    def _cur():
        yield Cur()
    monkeypatch.setattr(db, "get_cursor", _cur)
    monkeypatch.setattr(db, "get_user", lambda uid: {"id": uid, "name": "Mohammad",
                                                     "email": "m@x.example"})
    import api.auth as auth
    monkeypatch.setattr(auth, "get_session", lambda tok: {"user_id": "user_m",
                                                          "tenant_id": "tenant_b83f"})
    monkeypatch.setattr(admin, "get_tenant_id_from_session", lambda r: "tenant_b83f")
    monkeypatch.setattr(pending, "resolve_user", lambda t, p, c: {"id": "user_sabaa"})
    sent = []

    async def _send(t, u, en, ar, **kw):
        sent.append((u["id"], ar))
        return {"sent": True}
    monkeypatch.setattr(direct, "send_text", _send)
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.verify_admin_token] = lambda: None
    c = TestClient(app)
    c.cookies.set("session", "tok")
    r = c.post("/api/sessions/clar_880c/kill", json={"reason": "duplicate request"},
               headers={"user-agent": "Mac Chrome", "cf-connecting-ip": "203.0.113.9"})
    assert r.status_code == 200 and r.json()["killed_by"]["name"] == "Mohammad"
    row = audit.find("session.killed")[0]
    d = row["details"]
    assert row["actor"] == "user_m" and d["ip"] == "203.0.113.9" and d["ua"] == "Mac Chrome"
    assert d["reason"] == "duplicate request" and d["state_before"] == "clarifying"
    assert any("killed_by" in q for q, _ in executed)
    assert sent and sent[0][0] == "user_sabaa" and "انلغت جلستك من Mohammad" in sent[0][1]


