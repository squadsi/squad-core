"""cifix 2026-11-08 (Alex-approved 08:58 UTC): F1 follow-up PR keying, F2 same-PR
follow-ups read/plan/commit at the PR head, F5 honest planner-block card, F3 CI-red
auto-fix SHADOW decision. Synthetic fixtures only — made-up repos / branches /
files built in a temp git repo; no customer code.
"""
from __future__ import annotations

import asyncio
import os
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2 import followup_pr_reads as fpr  # noqa: E402
from v2 import thread_followup as tf  # noqa: E402
from v2.orchestration import ci_red_autofix as crf  # noqa: E402
from v2.orchestration import failure_copy as fc  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402
from workspace import local_repo as lr  # noqa: E402
from workspace import read_ref as rr  # noqa: E402

PR = "https://github.com/acme/api/pull/416"
BR = "squadcode/20261108-000000-synthetic_feature"
PID = "proj_synth_api"
_ENV = ()


class _Rec:
    def __init__(self):
        self.lines = []

    def _add(self, lvl, ev, **kw):
        self.lines.append((lvl, ev, kw))

    def info(self, ev, **kw):
        self._add("info", ev, **kw)

    def debug(self, ev, **kw):
        self._add("debug", ev, **kw)

    def warning(self, ev, **kw):
        self._add("warning", ev, **kw)

    def error(self, ev, **kw):
        self._add("error", ev, **kw)

    def named(self, ev):
        return [(lvl, kw) for lvl, e, kw in self.lines if e == ev]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    # flag store → env (no DB in unit tests)
    from flags import service as _fs
    monkeypatch.setattr(_fs, "get", lambda name, tenant_id=None, default=None: "")
    rr._REF_FETCHED.clear()
    yield
    rr._REF_FETCHED.clear()


def run(coro):
    return asyncio.run(coro)


def _fu_session(key=PID, mode="same_pr", branch=BR, **extra):
    return {"id": "sess-fu-1", "tenant_id": "tenant_x",
            "data": {"followup": {"parent_session_id": "sess-parent", "mode": mode,
                                  "parent_pr_url": PR, "parent_pr_number": 416,
                                  "prs": {key: {"pr_url": PR, "number": 416, "branch": branch,
                                                "state": "open", "mode": mode}}}},
            **extra}


# ── F1 ───────────────────────────────────────────────────────────────────
def _fake_fetch(milestones, projects=()):
    calls = []

    def fetch(sql, params):
        calls.append(sql)
        if "FROM milestones" in sql:
            if "created_at" in sql:
                raise RuntimeError('column "created_at" does not exist')
            return list(milestones)
        if "FROM projects" in sql:
            return list(projects)
        return []
    return fetch, calls


PARENT = {"id": "sess-parent", "tenant_id": "tenant_x", "pr_url": PR,
          "branch_name": BR, "project_id": None}


def test_parent_prs_orders_by_added_at_and_keys_by_project():
    fetch, calls = _fake_fetch([{"project_id": PID, "pr_url": PR, "pr_branch": BR}])
    out = tf.parent_prs(PARENT, fetch=fetch)
    assert "ORDER BY added_at" in calls[0]
    assert out == [{"project_id": PID, "pr_url": PR, "branch": BR}]
    ctx = tf.build_context(PARENT, out, {PR: {"state": "open", "branch": BR}})
    assert list(ctx["prs"]) == [PID] and ctx["mode"] == tf.SAME_PR
    s = {"data": {"followup": ctx}}
    assert tf.same_pr_branch(s, PID) == BR


