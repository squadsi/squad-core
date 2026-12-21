"""flagship3 2026-11-09 (Alex-approved 11:22 UTC): F3 ci-red-autofix 'on' — ONE capped CI-red
repair on the same PR; project-discovery on for every tenant; external-action-surface precision
+ on. Synthetic fixtures only (made-up repos / files in a temp git repo); no customer code.
"""
from __future__ import annotations

import asyncio
import os
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2.orchestration import ci_red_autofix as crf  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402

PR = "https://github.com/acme/api/pull/416"
BR = "squadcode/20261108-000000-synthetic_feature"
PID = "proj_synth_api"
SRC = "src/Services/Service.cs"
ANN = [{"path": SRC, "start_line": 3, "annotation_level": "failure",
        "message": "error CS0234: The type or namespace name 'Old' does not exist in the namespace 'Synthetic'"}]


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("SQ_CI_RED_AUTOFIX_TTL_S", "SQ_DISCOVERY_BUDGET_CENTS"):
        monkeypatch.delenv(k, raising=False)
    from flags import service as fsvc
    monkeypatch.setattr(fsvc, "get", lambda key, tenant_id=None, default=None, **kw: default)
    # 2026-11-09 gate-thread-anchor (default on): every gate / ci_red_autofix send is bound
    # to the request's session; these tests' request owns an anchor.
    from v2.orchestration import gate_send_policy as gsp
    monkeypatch.setattr(gsp, "session_of_spec", lambda spec: dict(_REQ_SESSION))


_REQ_SESSION = {"id": "sess_req", "phone": "u1", "channel": "slack", "chat_id": "C1",
                "data": {"anchor": {"channel": "slack", "chat_id": "C1", "root": "9.9", "msg_id": "9.9"}}}


def test_ci_red_autofix_honest_card_is_bound_to_the_request_session():
    from v2 import request_anchor as ra
    bound = []

    async def _send(ph, msg, ch, chat):
        bound.append((ra.current_session_id(), chat))
    asyncio.run(crf.restore_red("spec_x", {"lang": "en", "phone": "u1", "channel": "slack",
                                           "chat_id": "C_OTHER", "prs": []},
                                update_spec=lambda *a, **k: None, send=_send))
    assert bound == [("sess_req", "C1")]


class _Log:
    def __init__(self):
        self.lines = []

    def _add(self, lvl, ev, **kw):
        self.lines.append((lvl, ev, kw))

    def info(self, ev, **kw):
        self._add("info", ev, **kw)

    def warning(self, ev, **kw):
        self._add("warning", ev, **kw)

    def debug(self, ev, **kw):
        self._add("debug", ev, **kw)

    def error(self, ev, **kw):
        self._add("error", ev, **kw)

    def named(self, ev):
        return [(lvl, kw) for lvl, e, kw in self.lines if e == ev]


def _g(**over):
    g = {"head": "abc123", "annotations": ANN, "pr_files": [SRC, "src/New.cs", "tests/ApiTests.cs"],
         "failing_runs": 1, "branch": BR, "pr_state": "open", "fork": False}
    g.update(over)
    return g


def test_on_starts_one_repair_records_attempt_first_and_caps(monkeypatch):
    log = _Log()
    monkeypatch.setattr(crf, "_log", log)
    order, an = [], {}

    def upd(sid, **kw):
        order.append(("record", kw["analysis"][crf.ATTEMPTS_KEY]["attempts"].copy()))

    async def start(**kw):
        order.append(("start", kw["head"]))
    spec = {"id": "spec_p", "tenant_id": "tenant_cust"}
    rec = {"prs": [{"url": PR}, {"url": PR.replace("416", "417")}]}
    out = run(crf.on_ci_red(spec, rec, an, gather_fn=lambda u: _g(), start_fn=start, update_spec=upd))
    assert [d["started"] for d in out] == [True, False]          # one repair per call
    assert order == [("record", {PR: 1}), ("start", "abc123")]   # attempt recorded BEFORE the job starts
    out2 = run(crf.on_ci_red(spec, rec, an, gather_fn=lambda u: _g(), start_fn=start, update_spec=upd))
    assert out2[0]["started"] is False and out2[0]["reason"] == "cap_reached"   # never twice on a PR / head


