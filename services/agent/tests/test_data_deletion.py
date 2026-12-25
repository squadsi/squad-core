"""tools.data delete - unit tests (no database): statement planning, disk targets, safety, CLI."""
from __future__ import annotations

import os

import pytest

from tools import data
from tools.data import Ids

CATALOG = {
    "projects": {"id": "text", "tenant_id": "text", "repos": "jsonb"},
    "memberships": {"project_id": "text", "user_id": "text"},
    "specs": {"id": "text", "session_id": "text", "ref_code": "text", "state": "text", "user_message": "text"},
    "todos": {"id": "text", "spec_id": "text", "project_ids": "jsonb"},
    "milestones": {"id": "text", "project_id": "text", "session_id": "text", "todo_id": "text"},
    "v2_sessions": {"id": "text", "project_id": "text", "messages": "jsonb"},
    "costs": {"project_id": "text", "spec_id": "text", "milestone_id": "integer"},
    "code_index": {"project_id": "character varying"},
    "code_embeddings": {"project_id": "text"},
    "pipeline_events": {"spec_id": "text", "session_id": "text"},
    "customer_events": {"spec_ref": "text"},
    "token_usage": {"request_id": "text", "project_id": "text"},
    "entity_history": {"entity_id": "text"},
    "epic_specs": {"spec_id": "text", "title": "text"},
    "conversation_context": {"current_project_id": "text"},
    "workspace_files": {"scope": "text", "scope_id": "text"},
    "lifecycle_nodes": {"id": "integer", "project_id": "text"},
    "lifecycle_edges": {"source_node_id": "integer", "target_node_id": "integer"},
    "pr_triage_items": {"repo": "text"},
    "users": {"id": "text", "tenant_id": "text"},
    "llm_providers": {"provider_id": "text"},
    "search_cache": {"cache_key": "text"},
    'bad"name': {"project_id": "text"},
}


def _ids(**kw) -> Ids:
    base = dict(projects=["proj_1"], specs=["spec_a"], sessions=["sess_a"], todos=["todo_a"], milestones=["ms_a"],
                refs=["spec_a", "RA1"], repos=["acme/web"])
    base.update(kw)
    return Ids(**base)


def _by_table(rules):
    return {r.table: r for r in rules}


def test_project_rules_cover_every_linked_table_core_last():
    rules = data.plan_rules(CATALOG, "project", _ids())
    t = [r.table for r in rules]
    assert {"costs", "code_index", "code_embeddings", "pipeline_events", "customer_events", "token_usage",
            "entity_history", "workspace_files", "lifecycle_edges", "pr_triage_items"} <= set(t)
    assert t[-6:] == ["milestones", "todos", "specs", "v2_sessions", "memberships", "projects"]
    assert t.index("lifecycle_edges") < t.index("lifecycle_nodes")
    assert "users" not in t and "llm_providers" not in t and "search_cache" not in t
    assert 'bad"name' not in t                       # never reaches SQL
    by = _by_table(rules)
    assert by["costs"].where == '("project_id"::text = ANY(%s) OR "spec_id"::text = ANY(%s) OR "milestone_id"::text = ANY(%s))'
    assert by["costs"].params == (["proj_1"], ["spec_a"], ["ms_a"])
    assert by["token_usage"].params == (["proj_1"], ["spec_a", "sess_a"])
    assert by["customer_events"].params == (["spec_a", "RA1"],)
    assert by["epic_specs"].unlink == "spec_id" and by["epic_specs"].run_sql().startswith('UPDATE "epic_specs" SET')
    assert by["conversation_context"].unlink == "current_project_id"
    assert by["projects"].run_sql() == 'DELETE FROM "projects" WHERE ("id"::text = ANY(%s))'
    for r in rules:   # one placeholder per parameter
        assert r.where.count("%s") == len(r.params)


def test_request_rules_never_touch_project_rows():
    rules = data.plan_rules(CATALOG, "request", _ids(projects=[], repos=[]))
    by = _by_table(rules)
    assert "projects" not in by and "memberships" not in by and "code_index" not in by
    assert "pr_triage_items" not in by and "conversation_context" not in by and "workspace_files" not in by
    assert by["costs"].params == (["spec_a"], ["ms_a"])
    assert by["specs"].params == (["spec_a"],)


def test_request_scope_ignores_projects_even_if_given():
    rules = data.plan_rules(CATALOG, "request", _ids())
    assert all("proj_1" not in str(r.params) for r in rules)


def test_empty_ids_plan_nothing():
    assert data.plan_rules(CATALOG, "request", Ids()) == []