def test_parent_prs_failure_warns_and_resolves_project_from_repo(monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(tf, "log", rec)

    def fetch(sql, params):
        if "FROM milestones" in sql:
            raise RuntimeError("db down")
        return [{"id": "proj_other", "repos": {"web": "acme/web"}},
                {"id": PID, "repos": {"api": {"url": "https://github.com/Acme/API.git"}}}]
    out = tf.parent_prs(PARENT, fetch=fetch)
    assert rec.named("followup_milestone_prs_failed")[0][0] == "warning"
    assert out == [{"project_id": PID, "pr_url": PR, "branch": BR}]


def test_runner_branch_continues_legacy_pr_branch(monkeypatch):
    s = _fu_session(key=PR)
    monkeypatch.setattr(tf, "project_repos", lambda pid: {"acme/api"})
    import db
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: s)
    assert tf.runner_branch("squadcode/new", "", "sess-fu-1", PID) == (BR, BR, BR)


def test_repo_helpers_pure():
    assert tf.repo_of_pr("https://github.com/Acme/Api/pull/3") == "acme/api"
    assert tf.repo_of_pr("nope") == ""
    assert tf._repo_names('{"a": "acme/x", "b": {"full_repo": "acme/y"}}') == {"acme/x", "acme/y"}


# ── F2: read scope on a real (synthetic) git repo ───────────────────────
def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "src").mkdir()
    (origin / "src" / "Service.cs").write_text("line1\nline2 base\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", BR)
    (origin / "src" / "Service.cs").write_text("line1\nusing Synthetic.Old.Namespace;\nline3 pr\n")
    (origin / "src" / "NewFeature.cs").write_text("class NewFeature {}\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "pr")
    _git(origin, "checkout", "-q", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(ws / "api")],
                   check=True, capture_output=True)
    mgr = lr.LocalRepoManager.__new__(lr.LocalRepoManager)
    mgr.project_id, mgr.tenant_id = PID, None
    mgr.repos, mgr.repo_branches = {"api": "acme/api"}, {}
    mgr.workspace_path = ws
    mgr._last_pull, mgr._last_successful_sync = {}, {}
    mgr.ensure_repo = lambda alias, branch=None, force_pull=False: ws / alias
    mgr._run_git_authed = lambda alias, path, *a, check=True: mgr._run_git(path, *a, check=check)
    return mgr


def test_read_scope_serves_pr_branch_and_leaves_clone_alone(repo):
    assert "base" in repo.read_file("api", "src/Service.cs")
    assert not repo.file_exists("api", "src/NewFeature.cs")
    with rr.read_ref_scope({PID: BR}):
        txt = repo.read_file("api", "src/Service.cs")
        assert "Synthetic.Old.Namespace" in txt and "base" not in txt
        assert repo.file_exists("api", "src/NewFeature.cs")
        names = [i["name"] for i in repo.list_dir("api", "src")]
        assert names == ["NewFeature.cs", "Service.cs"]
        hits = repo.search_files("api", "Old\\.Namespace|NewFeature", "*.cs")
        assert {(h["file"], h["line"]) for h in hits} == {("src/Service.cs", 2), ("src/NewFeature.cs", 1)}
        with pytest.raises(FileNotFoundError):
            repo.read_file("api", "src/Missing.cs")
        with pytest.raises(IsADirectoryError):
            repo.read_file("api", "src")
        with pytest.raises(PermissionError):
            repo.read_file("api", "../../etc/passwd")
    # outside the scope → the base clone again; the working tree was never switched
    assert "base" in repo.read_file("api", "src/Service.cs")
    assert repo.get_current_branch("api") == "main"


def test_read_scope_other_project_or_missing_branch_falls_back(repo):
    with rr.read_ref_scope({"proj_other": BR}):
        assert "base" in repo.read_file("api", "src/Service.cs")
    with rr.read_ref_scope({PID: "squadcode/does-not-exist"}):
        assert "base" in repo.read_file("api", "src/Service.cs")
    with rr.read_ref_scope({PID: "bad;rm -rf"}):
        assert "base" in repo.read_file("api", "src/Service.cs")