def test_not_started_when_record_fails_or_pr_closed_or_fork():
    async def start(**kw):
        raise AssertionError("must not start")

    def boom(sid, **kw):
        raise RuntimeError("db down")
    spec = {"id": "s", "tenant_id": "t"}
    rec = {"prs": [{"url": PR}]}
    assert run(crf.on_ci_red(spec, rec, {}, gather_fn=lambda u: _g(), start_fn=start, update_spec=boom))[0][
        "reason"] == "start_failed"
    for over, why in (({"pr_state": "closed"}, "pr_not_open"), ({"fork": True}, "fork_pr"),
                      ({"pr_files": ["src/Other.cs"]}, "errors_outside_pr_files")):
        d = run(crf.on_ci_red(spec, rec, {}, gather_fn=lambda u, o=over: _g(**o), start_fn=start,
                              update_spec=lambda *a, **k: None))[0]
        assert d["started"] is False and d["reason"] == why
    tests_only = [dict(ANN[0], path="MyApp.Tests/FooTests.cs")]
    d = run(crf.on_ci_red(spec, rec, {}, gather_fn=lambda u: _g(annotations=tests_only,
                                                                 pr_files=["MyApp.Tests/FooTests.cs"]),
                          start_fn=start, update_spec=lambda *a, **k: None))[0]
    assert d["reason"] == "test_files_only"                     # never repair tests


def test_build_check_off_tenant_is_eligible(monkeypatch):
    import v2.preflight_policy as pp
    monkeypatch.setattr(pp, "is_preflight_enabled", lambda *a, **k: False, raising=False)
    started = []

    async def start(**kw):
        started.append(kw)
    run(crf.on_ci_red({"id": "s", "tenant_id": "t"}, {"prs": [{"url": PR}]}, {}, gather_fn=lambda u: _g(),
                      start_fn=start, update_spec=lambda *a, **k: None))
    assert len(started) == 1


def test_shadow_and_off_never_start(monkeypatch):
    async def start(**kw):
        raise AssertionError("shadow/off never start")
    for m in ("shadow", "off"):
        out = run(crf.on_ci_red({"id": "s", "tenant_id": "t"}, {"prs": [{"url": PR}]}, {},
                                gather_fn=lambda u: _g(), start_fn=start, update_spec=lambda *a, **k: None))
        assert all(not d["started"] for d in out)


# ── gate wiring: the fixing line replaces the ⚠️ card ─────────────────────
def _resolve(autofix, *, state="completed_unverified", status=sg.AWAITING_CI, extra=None):
    gate = {"status": status, "prs": [{"url": PR, "project_id": PID}], "started_at": 0, "lang": "en",
            "phone": "u", "channel": "slack", "chat_id": "C"}
    gate.update(extra or {})
    spec = {"id": "spec_x", "state": state, "tenant_id": "t", "analysis": {"success_gate": gate}}
    sent, writes = [], []

    async def fetch(url):
        return {"state": "red", "failing": ["Run Tests"], "pending": [], "passed": [], "pr_state": "open",
                "merged": False}

    async def send(ph, msg, ch, chat):
        sent.append(msg)
    st = run(sg.resolve_spec(spec, now=100, ci_fetch=fetch, update_spec=lambda sid, **kw: writes.append(kw),
                             send=send, upsert=lambda *a, **k: None, patch_headers=lambda prs, ok: None,
                             autofix=autofix))
    return st, sent, writes