def test_all_rules_keep_the_install():
    rules = data.plan_rules(CATALOG, "all", Ids())
    t = [r.table for r in rules]
    assert "users" not in t and "llm_providers" not in t
    assert "search_cache" in t and "code_index" in t
    assert t[-6:] == list(data.CORE_ORDER)
    assert _by_table(rules)["workspace_files"].where == "scope IN ('project', 'repo')"
    assert _by_table(rules)["costs"].where == "TRUE"


def test_keep_tables_hold_no_work_data():
    assert not data.KEEP_TABLES & {"projects", "specs", "todos", "v2_sessions", "costs", "code_index",
                                   "code_embeddings", "pipeline_events", "audit_log", "milestones"}


def test_running_states_follow_the_canonical_sets():
    from v2 import states

    assert set(data.RUNNING_SPEC_STATES) == set(states.SPEC_ACTIVE) - {"pending_approval"}
    assert set(data.RUNNING_SESSION_STATES) == set(states.SESSION_BACKGROUND)


def test_active_runs_reports_each_run():
    seen = []

    def q(sql, params=()):
        seen.append((sql, params))
        if "FROM specs" in sql:
            return [{"id": "spec_a", "st": "executing"}]
        return []

    out = data.active_runs(q, CATALOG, "request", _ids(projects=[]))
    assert out == ["request spec_a is executing"]
    assert any("AND id::text = ANY(%s)" in s for s, _ in seen)


def test_repo_names():
    assert data.repo_names({"a": "acme/web", "b": {"url": "https://github.com/Acme/API.git"},
                            "c": {"full_name": "o/r"}, "d": {}, "e": "notarepo"}) == ["acme/web", "Acme/API", "o/r"]
    assert data.repo_names('{"x": "git@github.com:o/x.git"}') == ["o/x"]
    assert data.repo_names(None) == []


def test_roots_defaults_match_the_writers(monkeypatch):
    for k in ("WORKSPACES_ROOT", "WORKSPACES_PATH", "SQ_GRAPH_STORE_DIR", "SQ_DESIGN_MD_STATE_DIR",
              "SQ_ROUTE_TRUTH_CACHE", "SQ_RUNTIME_DIAG_ROOT", "SQ_GOAL_RUN_ROOT"):
        monkeypatch.delenv(k, raising=False)
    from indexer import design_md
    from initiatives import goal_run
    from v2 import graph_store
    from v2.contracts import route_truth
    from v2.runtime_diag import engine
    from v2.single_agent import workspace as sa_ws

    r = data.roots()
    assert r["graphs"] == graph_store.root()
    assert r["design_md"] == design_md.state_root()
    assert r["route_truth"] == route_truth._cache_dir()
    assert r["runtime_diag"] == engine.runs_root()
    assert r["goal_runs"] == goal_run.runs_root()
    assert r["single_agent"] == sa_ws.ROOT
    assert r["clones"] == "./data/workspaces"
    assert r["spec_pool"] == os.path.join("/workspaces", "spec_pool")


def _mk(root, *rels):
    for rel in rels:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