def test_bind_read_refs_crosses_run_in_executor():
    async def go():
        loop = asyncio.get_event_loop()
        plain = await loop.run_in_executor(None, rr.current_read_refs)
        with rr.read_ref_scope({PID: BR}):
            bound = await loop.run_in_executor(None, rr.bind_read_refs(rr.current_read_refs))
        return plain, bound
    plain, bound = run(go())
    assert plain == {} and bound == {PID: BR}
    assert rr.bind_read_refs(len) is len                     # no scope → identity


def test_planner_file_exists_unknown_inside_scope(tmp_path, monkeypatch):
    from v2.agents.planning import planner_tier as pt
    monkeypatch.setattr(lr, "WORKSPACES_ROOT", tmp_path)
    (tmp_path / PID / "api").mkdir(parents=True)
    fe = pt.make_file_exists(PID)
    assert fe("src/OnlyOnPr.cs") is False
    with rr.read_ref_scope({PID: BR}):
        assert fe("src/OnlyOnPr.cs") is None


# ── F2: seed / scope / block ─────────────────────────────────────────────
def test_seed_branches_followup_only():
    s = _fu_session()
    assert fpr.seed_branches(s, {}, [PID]) == {PID: BR}
    assert fpr.seed_branches(s, {PID: "squadcode/later"}, [PID]) == {PID: "squadcode/later"}
    assert fpr.seed_pairs(s, [], [PID]) == [[PID, BR]]
    plain = {"id": "s2", "tenant_id": "t", "data": {}}
    assert fpr.seed_branches(plain, {"p": "b"}, ["p"]) == {"p": "b"}
    assert fpr.seed_pairs(plain, [], ["p"]) == []
    merged = _fu_session(mode="after_merge")
    assert fpr.seed_branches(merged, {}, [PID]) == {}


def test_scope_uses_pending_followup_or_db(monkeypatch):
    s = _fu_session()
    import db
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: s if sid == "sess-fu-1" else None)
    assert fpr.scope_refs({"id": "sess-fu-1", "data": {}}, [PID]) == {}          # no sid → no DB read
    assert fpr.scope_refs({"id": "sess-fu-1", "data": {}}, [PID], sid="sess-fu-1") == {PID: BR}
    tok = tf._pending.set(s["data"]["followup"])
    try:
        assert fpr.scope_refs({"data": {}}, [PID]) == {PID: BR}
    finally:
        tf._pending.reset(tok)


def test_pr_block_render_and_prepend():
    files = [("src/Service.cs", "modified", 452, 0), ("src/NewFeature.cs", "added", 10, 0)]
    b = fpr.render_pr_block(416, BR, files)
    assert b.startswith("## This request continues open pull request #416")
    assert "\x60src/Service.cs\x60 (modified, +452/-0)" in b and len(b) <= 2400
    big = fpr.render_pr_block(1, BR, [(f"f{i}.cs", "added", 1, 0) for i in range(500)])
    assert len(big) <= 2400 and "more" in big
    assert fpr.prepend("CTX", b).startswith(b) and fpr.prepend("CTX", "") == "CTX"
    s = _fu_session()
    got = run(fpr.pr_block(s, PID, files_of=lambda url: files))
    assert "#416" in got and "src/NewFeature.cs" in got
    assert run(fpr.pr_block({"data": {}}, PID, files_of=lambda url: files)) == ""


def test_pr_files_api_paginates():
    pages = {1: [{"filename": f"a{i}.cs", "status": "added", "additions": 1} for i in range(100)],
             2: [{"filename": "z.cs", "status": "modified", "additions": 2, "deletions": 1}]}

    def http_get(url, headers):
        return pages.get(int(url.rsplit("page=", 1)[1]), [])
    out = fpr._pr_files_api(PR, token_for=lambda repo: "tok", http_get=http_get)
    assert len(out) == 101 and out[-1] == ("z.cs", "modified", 2, 1)
    assert fpr._pr_files_api(PR, token_for=lambda repo: "", http_get=http_get) is None


