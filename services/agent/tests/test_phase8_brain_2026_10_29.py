"""Phase 8B (2026-10-29) — Squad's code brain: Atlas · code graph · vibe files.

Every test pins a defect found in prod on 10-29:
  * skip rule was a SUBSTRING test → src/app/views/admin/funnel-builder/** (Main App)
    never indexed ("build" ⊂ "funnel-builder");
  * a delta whose changed files were all > 100 KB (v1API ReportsService.cs) returned
    "no effective changes" → atlas never saw it, SHA stuck 1 commit behind;
  * the SHA was stamped BEFORE the atlas pass → a killed pass claimed freshness;
  * line-shifted symbols re-summarised + re-embedded (15–40 min passes, watchdog kills);
  * no heartbeat inside one big file → false "stuck for 40 min" kills;
  * graphify built lazily in an ephemeral clone the agent never had → 0 runs in 14 d;
  * vibe "fresh" label came from the row's updated_at, not the code commit;
  * merge/push webhooks matched only 'owner/repo' string repos and main/master;
  * nothing measured reads/writes of these subsystems; Ops had no probe.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))


# ─────────────────────────────── skip rule ────────────────────────────────

def test_funnel_builder_and_builder_named_code_are_indexed_now():
    from indexer.scanner import SKIP_PATHS
    from indexer.skip_paths import is_skipped, legacy_is_skipped
    fb = "src/app/views/admin/funnel-builder/funnel-canvas/funnel-canvas.component.ts"
    assert legacy_is_skipped(fb, SKIP_PATHS) is True          # the prod bug
    assert is_skipped(fb, SKIP_PATHS) is False
    for p in ["src/app/vendors/vendors.component.ts", "Services/DistributionService.cs",
              "src/rebuild-cache.ts", "Models/TargetGroups.cs", ".github/workflows/ci.yml"]:
        assert is_skipped(p, SKIP_PATHS) is False, p
    for p in ["dist/main.js", "a/build/x.js", "node_modules/x/i.js", "web/jquery.min.js",
              "package-lock.json", "API/obj/project.assets.json", ".git/config", "x\\build\\y.cs"]:
        assert is_skipped(p, SKIP_PATHS) is True, p


def test_scanner_and_atlas_lane_use_the_shape_rule():
    src = (_AGENT / "indexer" / "scanner.py").read_text()
    assert "any(skip in rel_path for skip in SKIP_PATHS)" not in src
    lane = (_AGENT / "indexer" / "atlas_lane.py").read_text()
    assert "any(s in rel for s in skip_paths)" not in lane


# ─────────────────────────────── coverage heal ─────────────────────────────

def test_coverage_gap_is_capped_and_stable():
    from indexer import coverage
    add, missing = coverage.gap(["b.ts", "a.ts", "c.ts", "x.ts"], {"x.ts"}, already=["c.ts"], limit=1)
    assert (add, missing) == (["a.ts"], 2)


def test_coverage_reconcile_heals_files_the_index_never_got(tmp_path, monkeypatch):
    from indexer import coverage
    from indexer.scanner import CODE_EXTS, INFRA_FILENAMES, MAX_FILE_SIZE, SKIP_PATHS
    (tmp_path / "src/app/views/admin/funnel-builder").mkdir(parents=True)
    (tmp_path / "src/app/views/admin/funnel-builder/list.component.ts").write_text("x")
    (tmp_path / "src/app/a.ts").write_text("x")
    (tmp_path / "node_modules/z").mkdir(parents=True)
    (tmp_path / "node_modules/z/i.js").write_text("x")
    monkeypatch.setattr(coverage, "indexed_paths", lambda pid, repo: {"src/app/a.ts"})
    evs = []
    wanted = coverage.wanted_fn(SKIP_PATHS, CODE_EXTS, INFRA_FILENAMES, MAX_FILE_SIZE)
    add = coverage.reconcile(tmp_path, "p", "r", wanted=wanted, ev=lambda *a, **k: evs.append((a, k)))
    assert add == ["src/app/views/admin/funnel-builder/list.component.ts"]
    assert evs and evs[0][0][1] == "coverage.reconciled"
    assert evs[0][1]["details"]["indexable"] == 2 and evs[0][1]["details"]["missing"] == 1


def test_coverage_reconcile_never_raises(tmp_path, monkeypatch):
    from indexer import coverage

    def _boom(*a):
        raise RuntimeError("db down")
    monkeypatch.setattr(coverage, "indexed_paths", _boom)
    assert coverage.reconcile(tmp_path, "p", "r", wanted=lambda r, s: True) == []


# ───────────────────── index_repo: large-file delta + SHA order ─────────────

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _commit(repo: Path, files: dict, msg: str) -> str:
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def index_harness(tmp_path, monkeypatch):
    import indexer.scanner as scanner
    import workspace.local_repo as local_repo
    repo = _repo(tmp_path / "clone")
    big = "\n".join(f"    public int M{i}() => {i};" for i in range(6000))
    base = _commit(repo, {"Svc/ReportsService.cs": "class R {\n" + big + "\n}\n", "a.py": "x = 1\n"}, "c1")
    head = _commit(repo, {"Svc/ReportsService.cs": "class R {\n    // fix\n" + big + "\n}\n"}, "c2")
    assert (repo / "Svc/ReportsService.cs").stat().st_size > scanner.MAX_FILE_SIZE

    class _Mgr:
        def __init__(self, *a, **k):
            pass

        def ensure_repo(self, *a, **k):
            return repo

        def get_current_branch(self, *a):
            return "main"

        def _run_git_authed(self, *a, **k):
            return subprocess.CompletedProcess(a, 0)

    metas = []

    class _DB:
        def get_meta(self, *a):
            return {"last_indexed_sha": base, "last_indexed_branch": "main", "file_count": 2}

        def update_meta(self, pid, repo_name, full_repo, n, last_indexed_sha=None,
                        last_indexed_branch=None, tenant_id=None):
            metas.append(last_indexed_sha)

        def clear_file(self, *a):
            pass

        def insert_chunk(self, *a, **k):
            pass

        def commit(self):
            pass

        def close(self):
            pass

    atlas_calls = []
    state = {"ok": True}

    def _atlas(**kw):
        atlas_calls.append(kw)
        return state["ok"]

    import workspace.status as wstatus
    monkeypatch.setattr(wstatus, "update_repo_progress", lambda *a, **k: None)
    monkeypatch.setattr(local_repo, "LocalRepoManager", _Mgr)
    monkeypatch.setattr(scanner, "get_db", lambda: _DB())
    monkeypatch.setattr(scanner, "_github_default_branch", lambda *a: "main")
    monkeypatch.setattr(scanner._atlas_lane, "run_atlas_pass", _atlas)
    monkeypatch.setattr(scanner._coverage, "reconcile", lambda *a, **k: [])
    return {"scanner": scanner, "head": head, "metas": metas, "atlas": atlas_calls, "state": state}


def test_large_file_only_delta_reaches_the_atlas_and_advances_the_sha(index_harness):
    h = index_harness
    res = h["scanner"].index_repo("proj_v1", "v1API", "org/v1API", token="t")
    assert res["ok"] is True and not res.get("no_op")
    assert len(h["atlas"]) == 1
    assert [p for p, _ in h["atlas"][0]["extra"]] == ["Svc/ReportsService.cs"]
    # FTS meta write keeps the old SHA (None); the real SHA is stamped after the atlas pass
    assert h["metas"][0] is None and h["metas"][-1] == h["head"]


def test_failed_atlas_on_a_delta_keeps_the_old_sha_for_retry(index_harness):
    h = index_harness
    h["state"]["ok"] = False
    h["scanner"].index_repo("proj_v1", "v1API", "org/v1API", token="t")
    assert h["head"] not in h["metas"]


# ─────────────────────── atlas: line-shift vector reuse ─────────────────────

def test_line_shifted_symbol_reuses_vectors_and_summary(monkeypatch):
    import atlas.db as adb
    import atlas.embeddings as emb
    import atlas.summaries as summ

    def _never(*a, **k):
        raise AssertionError("must not re-embed / re-summarise a moved symbol")
    monkeypatch.setattr(emb, "embed_node", _never, raising=False)
    monkeypatch.setattr(summ, "summarize_node", _never, raising=False)
    monkeypatch.setattr(summ, "embed_summary", _never, raising=False)
    monkeypatch.setattr(adb, "_embedding_exists_for_identity", lambda *a, **k: False)
    monkeypatch.setattr(adb, "_existing_summary_if_unchanged", lambda *a, **k: None)
    monkeypatch.setattr(adb, "_line_shifted_prior", lambda *a, **k: {
        "emb": "[0.1,0.2]", "description": "Builds the course report.", "demb": "[0.3]",
        "signature": "public X Get()", "body_snippet": "body"})
    captured = {}

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            captured["sql"], captured["params"] = sql, params

        def fetchone(self):
            return {"ok": 1}
    monkeypatch.setattr(adb, "tenant_cursor", lambda tid: _Cur())
    monkeypatch.setattr(adb, "_row_to_node", lambda row: row)
    adb.upsert_node("t", workspace_id="w", project_id="p", repo_name="r", kind="function",
                    name="Get", file_path="ReportsService.cs", line_start=120,
                    signature="public X Get()", body_snippet="body")
    assert "[0.1,0.2]" in captured["params"] and "[0.3]" in captured["params"]
    assert "Builds the course report." in captured["params"]


def test_changed_signature_is_not_reused(monkeypatch):
    import atlas.db as adb
    import atlas.embeddings as emb
    calls = []
    monkeypatch.setattr(emb, "embed_node", lambda **k: calls.append(1) or [0.0] * 3, raising=False)
    monkeypatch.setattr(adb, "_embedding_exists_for_identity", lambda *a, **k: False)
    monkeypatch.setattr(adb, "_existing_summary_if_unchanged", lambda *a, **k: None)
    monkeypatch.setattr(adb, "_line_shifted_prior", lambda *a, **k: {
        "emb": "[1]", "description": None, "demb": None, "signature": "old()", "body_snippet": "b"})

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            pass

        def fetchone(self):
            return {}
    monkeypatch.setattr(adb, "tenant_cursor", lambda tid: _Cur())
    monkeypatch.setattr(adb, "_row_to_node", lambda row: row)
    adb.upsert_node("t", workspace_id="w", project_id="p", repo_name="r", kind="file",
                    name="f", file_path="a.cs", line_start=2, signature="new()", auto_summarize=False)
    assert calls == [1]


def test_atlas_extraction_heartbeats_inside_one_big_file():
    src = (_AGENT / "atlas" / "extractors" / "__init__.py").read_text()
    # 2026-12-22: the per-file pass runs in _extract_files (parallel summaries); while a big
    # file's symbols are still running, _finish heartbeats repo_status every SECS seconds
    fin = src[src.index("    def _finish("):src.index("    try:\n        for idx, (rel_path, text)")]
    assert "_heartbeat(" in fin and "timeout=max(1, secs)" in fin
    hb = src[src.index("    def _heartbeat("):src.index("    def _finish(")]
    assert "update_repo_progress" in hb


# ──────────────────────────────── vibe stamp ───────────────────────────────

def test_vibe_stamp_roundtrip_and_freshness():
    from indexer import vibe_stamp as vs
    body = vs.apply("# Backend v1\n", {"v1API": "41994619"})
    assert body.startswith("<!-- squad-vibe built_from=v1API@41994619 -->\n")
    assert vs.apply(body, {"v1API": "82fbd657"}).count("squad-vibe") == 1
    assert vs.freshness(body, {"v1API": "41994619"})[0] == "fresh"
    st, note = vs.freshness(body, {"v1API": "82fbd657"})
    assert st == "stale" and "v1API@41994619→82fbd657" in note
    assert vs.freshness("# hand written", {"v1API": "x"})[0] == "unknown"


def test_vibe_loader_labels_by_commit_not_by_row_age(monkeypatch):
    import best_practices.loaders as L
    import workspace.store as store
    from indexer import vibe_stamp as vs
    from observability import brain_metrics as bm
    hits = []
    monkeypatch.setattr(bm, "hit", lambda *a, **k: hits.append((a, k)))
    content = vs.apply("# Backend\n" + "x" * 300, {"v1API": "41994619"})
    monkeypatch.setattr(store, "read_file", lambda t, s, p, f, **k: content if f == "CLAUDE.md" else "")
    monkeypatch.setattr(store, "read_file_meta", lambda *a, **k: None)
    monkeypatch.setattr(L, "_detect_framework_for_best_practices", lambda p: "")
    monkeypatch.setattr(vs, "current_shas", lambda pid: {"v1API": "82fbd657"})
    out = L._load_project_vibe_context({"id": "proj_v1", "name": "Backend v1"}, "tenant_b")
    assert "OLDER commit than the atlas" in out and "prefer Atlas facts" in out
    monkeypatch.setattr(vs, "current_shas", lambda pid: {"v1API": "41994619"})
    out = L._load_project_vibe_context({"id": "proj_v1", "name": "Backend v1"}, "tenant_b")
    assert "built from the indexed commit v1API@41994619 — fresh" in out
    assert any(a[0] == ("vibe", "inject") for a in hits)


def test_claude_md_names_feature_folders():
    from indexer.vibe_generator import _feature_folders
    files = [{"path": "angular.json"}] + [
        {"path": f"src/app/views/admin/funnel-builder/c{i}/c{i}.component.ts#L1"} for i in range(30)] + [
        {"path": f"src/app/views/admin/coupons/c{i}.ts"} for i in range(6)] + [
        {"path": f"src/app/views/student/home/h{i}.ts"} for i in range(5)] + [
        {"path": f"src/app/views/admin/users/u{i}.ts"} for i in range(4)] + [
        {"path": f"src/app/views/admin/reports/r{i}.ts"} for i in range(4)] + [
        {"path": f"src/app/views/admin/courses/k{i}.ts"} for i in range(4)]
    ff = dict(_feature_folders(files, module_depth=3))
    assert ff["src/app/views/admin/funnel-builder"] == 30


def test_context_builder_stamps_every_generated_vibe_file():
    src = (_AGENT / "indexer" / "context_builder.py").read_text()
    assert src.count("_vstamp.apply(") == 4


# ──────────────────────────────── code graph ───────────────────────────────

def test_graph_store_builds_at_the_indexed_sha_and_reuses_it(tmp_path, monkeypatch):
    from v2 import graph_store as gs
    monkeypatch.setenv("SQ_GRAPH_STORE_DIR", str(tmp_path / "store"))
    clone = tmp_path / "clone"
    (clone / ".git" / "info").mkdir(parents=True)
    (clone / "a.py").write_text("def f():\n    return 1\n")
    runs = []

    def _fake_run(argv, cwd, **k):
        runs.append(argv)
        out = Path(cwd) / "graphify-out"
        (out / "cache").mkdir(parents=True, exist_ok=True)
        (out / "graph.json").write_text('{"nodes": [], "links": []}')
        return subprocess.CompletedProcess(argv, 0, "", "")
    import job_queue.cron_lock as cl
    import workspace.child_env as ce
    monkeypatch.setattr(ce, "scrubbed_run", _fake_run)
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(gs, "_release_lock", lambda: None)
    monkeypatch.setattr(gs, "_mem_available_mb", lambda: 8000)
    r1 = gs.build("proj_1", "api", clone, "abc123")
    assert r1["status"] == "built" and gs.stored_sha("proj_1", "api") == "abc123"
    assert "--max-workers" in runs[0] and "nice" in runs[0] and "RLIMIT_AS" in runs[0][2]
    assert not (clone / "graphify-out").exists()            # never left in the customer's tree
    assert gs.build("proj_1", "api", clone, "abc123")["status"] == "fresh" and len(runs) == 1
    assert gs.graphs_for(["proj_1"]) == [gs.graph_path("proj_1", "api")]
    monkeypatch.setattr(gs, "_mem_available_mb", lambda: 100)
    assert gs.build("proj_1", "api", clone, "def456")["status"] == "low_mem"
    monkeypatch.setenv("SQ_GRAPH_MAX_FILES", "0")
    assert gs.build("proj_1", "api", clone, "def456")["status"] == "too_big"
    assert gs.skipped_sha("proj_1", "api") == ("def456", "too_big")


def test_graph_too_big_for_memory_is_a_skip_not_a_worker_oom(tmp_path, monkeypatch):
    import job_queue.cron_lock as cl
    import workspace.child_env as ce
    from v2 import graph_store as gs
    monkeypatch.setenv("SQ_GRAPH_STORE_DIR", str(tmp_path / "store"))
    clone = tmp_path / "clone"
    (clone / ".git" / "info").mkdir(parents=True)
    (clone / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(ce, "scrubbed_run", lambda argv, cwd, **k: subprocess.CompletedProcess(argv, 1, "", "MemoryError"))
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(gs, "_release_lock", lambda: None)
    monkeypatch.setattr(gs, "_mem_available_mb", lambda: 3000)
    out = gs.build("proj_big", "app", clone, "s1")
    assert out["status"] == "too_big" and out["cap_mb"] == 2488
    assert gs.info("proj_big", "app")["skipped"].startswith("mem_cap")


@pytest.mark.asyncio
async def test_discovery_reads_stored_graphs_without_a_clone(tmp_path, monkeypatch):
    import v2.graphify_discovery as gd
    gp = tmp_path / "proj_1" / "api" / "graph.json"
    gp.parent.mkdir(parents=True)
    gp.write_text("{}")
    monkeypatch.setattr(gd, "ensure_graph", lambda rp: (_ for _ in ()).throw(AssertionError("no lazy build")))
    monkeypatch.setattr(gd, "localize", lambda p, terms, limit=8: [
        {"symbol": "CourseContentsReport", "file": "Reports.cs", "line": 10, "score": 9}])
    monkeypatch.setattr(gd, "is_grounded", lambda hits: bool(hits))
    out = await gd.ground_request([str(gp)], "تقرير CourseContents report", call_llm=None)
    assert out["grounded"] and out["hits"][0]["repo"] == "api" and out["repos_built"] == 1


def test_worker_builds_the_graph_after_indexing_and_runs_the_sweeps():
    src = (_AGENT / "job_queue" / "worker.py").read_text()
    assert "build_for_project(project_id, project_dict" in src
    assert "brain_sweeps" in src and "crons(_arq_cron)" in src


@pytest.mark.asyncio
async def test_drift_sweep_reindexes_a_repo_behind_its_branch(monkeypatch):
    import identity.github_token as gt
    import identity.resolver as res
    import job_queue.cron_lock as cl
    import job_queue.enqueue as enq
    import v2.atlas_freshness as af
    from job_queue import brain_sweeps as bs
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(bs, "_redis", lambda: None)
    monkeypatch.setattr(bs, "_index_rows", lambda: [
        {"project_id": "proj_v1", "tenant_id": "t", "name": "Backend v1", "repos": {"v1API": "o/v1API"},
         "repo_name": "v1API", "full_repo": "o/v1API", "last_indexed_sha": "41994619aaaa",
         "last_indexed_branch": "main", "indexed_at": None},
        {"project_id": "proj_p", "tenant_id": "t", "name": "Panel", "repos": {"Panel": "o/Panel"},
         "repo_name": "Panel", "full_repo": "o/Panel", "last_indexed_sha": "56a5d835", "last_indexed_branch": "main",
         "indexed_at": None}])
    monkeypatch.setattr(gt, "require_github_token", lambda t: "tok")

    async def _head(full, tok, br, **k):
        return "82fbd657bbbb" if full == "o/v1API" else "56a5d835"
    monkeypatch.setattr(af, "_ls_remote_head_sha", _head)
    enq_calls = []

    async def _enq(pid, proj, admins, force_full=False):
        enq_calls.append((pid, force_full))
    monkeypatch.setattr(enq, "enqueue_indexing", _enq)
    monkeypatch.setattr(res, "load_json", lambda name: {"proj_v1": {"repos": {"v1API": "o/v1API"}}})
    out = await bs.atlas_drift_sweep()
    assert out["behind"] == 1 and enq_calls == [("proj_v1", False)]


# ───────────────────────────── webhooks matching ───────────────────────────

def test_merge_webhook_matches_every_repo_shape_and_every_project(monkeypatch):
    import identity.resolver as res
    import webhooks.github as wh
    monkeypatch.setattr(res, "load_json", lambda name: {
        "p1": {"repos": {"app": "Acme/acmeapp"}},
        "p2": {"repos": {"app": {"url": "https://github.com/Acme/acmeapp.git", "branch": "review"}}},
        "p3": {"repos": {"x": "Other/x"}}})
    assert wh._projects_for_repo("acme/AcmeApp") == [("p1", "app"), ("p2", "app")]
    assert wh._find_project_for_repo("Other/x") == "p3"


def test_push_reindex_follows_the_tracked_branch_not_only_main():
    src = (_AGENT / "webhooks" / "github.py").read_text()
    push = src[src.index("async def handle_push"):src.index("# ── Auto-update CLAUDE.md after merge")]
    assert "_indexed_branch, pid, repo_alias" in push and "_repo_matches" in push


# ───────────────────────────── metrics + Ops probe ──────────────────────────

def test_brain_metrics_aggregate_then_flush(monkeypatch):
    from observability import brain_metrics as bm
    rows = []
    monkeypatch.setattr(bm, "_write", lambda key, n, last: rows.append((key, n)))
    monkeypatch.setenv("SQ_BRAIN_FLUSH_S", "3600")
    bm._pending.clear()
    bm._last_flush.clear()
    for _ in range(5):
        bm.hit("atlas", "read", tenant_id="t", stage="tool")
    assert rows == [(("atlas", "read", "tool", "t", True), 1)]   # first hit flushes, rest aggregate
    assert bm.flush_all() == 1 and rows[-1][1] == 4


def _shape(**kw):
    from api.ops_v2.brain_health import shape
    base = dict(repos=[{"project_id": "p", "repo_name": "v1API", "name": "Backend v1", "tenant_id": "t",
                        "last_indexed_sha": "41994619", "last_indexed_branch": "main", "indexed_at": None}],
                drift={"checked_at": 1, "repos": {}}, fails=[], coverage={}, metrics=[], metrics14=[],
                vibe=[], graphs={"p/v1API": {"exists": True, "sha": "41994619"}}, specs_dead_window=0,
                writes={"24h": 3, "14d": 40}, now=10_000.0, stale_min=120, dead_h=24, metrics_since=None)
    base.update(kw)
    return shape(**base)


def test_probe_green_then_red_on_merged_commit_missing_from_atlas():
    assert _shape()["subsystems"]["atlas"]["status"] == "green"
    h = _shape(drift={"checked_at": 1, "repos": {"p/v1API": {"behind": True, "behind_since": 10_000 - 3 * 3600,
                                                              "head": "82fbd657"}}})
    a = h["subsystems"]["atlas"]
    assert a["status"] == "red" and a["stale"] == 1 and h["repos"][0]["behind_min"] == 180


def test_probe_dead_alert_only_after_a_warm_window():
    cold = _shape(specs_dead_window=6, metrics_since=None)
    assert cold["subsystems"]["atlas"]["status"] == "green"
    warm = _shape(specs_dead_window=6, metrics_since=10_000.0 - 25 * 3600)
    assert warm["subsystems"]["atlas"]["status"] == "red" and "DEAD" in warm["subsystems"]["atlas"]["reasons"][-1]
    assert warm["subsystems"]["vibe"]["status"] == "red"


def test_probe_vibe_and_graph():
    h = _shape(vibe=[{"project_id": "p", "freshness": "stale", "index_age_min": 300}],
               graphs={"p/v1API": {"exists": False}})
    assert h["subsystems"]["vibe"]["status"] == "red"
    assert h["subsystems"]["graph"]["status"] == "amber"          # first builds still running
    warm = _shape(graphs={"p/v1API": {"exists": False}}, metrics_since=10_000.0 - 25 * 3600)
    assert warm["subsystems"]["graph"]["status"] == "red"         # no graph for any repo
    sk = _shape(graphs={"p/v1API": {"exists": False, "skipped": "too_big", "skipped_sha": "41994619"}})
    assert sk["subsystems"]["graph"]["status"] == "amber" and sk["subsystems"]["graph"]["skipped"] == 1
    h2 = _shape(metrics=[{"stage": "graph.build", "ok": False, "n": 2}])
    assert h2["subsystems"]["graph"]["status"] == "red"


def test_attention_turns_a_red_subsystem_into_a_danger_item():
    from api.ops_v2.attention import SOURCES, build_items
    assert "brain" in SOURCES
    items = build_items({"brain": [{"subsystem": "atlas", "reasons": ["1 repo(s) behind their branch > 120 min"]}]})
    assert items[0]["kind"] == "brain" and items[0]["severity"] == "danger"
    assert items[0]["href"] == "/infra/indexing"


def test_reads_are_counted_at_every_consumer():
    for rel, needle in [("atlas/tools.py", '"atlas", "read"'), ("atlas/planner_grounding.py", 'stage="planner"'),
                        ("atlas/analyzer_grounding.py", 'stage="analyzer"'),
                        ("atlas/execution_capsule.py", 'stage="executor"'),
                        ("best_practices/loaders.py", '"vibe", "inject"'),
                        ("v2/graphify_discovery.py", '"graph", "read"')]:
        assert needle in (_AGENT / rel).read_text(), rel


# ───────────────────── Arabic todos get atlas grounding ─────────────────────

class _N:
    def __init__(self, i, kind, name, fp):
        self.id, self.kind, self.name, self.file_path, self.line_start, self.signature = i, kind, name, fp, 10, ""


def test_arabic_only_todo_is_grounded_semantically_in_planner_and_analyzer(monkeypatch):
    import atlas.analyzer_grounding as ag
    import atlas.planner_grounding as pg
    todo = "خدمة تقرير محتويات الدورة تعمل حالياً وتعيد عدد الفيديوهات ومجموعها بالثواني"
    assert pg._extract_keywords(todo) == []                       # the old dead end
    sem = [_N(1, "endpoint", "GET api/report/coursecontents/{courseId}", "MAS.APII/Controllers/ReportsController.cs"),
           _N(2, "class", "CourseContentsReport", "MAS.Services/Interfaces/IReports.cs")]
    seen = {}

    def _semantic(tid, **kw):
        seen.setdefault("q", kw.get("query"))
        return sem
    for mod in (pg, ag):
        monkeypatch.setattr(mod, "_atlas_semantic", _semantic)
        monkeypatch.setattr(mod, "_atlas_lookup", lambda *a, **k: [])
    monkeypatch.setattr(pg, "_lever_b_url_table_resolution", lambda **k: "")
    monkeypatch.setattr(pg, "_lever_c_globs_resolution", lambda **k: "")
    monkeypatch.setattr(ag, "_lever_b_url_table_resolution", lambda **k: "", raising=False)
    monkeypatch.setattr(ag, "_atlas_links_for", lambda *a, **k: [])
    block = pg.build_planner_atlas_block(tenant_id="t", workspace_id="w", project_id="p", todo_description=todo)
    assert "CourseContentsReport" in block and "semantic only" in block and seen["q"] == todo
    brief = ag.build_analyzer_atlas_brief(tenant_id="t", workspace_id="w", project_id="p", todo_description=todo)
    assert "CourseContentsReport" in brief or "ReportsController" in brief