@pytest.fixture
def fs(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    r = {k: str(ws / v) for k, v in {"graphs": ".sq-graphs", "design_md": ".sq-design-md",
                                     "route_truth": ".sq-route-truth", "runtime_diag": "runtime_diag",
                                     "goal_runs": "goal_runs", "spec_pool": "spec_pool", "exec": "exec",
                                     "single_agent": "single_agent", "redgreen": "_redgreen"}.items()}
    r.update(workspaces=str(ws), clones=str(tmp_path / "clones"), project_files=str(tmp_path / "base" / "tenants"),
             legacy_projects=str(tmp_path / "legacy"))
    monkeypatch.delenv("SQ_LOCAL_GIT_ROOT", raising=False)
    _mk(tmp_path, "clones/proj_1/web/.git/HEAD", "clones/proj_2/api/.git/HEAD",
        "ws/.sq-graphs/proj_1/web/graph.json", "ws/.sq-graphs/proj_2/api/graph.json",
        "ws/.sq-design-md/proj_1/web.json", "ws/exec/proj_1/sq_x/f",
        "ws/spec_pool/spec_a/proj_1/f", "ws/spec_pool/spec_b/proj_1/f", "ws/spec_pool/spec_b/proj_2/f",
        "ws/single_agent/report/spec_a/r.md", "ws/_redgreen/squad/sess_a/f",
        "ws/runtime_diag/sess_a-1700000000/p.jsonl", "ws/runtime_diag/sess_b-1700000000/p.jsonl",
        "ws/.sq-route-truth/acme_web_0123456789abcdef0123456789abcdef01234567_v1.json.gz",
        "ws/.sq-route-truth/acme_webx_0123456789abcdef0123456789abcdef01234567_v1.json.gz",
        "base/tenants/t1/projects/proj_1/README.md", "base/tenants/t1/workspaces/w1/CLAUDE.md")
    return tmp_path, r


def test_disk_targets_project(fs):
    tmp, r = fs
    got = data.disk_targets("project", _ids(sessions=["sess_a"], branches=["squad/sess_a"]), r)
    rel = sorted(os.path.relpath(p, tmp) for p in got)
    assert rel == sorted([
        "clones/proj_1", "ws/.sq-graphs/proj_1", "ws/.sq-design-md/proj_1", "ws/exec/proj_1",
        "ws/spec_pool/spec_a", "ws/spec_pool/spec_b/proj_1", "ws/single_agent/report/spec_a",
        "ws/_redgreen/squad/sess_a", "ws/runtime_diag/sess_a-1700000000",
        "ws/.sq-route-truth/acme_web_0123456789abcdef0123456789abcdef01234567_v1.json.gz",
        "base/tenants/t1/projects/proj_1"])


def test_disk_targets_all_keeps_workspace_context_files(fs):
    tmp, r = fs
    rel = sorted(os.path.relpath(p, tmp) for p in data.disk_targets("all", Ids(), r))
    assert "clones/proj_1" in rel and "clones/proj_2" in rel and "ws/spec_pool" in rel
    assert "base/tenants/t1/projects/proj_1" in rel
    assert not any(p.startswith("base/tenants/t1/workspaces") for p in rel)
    assert "ws/.sq-graphs" in rel and not any(p.startswith("ws/.sq-graphs/") for p in rel)   # outermost only


def test_disk_targets_reject_traversal_and_protect_local_git(fs, monkeypatch):
    tmp, r = fs
    assert data.disk_targets("project", Ids(projects=["../ws"]), r) == []
    assert data.disk_targets("request", Ids(specs=["../../etc"], branches=["../../x"]), r) == []
    (tmp / "ws" / "git").mkdir()
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", str(tmp / "ws" / "git"))
    rel = [os.path.relpath(p, tmp) for p in data.disk_targets("all", Ids(), r)]
    assert "ws/git" not in rel
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", str(tmp / "clones" / "proj_1" / "web"))
    rel = [os.path.relpath(p, tmp) for p in data.disk_targets("project", _ids(), r)]
    assert "clones/proj_1" not in rel


def test_symlink_is_removed_not_followed(fs, tmp_path):
    tmp, r = fs
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    os.symlink(outside, tmp / "ws" / ".sq-graphs" / "proj_9")
    got = data.disk_targets("project", Ids(projects=["proj_9"]), r)
    assert got == [str(tmp / "ws" / ".sq-graphs" / "proj_9")]
    assert data.remove_path(got[0]) is None
    assert (outside / "keep.txt").exists()


def test_disk_size_and_remove(fs):
    tmp, _ = fs
    p = str(tmp / "clones" / "proj_1")
    files, size = data.disk_size(p)
    assert files == 1 and size == 1
    assert data.remove_path(p) is None and not os.path.exists(p)


def test_audit_details_carry_counts_not_content():
    d = data.audit_details("project", "proj_1", {"specs": 2, "costs": 0, "todos": 3}, 10, 2048, 4)
    assert d["rows"] == 5 and d["tables"] == 2 and d["rows_by_table"] == {"specs": 2, "todos": 3}
    assert set(d) == {"scope", "id", "at", "rows", "tables", "rows_by_table", "paths", "files", "bytes"}


def test_cli_is_a_dry_run_unless_yes(monkeypatch):
    calls = []
    monkeypatch.setattr(data, "run", lambda scope, ident="", **kw: calls.append((scope, ident, kw)) or 0)
    assert data.main(["delete", "--project", "proj_1"]) == 0
    assert data.main(["delete", "--request", "spec_a", "--yes"]) == 0
    assert data.main(["delete", "--all", "--json"]) == 0
    assert calls == [("project", "proj_1", {"yes": False, "as_json": False}),
                     ("request", "spec_a", {"yes": True, "as_json": False}),
                     ("all", "", {"yes": False, "as_json": True})]


@pytest.mark.parametrize("argv", [["delete"], ["delete", "--project", "a", "--all"],
                                  ["delete", "--project", "../x"], ["delete", "--request", "a b"]])
def test_cli_rejects_bad_scopes(argv, monkeypatch):
    monkeypatch.setattr(data, "run", lambda *a, **k: 0)
    with pytest.raises(SystemExit) as e:
        data.main(argv)
    assert e.value.code == 2