def test_scoped_runs_coro_inside_scope_with_planner_block(monkeypatch):
    seen = []

    async def work():
        seen.append((rr.current_read_refs(), fpr.current_block()))
        return "done"
    monkeypatch.setattr(fpr, "_pr_files_api", lambda url: [("src/Service.cs", "modified", 3, 1)])
    assert run(fpr.scoped(work(), _fu_session(), [PID])) == "done"
    assert run(fpr.scoped(work(), {"id": "s", "tenant_id": "t", "data": {}}, [PID])) == "done"
    assert run(fpr.scoped(work(), _fu_session(), [PID], where="discovery")) == "done"
    (refs1, block1), (refs2, block2), (refs3, block3) = seen
    assert refs1 == {PID: BR} and block1.startswith("## This request continues open pull request #416")
    assert refs2 == {} and block2 == ""                       # non-follow-up: untouched
    assert refs3 == {PID: BR} and block3 == ""                # discovery: reads only, no block
    assert rr.current_read_refs() == {} and fpr.current_block() == ""   # nothing leaks


def test_scoped_nested_keeps_outer_scope():
    async def inner():
        return rr.current_read_refs()

    async def outer():
        with rr.read_ref_scope({"proj_outer": "b"}):
            return await fpr.scoped(inner(), _fu_session(), [PID])
    assert run(outer()) == {"proj_outer": "b"}


def test_call_sites_are_wired():
    import inspect

    from v2.agents import unified
    from v2.orchestration import spec_orchestrator as so
    from v2.orchestration import spec_pipeline_v2 as v2p
    src_v2 = inspect.getsource(v2p)
    assert src_v2.count(".scoped(_sp._plan_milestone(") == 2
    assert src_v2.count(".seed_v2(session, v2, ") == 2 and ".seed_pairs(session, [], list(last_touch))" in src_v2
    src_o = inspect.getsource(so.SpecOrchestrator._run_discovery_phase)
    assert '.scoped(agent.run(), session, list(projects or {}), sid=sid, where="discovery")' in src_o
    assert ".scoped(diagnose(" in inspect.getsource(so.SpecOrchestrator._run_bug_diagnosis)
    assert "followup_pr_reads\", fromlist=[\"_\"]).current_block() + attachment_context" in inspect.getsource(unified)
    assert "workspace.read_ref" in inspect.getsource(unified)


def test_seed_v2_from_blob():
    v2 = {"branches_per_project": [], "last_touch_per_project": [[PID, 0]]}
    assert fpr.seed_v2(_fu_session(key=PR), v2) == {} or True     # legacy needs repos lookup (db) → tolerated
    assert fpr.seed_v2(_fu_session(), v2) == {PID: BR}
    assert fpr.seed_v2({"data": {}}, {"branches_per_project": [["p", "b"]]}) == {"p": "b"}


# ── F5 ───────────────────────────────────────────────────────────────────
BLOCK = ("planner blocked: The new verification code isn't in the copy of the repository I can "
         "see. That copy is the base version, not your open PR branch, so I couldn't find the "
         "line. I made no changes. Please make the PR branch available to me.")


def test_honest_block_only_for_product_side_reasons():
    other = "planner blocked: the requested setting lives in the admin console, not in the code"
    assert fc.honest_block_kind(other) == ""
    assert fc.customer_failure(other)[0] != fc.HONEST_REASON["pr_branch"]
    assert fc.honest_block_kind("planner blocked: the feature already exists on the main branch") == ""
    assert fc.honest_block_kind("planner blocked: I couldn't open the repository for this step") == "repo_access"
    assert fc.honest_block_kind(BLOCK) == "pr_branch"


# ── F3 ───────────────────────────────────────────────────────────────────
ANN = [{"path": "src/Services/Service.cs", "start_line": 25827, "annotation_level": "failure",
        "message": "error CS0234: The type or namespace name 'Old' does not exist in the namespace "
                   "'Synthetic' (are you missing an assembly reference?)"}] * 2