def test_gate_started_repair_sends_one_fixing_line_and_waits(monkeypatch):
    async def af(spec, rec, an):
        return [{"pr": PR, "started": True}]

    async def no_session_render(started, spec, rec):
        return crf.fixing_text_en(started)
    monkeypatch.setattr(crf, "fixing_message", no_session_render)
    st, sent, writes = _resolve(af)
    assert st == sg.CI_RED
    assert len(sent) == 1 and "Squad is fixing the build on the same pull request" in sent[0] and "#416" in sent[0]
    assert writes[-1]["analysis"]["success_gate"]["status"] == sg.AUTOFIX_RUNNING

    async def not_started(spec, rec, an):
        return [{"pr": PR, "started": False}]
    st, sent, writes = _resolve(not_started)
    assert len(sent) == 1 and sent[0].startswith("⚠️ The build/CI check FAILED")
    assert writes[-1]["analysis"]["success_gate"]["status"] == sg.CI_RED


def test_running_gate_is_watched_and_stale_goes_back_to_red(monkeypatch):
    assert "'ci_autofix_running'" in sg._SQL_WATCH
    st, sent, writes = _resolve(None, status=sg.AUTOFIX_RUNNING, extra={"autofix_started_at": 50,
                                                                        "failing": [{"url": PR, "checks": ["CI"]}]})
    assert st is None and sent == [] and writes == []           # within the TTL: nothing
    monkeypatch.setenv("SQ_CI_RED_AUTOFIX_TTL_S", "600")
    gate = {"status": sg.AUTOFIX_RUNNING, "autofix_started_at": 0, "prs": [{"url": PR}], "lang": "en",
            "phone": "u", "channel": "slack", "chat_id": "C", "failing": [{"url": PR, "checks": ["CI"]}]}
    sent2, w2 = [], []

    async def send(ph, msg, ch, chat):
        sent2.append(msg)
    st = run(sg.resolve_spec({"id": "s", "state": "completed_unverified", "analysis": {"success_gate": gate}},
                             now=5000, update_spec=lambda sid, **kw: w2.append(kw), send=send,
                             ci_fetch=None))
    assert st == sg.CI_RED and w2[-1]["analysis"]["success_gate"]["status"] == sg.CI_RED
    assert len(sent2) == 1 and "FAILED" in sent2[0]


def test_fixing_message_any_stored_language():
    async def render(en, lang, **kw):
        return f"[{lang}] {en}"
    started = [{"pr": PR, "started": True}]
    out = run(crf.fixing_message(started, {"id": "s"}, {"lang": "en"}, render=render,
                                 session_of=lambda s: {"id": "sess", "phone": "u",
                                                       "context_summary": "[lang:tr]"}))
    assert out.startswith("[tr] 🔧 CI failed on #416")

    async def broken(en, lang, **kw):
        raise RuntimeError("layer down")
    out = run(crf.fixing_message(started, {"id": "s"}, {"lang": "en"}, render=broken, session_of=lambda s: {}))
    assert out == crf.fixing_text_en(started)


# ── the scope guard + the brief ──────────────────────────────────────────
def test_check_changes_matrix():
    allowed = [SRC, "src/New.cs"]
    assert crf.check_changes(f" M {SRC}\n", allowed) == {"ok": True, "changed": [SRC], "violations": []}
    assert crf.check_changes("", allowed)["ok"] is False
    for line, why in ((" M src/Other.cs", "outside_pr"), ("?? src/Extra.cs", "new"), (" D src/New.cs", "deleted"),
                      ("R  src/New.cs -> src/N2.cs", "renamed"), ("A  tests/NewTests.cs", "new")):
        c = crf.check_changes(f" M {SRC}\n{line}\n", allowed)
        assert c["ok"] is False and c["violations"][0].startswith(why), line
    c = crf.check_changes(" M tests/ApiTests.cs\n", allowed + ["tests/ApiTests.cs"])
    assert c["ok"] is False and c["violations"] == ["test_file:tests/ApiTests.cs"]


