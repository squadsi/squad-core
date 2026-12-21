"""Ops Projects page for squad-core: repo projects (repos, contract, allowed tools,
recent requests, spend) — not hosted initiatives."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from api.ops_v2 import _common as c
from api.ops_v2 import cost_explorer as x
from api.ops_v2 import projects as p

PROJ = {"id": "demo-api", "tenant_id": "t1", "name": "Demo API",
        "repos": {"api": "https://user:tok@github.example/demo/api.git", "web": {"url": "local://demo/web", "branch": "dev"}},
        "allowed_tools": ["read_file", "edit_file"], "requires_approval": ["create_pull_request"],
        "default_branch": "main", "created_at": None}


def test_safe_url_drops_credentials():
    assert p.safe_url("https://user:tok@github.example/demo/api.git") == "https://github.example/demo/api.git"
    assert p.safe_url("https://github.example:8443/a/b") == "https://github.example:8443/a/b"
    assert p.safe_url("git@github.example:demo/api.git") == "github.example:demo/api.git"
    assert p.safe_url("local://demo/web") == "local://demo/web"
    assert p.safe_url(None) == ""


def test_repos_of_merges_index_status():
    out = p.repos_of(PROJ["repos"], {"api": {"status": "indexed", "files_indexed": 12}})
    assert [r["name"] for r in out] == ["api", "web"]
    assert out[0]["status"] == "ready" and out[0]["files"] == 12 and "tok" not in out[0]["url"]
    assert out[1]["branch"] == "dev" and out[1]["status"] is None
    assert p.repos_of(None) == [] and p.repos_of(["x"]) == []


def test_group_recent_counts_and_caps():
    rows = [{"pid": "a", "id": f"s{i}"} for i in range(7)] + [{"pid": "b", "id": "z"}]
    g = p.group_recent(rows, per=3)
    assert g["a"]["count"] == 7 and [r["id"] for r in g["a"]["recent"]] == ["s0", "s1", "s2"]
    assert "pid" not in g["a"]["recent"][0] and g["b"]["count"] == 1


def _fake(monkeypatch, fail: str = ""):
    seen = []

    def rows(sql, params=(), timeout_ms=0):
        seen.append(sql)
        if fail and fail in sql:
            raise RuntimeError("boom")
        if "FROM projects" in sql:
            return [dict(PROJ)] if not params or params[0] == "demo-api" else []
        if "FROM repo_status" in sql:
            return [{"project_id": "demo-api", "repo_name": "api", "status": "indexed", "files_indexed": 3, "indexed_at": None}]
        if "FROM contract_registry" in sql:
            return [{"pid": "demo-api", "contract_id": "c1", "type": "http_api", "method": "GET", "path": "/health",
                     "status": "locked", "updated_at": None}]
        if "JOIN specs s" in sql:
            return [{"pid": "demo-api", "id": "sp1", "ref_code": "S-1", "title": "Add /health", "state": "completed",
                     "created_at": None}]
        if "JOIN milestones" in sql:
            return [{"spec_id": "sp1", "pr_url": "local://demo/api/pull/1"}]
        if "GROUP BY pid" in sql:
            return [{"pid": "demo-api", "micros": 1_250_000, "calls": 4}]
        if "GROUP BY 1" in sql:
            return [{"k": "spec_generation", "micros": 1_000_000, "calls": 2}]
        raise AssertionError(sql[:80])
    monkeypatch.setattr(c, "rows", rows)
    return seen


def test_projects_list_core_shape(monkeypatch):
    seen = _fake(monkeypatch)
    out = p.projects_list()
    assert out["errors"] == {}
    r = out["projects"][0]
    assert r["id"] == "demo-api" and r["name"] == "Demo API"
    assert [x["name"] for x in r["repos"]] == ["api", "web"] and r["repos"][0]["status"] == "ready"
    assert r["contract"] == {"default_branch": "main", "requires_approval": ["create_pull_request"], "api_contracts": 1,
                             "contracts": [{"contract_id": "c1", "type": "http_api", "method": "GET", "path": "/health",
                                            "status": "locked", "updated_at": None}]}
    assert r["allowed_tools"] == ["read_file", "edit_file"] and r["all_tools"] is False
    assert r["requests"] == 1 and r["recent_requests"][0]["ref_code"] == "S-1"
    assert r["spend_30d_usd"] == 1.25 and r["spend_30d_calls"] == 4
    # no hosted concepts in the payload or the queries
    assert not any(k in r for k in ("initiative_id", "tenant_name", "budget_pct", "phases"))
    assert not any("initiatives" in s or "epics" in s for s in seen)


def test_projects_list_section_failure_is_explicit(monkeypatch):
    _fake(monkeypatch, fail="FROM contract_registry")
    out = p.projects_list()
    assert "contracts" in out["errors"] and out["projects"][0]["contract"]["api_contracts"] == 0


def test_project_detail(monkeypatch):
    _fake(monkeypatch)
    d = p.project_detail("demo-api")
    assert d["project"]["recent_requests"][0]["prs"] == ["local://demo/api/pull/1"]
    assert d["by_stage"][0] == {"key": "spec_generation", "usd": 1.0, "calls": 2}
    assert d["by_model"][0]["key"] == "spec_generation"
    with pytest.raises(HTTPException) as e:
        p.project_detail("nope")
    assert e.value.status_code == 404


def test_cost_explorer_project_is_the_repo_project():
    assert "c.project_id" in x.FILTERS["project"] and "project_ids" in x.FILTERS["project"]
    assert "c.project_id" in x.fine_sql("TRUE")


def test_request_title_drops_the_cli_scope_line():
    assert p.request_title("Repos: demo-api\n\nAdd a GET /health endpoint") == "Add a GET /health endpoint"
    assert p.request_title("Fix the login") == "Fix the login"
    assert p.request_title(None) == ""