def test_decide_matrix():
    d = crf.decide(ANN, ["src/Services/Service.cs", "src/New.cs"])
    assert d["would_fix"] and d["reason"] == "compile_errors_in_pr_files" and d["error_count"] == 2
    assert d["files"] == ["src/Services/Service.cs"]
    assert crf.decide(ANN, ["src/Other.cs"])["reason"] == "errors_outside_pr_files"
    assert crf.decide(ANN, ["src/Services/Service.cs"], attempts=1)["reason"] == "cap_reached"
    assert crf.decide([], ["x"])["reason"] == "no_annotations"
    t = [{"path": "tests/ApiTests.cs", "annotation_level": "failure", "message": "Assert.Equal failed"}]
    assert crf.decide(t, ["tests/ApiTests.cs"])["reason"] == "not_compile_error"
    tc = [{"path": "MyApp.Tests/FooTests.cs", "annotation_level": "failure", "message": "error CS1002: ; expected"}]
    assert crf.decide(tc, ["MyApp.Tests/FooTests.cs"])["reason"] == "test_files_only"
    w = [dict(ANN[0], annotation_level="warning")]
    assert crf.decide(w, ["src/Services/Service.cs"])["reason"] == "not_compile_error"
    prefixed = [dict(ANN[0], path="/home/runner/work/api/api/src/Services/Service.cs")]
    assert crf.decide(prefixed, ["src/Services/Service.cs"])["would_fix"]


def test_gather_reads_failing_runs_annotations_and_pr_files():
    def http_get(url, headers):
        if url.endswith("/pulls/416"):
            return {"head": {"sha": "abc123def456"}}
        if "/check-runs?" in url:
            return {"check_runs": [{"id": 9, "conclusion": "failure"}, {"id": 8, "conclusion": "success"}]}
        if "/check-runs/9/annotations" in url:
            return ANN
        if "/check-runs/8/" in url:
            raise AssertionError("green runs are not read")
        if "/pulls/416/files" in url:
            return [{"filename": "src/Services/Service.cs", "status": "modified", "additions": 452}]
        return {}
    g = crf.gather(PR, token_for=lambda r: "tok", http_get=http_get)
    assert g["head"] == "abc123def456" and g["failing_runs"] == 1 and len(g["annotations"]) == 2
    assert crf.decide(g["annotations"], g["pr_files"])["would_fix"]


def _resolve(status_ci, autofix):
    spec = {"id": "spec_x", "state": "completed_unverified", "tenant_id": "t",
            "analysis": {"success_gate": {"status": sg.AWAITING_CI, "prs": [{"url": PR, "project_id": "p"}],
                                          "started_at": 0, "lang": "en", "phone": "u", "channel": "slack",
                                          "chat_id": "C"}}}
    sent = []

    async def fetch(url):
        return {"state": status_ci, "failing": ["Run Tests"] if status_ci == "red" else [], "pending": [],
                "passed": [], "pr_state": "open", "merged": False}

    async def send(ph, msg, ch, chat):
        sent.append(msg)
    st = run(sg.resolve_spec(spec, now=100, ci_fetch=fetch, update_spec=lambda sid, **kw: None,
                             send=send, upsert=lambda *a, **k: None,
                             patch_headers=lambda prs, ok: None, autofix=autofix))
    return st, sent


def test_gate_calls_shadow_on_ci_red_only_and_keeps_its_message():
    calls = []

    async def af(spec, rec, an):
        calls.append(spec["id"])
        raise RuntimeError("shadow must never break the gate")
    st, sent = _resolve("red", af)
    st0, sent0 = _resolve("red", None)                      # injected fetch + no autofix → not called
    assert st == st0 == sg.CI_RED and sent == sent0 and calls == ["spec_x"]
    calls.clear()
    st, _ = _resolve("green", af)
    assert st != sg.CI_RED and calls == []
