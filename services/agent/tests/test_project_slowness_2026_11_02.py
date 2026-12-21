"""Project slowness fixes (2026-11-02, PROJECT-SLOWNESS-FORENSICS-2026-11-02.md).

#5a full slow-call command + builder process snapshot, #5b tighter cap for
non-test builds with the build check off, #5c red→green background probes
paused, #6a route truth once per PR head, #6b PR-ready notice at PR creation.
No DB, no network.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import time

import pytest

import exec_build_budget as ebb

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


def _run(coro):
    return asyncio.run(coro)


class _Log:
    def __init__(self):
        self.calls = []

    def info(self, event, **kw):
        self.calls.append((event, kw))

    warning = debug = info


# ── #5a: full command + process snapshot ────────────────────────────────

_BODY = "\n".join(f"    public int F{i}() => {i}; // padding padding padding" for i in range(80))
_HEREDOC_CMD = ("cd ACA.API; cat > Features/Q.cs <<'EOF'\n" + _BODY + "\nEOF\n"
                "cd .. && timeout 900 dotnet test ACA.Services.Tests -v q TOKEN=s3cr3t 2>&1 | tail -40")


def test_elide_heredoc_keeps_everything_after_the_terminator():
    out = ebb.elide_heredocs(_HEREDOC_CMD)
    assert "heredoc body elided: 80 lines" in out
    assert out.rstrip().endswith("2>&1 | tail -40")
    assert "\nEOF\ncd .. && timeout 900 dotnet test ACA.Services.Tests" in out
    assert len(out) < len(_HEREDOC_CMD) / 3


def test_elide_leaves_short_bodies_unterminated_and_herestrings_alone():
    short = "cat > a.txt <<EOF\nhi\nEOF\ndotnet build"
    assert ebb.elide_heredocs(short) == short
    unterminated = "cat <<EOF\n" + _BODY + "\ndotnet build"
    assert ebb.elide_heredocs(unterminated) == unterminated   # never hide the real command
    assert ebb.elide_heredocs("cat <<<'x' && dotnet build") == "cat <<<'x' && dotnet build"


def test_full_cmd_masks_secrets_and_keeps_the_tail_over_the_cap():
    s = ebb.full_cmd_for_log(_HEREDOC_CMD)
    assert "s3cr3t" not in s and "TOKEN=***" in s
    long_cmd = "echo " + "x" * 9000 + " && dotnet build acme.sln"
    capped = ebb.full_cmd_for_log(long_cmd)
    assert len(capped) <= ebb.CMD_LOG_CAP + 80
    assert capped.endswith("dotnet build acme.sln")


def test_timed_out_call_logs_full_command_and_snapshot(monkeypatch, tmp_path):
    monkeypatch.delenv("SQ_EXEC_SLOW_DETAIL_S", raising=False)
    fake = _Log()
    monkeypatch.setattr(ebb, "log", fake)

    class Res:
        timed_out, duration_s, returncode = True, 600.4, -15
        proc_snapshot = {"slow_mark_s": 120,
                         "at_slow": [{"pid": 9, "ppid": 1, "el_s": 120, "cpu_s": 200.0,
                                      "cmd": "dotnet test password=hunter2"}],
                         "at_kill": [{"pid": 10, "ppid": 9, "el_s": 300, "cpu_s": 560.5,
                                      "cmd": "dotnet exec testhost.dll"}]}
    assert ebb.after_builder_run(True, str(tmp_path), _HEREDOC_CMD, Res(), 600) is True
    ev, kw = [c for c in fake.calls if c[0] == "exec_build_budget.slow_call"][0]
    assert "dotnet test ACA.Services.Tests" in kw["cmd_full"]
    assert kw["procs_at_kill"] and "testhost.dll" in kw["procs_at_kill"][0]
    assert "hunter2" not in " ".join(kw["procs_at_slow"])
    assert kw["test"] is True and kw["slow_mark_s"] == 120


def test_slow_but_short_call_keeps_the_old_head_only_line(monkeypatch, tmp_path):
    fake = _Log()
    monkeypatch.setattr(ebb, "log", fake)

    class Res:
        timed_out, duration_s, returncode, proc_snapshot = False, 75.0, 0, {}
    ebb.after_builder_run(True, str(tmp_path), "dotnet build x.sln", Res(), 600)
    _, kw = fake.calls[-1]
    assert "cmd_full" not in kw          # 75 s < SQ_EXEC_SLOW_DETAIL_S (120)
    monkeypatch.setenv("SQ_EXEC_SLOW_DETAIL_S", "0")    # 0 = off even for long calls

    class Res2:
        timed_out, duration_s, returncode, proc_snapshot = False, 500.0, 0, {}
    ebb.after_builder_run(True, str(tmp_path), "dotnet build x.sln", Res2(), 600)
    assert "cmd_full" not in fake.calls[-1][1]


# ── #5b: tighter cap for non-test builds when the build check is off ──────

@pytest.mark.parametrize("cmd,want", [
    ("cd ACA.API && dotnet build -v q", 300),
    ("npx tsc --noEmit", 300),
    ("dotnet test ACA.Services.Tests", 600),
    ("dotnet build && dotnet test", 600),
    ("npm test", 600),
    ("python -m pytest -q", 1500),       # pytest alone is not build-class → untouched
])
def test_nocheck_cap(monkeypatch, cmd, want):
    for k in ("SQ_EXEC_BUILD_CAP_NOCHECK_S", "SQ_EXEC_BUILD_CAP_NO_PREFLIGHT_S"):
        monkeypatch.delenv(k, raising=False)
    assert ebb.effective_timeout(cmd, 1500, preflight_enabled=False) == want


def test_nocheck_cap_rollback_and_preflight_on(monkeypatch):
    monkeypatch.setenv("SQ_EXEC_BUILD_CAP_NOCHECK_S", "0")
    assert ebb.effective_timeout("dotnet build", 1500, preflight_enabled=False) == 600
    monkeypatch.delenv("SQ_EXEC_BUILD_CAP_NOCHECK_S")
    assert ebb.effective_timeout("dotnet build", 1500, preflight_enabled=True) == 1500
    assert ebb.effective_timeout("dotnet build", 1500, preflight_enabled=None) == 1500


# ── #5a builder side: the process tree at the slow mark / before the kill ──

def _runner(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACES_ROOT", str(tmp_path))
    monkeypatch.setenv("SQ_RUN_PIPE_GRACE_S", "1")
    path = REPO_ROOT / "services" / "builder" / "runner.py"
    spec = importlib.util.spec_from_file_location("s1356_builder_runner", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_builder_snapshots_slow_and_killed_command(monkeypatch, tmp_path):
    runner = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "SNAPSHOT_AT_S", 1.0)
    probe: dict = {}
    t0 = time.time()
    rc, out, err, timed_out, _, _ = _run(runner._run_shell(
        "sleep 30 | cat # TOKEN=abc123", timeout=3, probe=probe))
    assert timed_out and time.time() - t0 < 25
    assert probe["slow_mark_s"] == 1
    cmds = " ".join(p["cmd"] for p in probe["at_kill"])
    assert "sleep 30" in cmds and "abc123" not in cmds
    assert all({"pid", "ppid", "el_s", "cpu_s", "cmd"} <= set(p) for p in probe["at_slow"])


def test_builder_fast_command_has_no_snapshot(monkeypatch, tmp_path):
    runner = _runner(monkeypatch, tmp_path)
    probe: dict = {}
    rc, out, *_ = _run(runner._run_shell("echo hi", timeout=10, probe=probe))
    assert rc == 0 and out.strip() == "hi" and probe == {}
    # legacy callers (no probe) are untouched
    rc, out, *_ = _run(runner._run_shell("echo hi", timeout=10))
    assert rc == 0


def test_builder_client_carries_the_snapshot(monkeypatch):
    from integrations import builder_client as bc
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("SQ_BUILDER_TOKEN", "t")
    monkeypatch.setenv("SQ_BUILDER_ALLOW_ROOT_RUN", "true")

    class R:
        status_code = 200
        text = ""

        def json(self):
            return {"returncode": -15, "stdout": "", "stderr": "", "timed_out": True,
                    "duration_s": 600.2, "proc_snapshot": {"at_kill": [{"pid": 1}]}}
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    res = bc.run_sync("dotnet build", "/workspaces/x", 600)
    assert res.timed_out and res.proc_snapshot == {"at_kill": [{"pid": 1}]}


# ── #5c: red→green background probes paused ───────────────────────────────

def test_redgreen_probe_paused_by_default(monkeypatch):
    from v2 import behavioral_redgreen as br
    from v2.agents import redgreen_drain
    from v2.orchestration import spec_pipeline_v2 as sp
    br._PAUSED_LOGGED.clear()
    ran = []
    monkeypatch.setattr(sp, "_shadow_redgreen_blocking", lambda *a: ran.append(a))

    async def go():
        before = len(sp._REDGREEN_TASKS)
        sp._schedule_shadow_redgreen({"id": "spec_x"}, {}, {"ok": True}, "spec_x", 0)
        sp._schedule_shadow_redgreen({"id": "spec_x"}, {}, {"ok": True}, "spec_x", 1)
        await asyncio.sleep(0)
        assert len(sp._REDGREEN_TASKS) == before
        await redgreen_drain.drain(sp._REDGREEN_TASKS, "spec_x", timeout=1)   # nothing → no-op
    _run(go())
    assert ran == []
    assert list(br._PAUSED_LOGGED) == ["spec_x"]          # logged once per spec
    assert redgreen_drain.defer_cleanup_enabled() is False  # nothing will read the checkout


# ── #6a: route truth once per PR head ─────────────────────────────────────

def _rt_fixture(monkeypatch, *, with_pr: bool):
    from v2.contracts import route_truth as rt
    rt._ONCE.clear()
    calls = {"fetch": 0, "ctx": 0}

    def fake_fetch(key, ref, token):
        calls["fetch"] += 1
        return rt.extract_facts({})

    def fake_ctx(key, sha, token):
        calls["ctx"] += 1
        return {"files": {"a.cs"}, "base_sha": "base", "number": 7} if with_pr else None
    monkeypatch.setattr(rt, "fetch_repo_facts", fake_fetch)
    monkeypatch.setattr(rt, "pr_context", fake_ctx)
    rows = {"p1": {"id": "p1", "name": "api", "repos": {}, "default_branch": "main"}}
    kw = dict(spec_id="spec_rt", pr_targets=[{"project_id": "p1", "sha": "abc"}],
              token_for=lambda k: "tok", rows=rows)
    return rt, calls, kw


def test_route_truth_same_head_never_rescans(monkeypatch):
    rt, calls, kw = _rt_fixture(monkeypatch, with_pr=True)
    a = _run(rt.evaluate_for_targets(**kw))
    n = calls["fetch"]
    b = _run(rt.evaluate_for_targets(**kw))
    assert calls["fetch"] == n and a == b                 # served from the cache
    _run(rt.evaluate_for_targets(**kw, use_cache=False))  # an explicit re-check re-scans
    assert calls["fetch"] > n
    other = dict(kw, pr_targets=[{"project_id": "p1", "sha": "def"}])
    m = calls["fetch"]
    _run(rt.evaluate_for_targets(**other))                # a new head re-scans
    assert calls["fetch"] > m


def test_route_truth_without_pr_scope_is_not_cached(monkeypatch):
    rt, calls, kw = _rt_fixture(monkeypatch, with_pr=False)
    _run(rt.evaluate_for_targets(**kw))
    n = calls["fetch"]
    _run(rt.evaluate_for_targets(**kw))
    assert calls["fetch"] == 2 * n      # pre-PR answer (no scope) is never reused


def _cs_fixture(monkeypatch):
    from v2.contracts import contract_status as cs
    posted, rt_calls = [], []

    async def fake_post(**kw):
        posted.append(kw)
        return True

    async def fake_rt(spec_id, targets, legacy, log=None, fresh=False):
        rt_calls.append(fresh)
        return {}, None
    monkeypatch.setattr(cs, "post_commit_status", fake_post)
    monkeypatch.setattr(cs, "_route_truth", fake_rt)
    monkeypatch.setenv("SQ_ROUTE_TRUTH", "on")
    kw = dict(pr_targets=[{"project_id": "p1", "sha": "abc", "repo_full": "o/r", "github_token": "t"}],
              enforce_result={"resolved": True, "residual": []}, audit_catches=[],
              resolve_repo_token=None, spec_id="spec_cs")
    return cs, posted, rt_calls, kw


def test_pre_pr_publish_is_deferred_to_the_pr_head(monkeypatch):
    cs, posted, rt_calls, kw = _cs_fixture(monkeypatch)
    res = _run(cs.publish_spec_contract_statuses(**kw, pre_pr=True))
    assert res["state"] == "deferred" and posted == [] and rt_calls == []
    res = _run(cs.publish_spec_contract_statuses(**kw))          # the PR-head re-post
    assert res["written"] == 1 and rt_calls == [False]
    _run(cs.publish_spec_contract_statuses(**kw, all_check_runs=True))   # re-check: fresh scan
    assert rt_calls[-1] is True


def test_finalize_wrapper_marks_the_capture_publish_pre_pr():
    import inspect

    from v2.orchestration import spec_pipeline_v2 as sp
    assert "pre_pr=True" in inspect.getsource(sp._publish_contract_statuses)


# ── #6b: PR-ready notice at PR creation ───────────────────────────────────

def _session():
    return {"id": "sess1", "phone": "epic:12:98", "data": {}}


def test_pr_ready_early_sends_once(monkeypatch):
    from v2.orchestration import pr_ready_early as pre
    pre._MEM.clear()
    kicks, notes, saved = [], [], []

    async def notify(**kw):
        notes.append(kw)
        return 1
    s = _session()
    kw = dict(session=s, spec_id="spec_1", project_id="p1", project={"name": "V1"},
              pr_url="https://github.com/o/r/pull/66",
              kick=lambda ph, u: kicks.append((ph, u)) or True, notify=notify,
              persist=lambda sid, data: saved.append((sid, data)))
    out = _run(pre.on_pr_opened(**kw))
    assert out == {"kicked": True, "sent": 1}
    assert kicks == [("epic:12:98", "https://github.com/o/r/pull/66")]
    assert notes[0]["early"] is True and notes[0]["ms_rows"][0]["pr_url"].endswith("/66")
    assert saved == [("sess1", {pre.DATA_KEY: ["https://github.com/o/r/pull/66"]})]
    again = _run(pre.on_pr_opened(**kw))
    assert again.get("dup") and len(notes) == 1 and len(kicks) == 1
    # durable: a fresh process (empty memory) still sees the session marker
    pre._MEM.clear()
    assert _run(pre.on_pr_opened(**kw)).get("dup")


def test_finalize_never_repeats_an_early_pr(monkeypatch):
    from v2.orchestration import pr_ready_early as pre
    pre._MEM.clear()
    s = _session()
    s["data"][pre.DATA_KEY] = ["https://x/66"]
    rows = [{"pr_url": "https://x/66", "project_id": "p1"}, {"pr_url": "https://x/67", "project_id": "p2"}]
    calls = []

    async def notify(**kw):
        calls.append(kw)
        return 1
    n = _run(pre.finalize_notify(session=s, spec_id="spec_1", ms_rows=rows, projects={},
                                 build_gate={"status": "awaiting_ci"}, notify=notify))
    assert n == 2
    assert [r["pr_url"] for r in calls[0]["ms_rows"]] == ["https://x/67"] and not calls[0].get("followup")
    assert [r["pr_url"] for r in calls[1]["ms_rows"]] == ["https://x/66"] and calls[1]["followup"] is True


def _reviewer_env(monkeypatch, sent):
    import identity.reviewer_assignment as ra
    from v2.orchestration import pr_review_notify as prn
    monkeypatch.setattr(ra, "get_pr_notification_targets",
                        lambda pid, ws, tn, exclude_phone="": [
                            {"phone": "+rev", "role": "reviewer", "reason": "project_reviewer"}])
    import identity.resolver as res
    monkeypatch.setattr(res, "get_user", lambda ph: {"role": "owner", "name": "Alex"})

    async def fake_wa(phone, message, *a, **k):
        sent.append(message)
    return prn, dict(spec_id="spec_1", ms_rows=[{"pr_url": "https://x/1", "project_id": "p1"}],
                     projects={"p1": {"name": "V1"}}, wa_send=fake_wa,
                     get_spec=lambda sid: {"tenant_id": "t", "workspace_id": "w", "phone": "+o"})


def test_step_kick_on_pr_opened(monkeypatch):
    from initiatives import step_kick
    kicked = []
    monkeypatch.setattr(step_kick, "_kick", lambda phone, why: kicked.append((phone, why)) or True)
    assert step_kick.on_pr_opened("+9665", "https://x/1") is False      # direct spec: no project
    assert step_kick.on_pr_opened("epic:3:7", "") is False
    assert step_kick.on_pr_opened("epic:3:7", "https://x/1") is True
    assert kicked == [("epic:3:7", "pr:https://x/1")]


def test_after_pr_open_notifies_before_the_route_check(monkeypatch):
    from v2.orchestration import finalize_contracts as fc
    from v2.orchestration import pr_ready_early as pre
    order = []

    async def fake_early(**kw):
        order.append("notice")
        return {}

    async def fake_repost(**kw):
        order.append("repost:" + kw["pr_url"])
    monkeypatch.setattr(pre, "on_pr_opened", fake_early)
    monkeypatch.setattr(fc, "repost_contract_status_on_head", fake_repost)
    kw = dict(project_id="p1", project={}, branch="b", pr_url="https://x/1", spec_id="s",
              session={}, resolve_repo_full_and_token=None, log=None, fallback_sha="abc")
    _run(fc.after_pr_open(verdict={"audit_catches": []}, **kw))
    _run(fc.after_pr_open(verdict={}, **kw))          # no verdict captured → no re-post (as before)
    assert order == ["notice", "repost:https://x/1", "notice"]