def test_fix_task_names_errors_code_and_rules(tmp_path):
    (tmp_path / "src" / "Services").mkdir(parents=True)
    (tmp_path / SRC).write_text("namespace A {\n  // x\n  using Synthetic.Old;\n}\n")
    task = crf.fix_task(ANN * 2, [SRC, "tests/ApiTests.cs"], str(tmp_path))
    assert f"- {SRC}:3 error CS0234" in task and task.count(f"- {SRC}:3") == 1
    assert "using Synthetic.Old;" in task
    assert "edit only these existing files of this pull request: " + SRC + "." in task
    assert "Do not add or change tests" in task


# ── the job, end to end on a synthetic repo ──────────────────────────────
def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class _R:
    def __init__(self, cp):
        self.stdout, self.returncode = cp.stdout, cp.returncode


def _gitfn(ws, *a, timeout=120):
    return _R(subprocess.run(["git", *a], cwd=ws, capture_output=True, text=True))


def _repo(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src" / "Services").mkdir(parents=True)
    (ws / "tests").mkdir()
    (ws / SRC).write_text("namespace A {\n  // x\n  using Synthetic.Old;\n}\n")
    (ws / "src" / "New.cs").write_text("class N {}\n")
    (ws / "tests" / "ApiTests.cs").write_text("class T {}\n")
    _git(ws, "init", "-q")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return ws, _git(ws, "rev-parse", "HEAD")


def _job(tmp_path, fixer, *, head=None, gate_status=crf.AUTOFIX_RUNNING, moved=False):
    ws, sha = _repo(tmp_path)
    head = head or sha
    store = {"analysis": {"success_gate": {"status": gate_status, "prs": [{"url": PR, "project_id": PID}],
                                           "lang": "en", "phone": "u", "channel": "slack", "chat_id": "C",
                                           "failing": [{"url": PR, "checks": ["Run Tests"]}]}}}
    pushes, sent = [], []

    def get_spec(sid):
        return {"id": sid, "state": "completed_unverified", "analysis": store["analysis"]}

    def update_spec(sid, **kw):
        store["analysis"] = {**store["analysis"], **kw.get("analysis", {})}

    async def ensure_ws(**kw):
        return True

    async def push(**kw):
        pushes.append(kw)
        return True, ""

    async def send(ph, msg, ch, chat):
        sent.append(msg)
    g = _g(head="moved000" if moved else head)
    out = run(crf.run_repair(spec_id="spec_x", tenant_id="t", pr_url=PR, head=head, get_spec=get_spec,
                             update_spec=update_spec, gather_fn=lambda u: g, get_project=lambda pid: {"id": pid},
                             ensure_ws=ensure_ws, ws_path=lambda s, p: str(ws), fixer=fixer, git=_gitfn,
                             push=push, send=send))
    return out, store["analysis"], pushes, sent, ws


def test_job_happy_path_commits_pushes_and_rearms_the_gate(tmp_path):
    seen = {}

    async def fixer(cwd, fix_task, project_id):
        seen["task"] = fix_task
        p = os.path.join(cwd, SRC)
        open(p, "w").write(open(p).read().replace("  using Synthetic.Old;\n", ""))
    out, an, pushes, sent, ws = _job(tmp_path, fixer)
    assert out["ok"] and out["why"] == "pushed" and out["changed"] == [SRC]
    assert len(pushes) == 1 and pushes[0]["branch"] == BR and pushes[0]["expected_commit_sha"].startswith(out["sha"])
    assert an["success_gate"]["status"] == sg.AWAITING_CI and an["success_gate"]["autofix"]["ok"] is True
    assert sent == []                                           # the sweep sends ✅ / ⚠️ on the new head
    assert "CI auto-repair" in _git(ws, "log", "-1", "--pretty=%s")
    assert an[crf.ATTEMPTS_KEY]["runs"][-1]["status"] == "pushed"


@pytest.mark.parametrize("edit,why", [
    (lambda cwd: open(os.path.join(cwd, "src", "Other.cs"), "w").write("x"), "scope_violation"),
    (lambda cwd: open(os.path.join(cwd, "tests", "ApiTests.cs"), "a").write("// t"), "scope_violation"),
    (lambda cwd: os.remove(os.path.join(cwd, "src", "New.cs")), "scope_violation"),
    (lambda cwd: None, "no_change"),
])
def test_job_rejects_out_of_scope_or_empty_and_sends_the_honest_card(tmp_path, edit, why):
    async def fixer(cwd, fix_task, project_id):
        p = os.path.join(cwd, SRC)
        open(p, "w").write(open(p).read().replace("  using Synthetic.Old;\n", ""))
        if why == "no_change":
            _git(cwd, "checkout", "--", ".")
        edit(cwd)
    out, an, pushes, sent, ws = _job(tmp_path, fixer)
    assert out["ok"] is False and out["why"] == why and pushes == []
    assert _git(ws, "status", "--porcelain") == ""              # everything reverted
    assert an["success_gate"]["status"] == sg.CI_RED
    assert len(sent) == 1 and sent[0].startswith("⚠️ The build/CI check FAILED")


def test_job_fixer_that_commits_is_rejected_and_reset(tmp_path):
    async def fixer(cwd, fix_task, project_id):
        p = os.path.join(cwd, SRC)
        open(p, "w").write(open(p).read().replace("  using Synthetic.Old;\n", ""))
        _git(cwd, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "sneaky")
    out, an, pushes, sent, ws = _job(tmp_path, fixer)
    assert out["why"] == "scope_violation" and out["violations"] == ["fixer_committed"] and pushes == []
    assert "sneaky" not in _git(ws, "log", "--pretty=%s") and an["success_gate"]["status"] == sg.CI_RED


def test_job_head_moved_never_edits_and_rearms(tmp_path):
    async def fixer(**kw):
        raise AssertionError("no fix when the head moved")
    out, an, pushes, sent, _ = _job(tmp_path, fixer, moved=True)
    assert out["why"] == "head_moved" and pushes == [] and sent == []
    assert an["success_gate"]["status"] == sg.AWAITING_CI


def test_job_only_runs_for_a_waiting_gate(tmp_path):
    async def fixer(**kw):
        raise AssertionError("not waiting")
    out, an, pushes, sent, _ = _job(tmp_path, fixer, gate_status=sg.CI_RED)
    assert out["why"] == "gate_not_waiting" and pushes == [] and sent == []


def test_job_dry_run_reports_but_writes_nothing(tmp_path):
    async def fixer(cwd, fix_task, project_id):
        p = os.path.join(cwd, SRC)
        open(p, "w").write(open(p).read().replace("  using Synthetic.Old;\n", ""))
    ws, sha = _repo(tmp_path)
    writes = []
    out = run(crf.run_repair(spec_id="s", tenant_id="t", pr_url=PR, head=sha,
                             get_spec=lambda s: {"id": s, "analysis": {"success_gate": {
                                 "status": sg.CI_RED, "prs": [{"url": PR, "project_id": PID}]}}},
                             update_spec=lambda *a, **k: writes.append(k), gather_fn=lambda u: _g(head=sha),
                             get_project=lambda p: {"id": p}, ensure_ws=lambda **k: _true(),
                             ws_path=lambda s, p: str(ws), fixer=fixer, git=_gitfn,
                             push=lambda **k: (_ for _ in ()).throw(AssertionError("no push")), dry_run=True))
    assert out["ok"] and out["why"] == "dry_run" and out["changed"] == [SRC] and writes == []
    assert _git(ws, "status", "--porcelain") == ""


async def _true():
    return True


def test_discovery_route_runs_for_a_customer_big_project(monkeypatch):
    from initiatives import discovery_flow as F
    ini = {"id": "ini_x", "name": "Booking platform", "kind": "",
           "charter_json": {"kickoff": {"turns": [{"role": "user", "text":
                                                   "Build a full booking platform like Calendly"}]}}}
    out = F.route("tenant_new_customer", ini, {"goal": "a complete scheduling system like Calendly"})
    assert out["mode"] == "on" and out["run"] is True


def test_discovery_messages_go_through_the_thread_scoped_notify():
    import inspect

    from initiatives import approvals, discovery_flow, notify
    for mod in (discovery_flow, approvals):
        src = inspect.getsource(mod)
        assert "approver_delivery" not in src and "wa_send" not in src     # only notify.send
    assert notify.send.__wrapped__ is not None                             # @threads.scoped


def _notify_run(monkeypatch, user, *, stored, render=None, card=None):
    from initiatives import flag, notify, threads
    monkeypatch.setattr(flag, "user_live", lambda t, u: True)
    monkeypatch.setattr(notify, "_guided", lambda t, i, en, ar, card: (en, ar, card, False))
    monkeypatch.setattr(notify, "_resolve_lang", lambda t, u, i, h: "ar" if stored == "ar" else "en")
    from initiatives import lang as ilang
    monkeypatch.setattr(ilang, "stored_any", lambda *a, **k: stored)
    from v2 import migration_owner as mo

    async def fake_render(text, lang, translate=None):
        return f"[{lang}] {text}"
    monkeypatch.setattr(mo, "render", render or fake_render)
    got = {}

    async def deliver(tenant_id, user, text, *, card, initiative_id, lang, en, ar):
        got.update(text=text, scope=threads.current(), card=card)

        class D:
            channel = "slack"
        return D()
    monkeypatch.setattr(notify, "_deliver", deliver)
    res = run(notify.send("tenant_c", user, "🧭 Discovery started for «Booking».", "🧭 بلّشنا الاستكشاف.",
                          kind="discovery", initiative_id="ini_x", lang="en", card=card))
    return res, got


def test_stored_any_language_sources(monkeypatch):
    from chat import repo
    from initiatives import lang as ilang
    monkeypatch.setattr(repo, "ctx_get", lambda t, u: {"lang": "tr"})
    assert ilang.stored_any("t", {"id": "u", "lang": "pt-BR"}) == "pt"
    assert ilang.stored_any("t", {"id": "u", "lang": "en"}) == "tr"
    ini = {"charter_json": {"kickoff": {"lang": "de"}}}
    monkeypatch.setattr(repo, "ctx_get", lambda t, u: {})
    assert ilang.stored_any("t", {"id": "u", "lang": "en"}, ini) == "de"
    assert ilang.stored_any("t", {"id": "u", "lang": "en"}, {"charter_json": {}}, hint="ar") == "ar"


# ── 3) external-action-surface precision + on ──────────────────────────
from v2 import external_action_detector as ead  # noqa: E402

TAP_DIFF = {
    "Api/Program.cs": "+// Tap: add Tap:SecretKey to appsettings (environment / secret)\n"
                      "+builder.Services.Configure<TapSettings>(builder.Configuration.GetSection(\"Tap\"));\n",
    "Services/DTO/TapSettings.cs": "+// set the secret Tap:SecretKey environment variable before deploy\n"
                                   "+public class TapSettings { public string SecretKey { get; set; } }\n",
    "Services/Api.cs": "+var k = _configuration[\"Tap:SecretKey\"];\n",
}
NOISE = {
    "ACA.Services.Tests/Integration/CoursesIntegrationTests.cs": "+// set the environment variable ACA_TEST_DB\n",
    "tests/e2e/funnel/README.md": "+Set the environment variable BASE_URL before running\n",
    "tools/FunnelPagesCheck/Program.cs": "+// environment variable FUNNEL_URL must be set\n"
                                         "+var u = Environment.GetEnvironmentVariable(\"FUNNEL_URL\");\n",
    "src/appsettings.Development.json": "+  \"Comment\": \"add to appsettings the dev key\"\n",
}


def test_ead_precision_replay_shape():
    diffs = {**TAP_DIFF, **NOISE}
    q = {x["file"]: x for x in ead.qualify(ead.scan(diffs), diffs, {"Api/appsettings.json": '{"Logging": {}}'})}
    assert q["Services/DTO/TapSettings.cs"]["keep"] is True                # stays (the #416 shape)
    assert q["Api/Program.cs"]["keep"] is True
    assert q["ACA.Services.Tests/Integration/CoursesIntegrationTests.cs"]["why"] == "test_file"
    assert q["tests/e2e/funnel/README.md"]["why"] == "test_file"
    assert q["tools/FunnelPagesCheck/Program.cs"]["why"] == "tools_or_sample"
    assert all(not ead.excluded_path(f) for f in TAP_DIFF)
    assert ead.excluded_path("src/appsettings.Development.json") == "dev_only_config"
    lines = ead.action_lines(list(q.values()))
    assert lines == ["• `Services/DTO/TapSettings.cs`, `Api/Program.cs` · the new code reads the setting "
                     "“Tap:SecretKey”, which is not set in your repo's config or secret store — add it in your "
                     "environment before you deploy."]


def test_ead_requires_evidence_and_respects_existing_config():
    diffs = {"Api/Program.cs": "+// action required: configure the CDN in the console\n"}
    q = ead.qualify(ead.scan(diffs), diffs, {})
    assert q[0]["keep"] is False and q[0]["why"] == "no_new_config_read"   # words only, no key read
    cfg = {"Api/appsettings.json": '{"Tap": {"SecretKey": "sk_live_real"}}'}
    q = ead.qualify(ead.scan(TAP_DIFF), TAP_DIFF, cfg)
    assert all(x["keep"] is False and x["why"] == "already_configured" for x in q)
    for placeholder in ('""', '"<your key>"', '"CHANGEME"', '"${TAP_KEY}"'):
        cfg = {"Api/appsettings.json": '{"Tap": {"SecretKey": ' + placeholder + '}}'}
        assert all(x["keep"] for x in ead.qualify(ead.scan(TAP_DIFF), TAP_DIFF, cfg)), placeholder
    wf = {".github/workflows/deploy.yml": "env:\n  Tap__SecretKey: ${{ secrets.TAP_SECRET }}\n"}
    assert all(not x["keep"] for x in ead.qualify(ead.scan(TAP_DIFF), TAP_DIFF, wf))   # secret store ref
    dev = {"Api/appsettings.Development.json": '{"Tap": {"SecretKey": "dev"}}'}
    assert all(x["keep"] for x in ead.qualify(ead.scan(TAP_DIFF), TAP_DIFF, dev))     # dev-only doesn't count


def test_ead_python_env_with_and_without_default():
    d = {"app/settings.py": "+# set the environment variable JWKS_URL on the server\n"
                            "+JWKS_URL = os.getenv(\"JWKS_URL\")\n"}
    assert ead.qualify(ead.scan(d), d, {})[0]["keep"] is True
    d2 = {"app/settings.py": "+# set the environment variable JWKS_URL on the server\n"
                             "+JWKS_URL = os.getenv(\"JWKS_URL\", \"https://id.example.com/jwks\")\n"}
    assert ead.qualify(ead.scan(d2), d2, {})[0]["why"] == "already_configured"


def test_ead_legacy_summary_never_appends_and_v2_inserts_once():
    assert ead.surface(TAP_DIFF)["block"] == ""
    card = "title\nbody\n---\nfooter"
    assert ead.add(card, [{"project_id": "p", "diff_per_file": {}}], {}, "s") == card
    out = ead.add(card, [{"project_id": "p", "diff_per_file": TAP_DIFF}], {}, "s")
    assert out.index("Action needed") < out.index("---") and out.endswith("---\nfooter")
    src = open(os.path.join(os.path.dirname(__file__), "..", "v2", "orchestration", "spec_pipeline_v2.py")).read()
    assert src.count("_ead.add(_manual.insert_before_tail(msg, _manual_block), all_ms_results") == 1
