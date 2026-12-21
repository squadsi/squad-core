"""Contract enforcement audit (2026-09-06), group "finalize-registry" — PR 461.

Pins the seven finalize/registry fixes:
  1. `find_producers_for_endpoint` is tenant-mandatory and workspace-scoped,
     and every finalize caller (consumer audit, treaty verify, enforce-repair,
     spec-gen grounding) passes the session's workspace.
  2. `collect_finalize_todo_diffs` / `finalize_todo_index` see EVERY milestone
     of every completed todo (a branch-less no-diff producer is BOUND and
     judged via the atlas, not failed on `producer_party_resolved`) and only
     the latest attempt per (todo, project) contributes a diff.
  3. the compliance seed probes the repo's GitHub default branch, not
     `projects.default_branch` (autoprotect itself was removed 2026-10-22).
  4. a zombie-opened PR gets a `pending` contract-compliance status on its
     head sha ("verdict not yet reported by finalize").
  5. a single shared field across two DTOs is not "the same DTO".
  6. the finalize receipt's `ok` is `contracts_ok(...)`; a swallowed registry
     write error is logged.
  7. the zero-contract route pass tells the customer ONE bilingual line
     naming the unserved route(s).
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace as NS

import pytest

from v2.contracts import compliance_seed, contract_registry, dto_guard, finalize_gate
from v2.orchestration import finalize_contracts as fc
from v2.orchestration import finalize_recovery as fr

pytestmark = pytest.mark.unit


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _FakeCur:
    """Minimal cursor: records execute() calls, serves canned rows."""

    def __init__(self, rows=None, raise_on_execute=None):
        self.rows = rows or []
        self.calls: list[tuple[str, tuple]] = []
        self._raise = raise_on_execute

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self._raise:
            raise self._raise
        self.calls.append((sql, tuple(params or ())))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


def _patch_db(monkeypatch, cur):
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: cur)
    return cur


# ── 1. tenant-mandatory, workspace-scoped registry lookup ────────────────

def test_find_producers_refuses_empty_tenant_and_never_queries(monkeypatch):
    cur = _patch_db(monkeypatch, _FakeCur(rows=[{"contract_id": "c", "spec_id": "s",
                                                 "producer_project_id": "p"}]))
    assert contract_registry.find_producers_for_endpoint("", "GET", "/x") == []
    assert contract_registry.find_producers_for_endpoint("   ", "GET", "/x") == []
    assert cur.calls == []           # refused BEFORE touching the cross-tenant table


def test_find_producers_scopes_by_workspace_when_given(monkeypatch):
    cur = _patch_db(monkeypatch, _FakeCur(rows=[{"contract_id": "c", "spec_id": "s",
                                                 "producer_project_id": "p"}]))
    rows = contract_registry.find_producers_for_endpoint(
        "tnt", "get", "/api/x/{id}", exclude_spec_id="self", workspace_id="ws1")
    assert rows and rows[0]["contract_id"] == "c"
    sql, params = cur.calls[0]
    assert "(%s = '' OR workspace_id = %s)" in sql
    assert "spec_id <> %s" in sql                       # own-spec exclusion kept
    assert params == ("tnt", "GET", "/api/x/{p}", "self", "self", "ws1", "ws1")
    # no workspace → '' matches every workspace of the tenant (legacy callers)
    contract_registry.find_producers_for_endpoint("tnt", "GET", "/api/x/{id}")
    assert cur.calls[1][1][-2:] == ("", "")


_FE = {"id": "pf", "settings": {"languages": ["typescript"]}}
_CONS_DIFF = {"src/a.ts": "+this.http.post('/v1/offers/current', body);"}
_CONTRACT = {"id": "c", "type": "http_api",
             "endpoint": {"method": "POST", "path": "/v1/offers/current"},
             "producer": {"project_id": "pb", "todo_idx": 0},
             "consumers": [{"project_id": "pf", "todo_idx": 1}]}


def test_consumer_audit_and_treaty_verify_pass_workspace_to_registry(monkeypatch):
    seen: list[dict] = []

    def _fake_lookup(tenant_id, method, path, exclude_spec_id="", workspace_id=""):
        seen.append({"tenant": tenant_id, "spec": exclude_spec_id, "ws": workspace_id})
        return [{"contract_id": "c", "producer_project_id": "pb", "response_fields": []}]

    monkeypatch.setattr(contract_registry, "find_producers_for_endpoint", _fake_lookup)
    contract_registry.audit_consumer_endpoints(
        tenant_id="tnt", contracts=[_CONTRACT], todo_diffs={1: _CONS_DIFF},
        todo_projects={1: _FE}, spec_id="spec_self", workspace_id="ws1")
    assert seen and seen[-1] == {"tenant": "tnt", "spec": "spec_self", "ws": "ws1"}

    seen.clear()
    contract_registry.verify_endpoints_against_treaty(
        tenant_id="tnt", contracts=[_CONTRACT], todo_diffs={1: _CONS_DIFF},
        todo_projects={1: _FE}, workspace_id="ws2")
    assert seen and seen[-1]["ws"] == "ws2"

    # run_finalize_consumer_audit forwards the workspace to the pure core
    got: dict = {}
    monkeypatch.setattr(contract_registry, "audit_consumer_endpoints",
                        lambda **kw: got.update(kw) or {"checked": 0, "catches": []})
    contract_registry.run_finalize_consumer_audit(
        tenant_id="tnt", contracts=[_CONTRACT], spec_id="s", workspace_id="ws3")
    assert got.get("workspace_id") == "ws3"


def test_enforce_repair_default_verifier_is_workspace_bound(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        contract_registry, "verify_endpoints_against_treaty",
        lambda **kw: seen.append(kw.get("workspace_id")) or {"checked": 0, "drift": []})

    async def _re(**kw):
        return None

    _run(contract_registry.run_finalize_enforce_repair(
        tenant_id="tnt", contracts=[_CONTRACT], todo_diffs={}, todo_projects={},
        re_execute=_re, spec_id="s", workspace_id="ws9"))
    assert seen == ["ws9"]


def test_pipeline_and_spec_gen_pass_the_session_workspace():
    from v2.agents import spec_generator
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "_ct_tenant, _ct_ws = _fc.tenant_and_workspace(session)" in body
    assert "tenant_id=_ct_tenant, workspace_id=_ct_ws," in body      # consumer audit
    assert "workspace_id=_ct_ws," in body                            # registry write
    enforce = inspect.getsource(sp._run_xspec_enforce_repair)
    assert "workspace_id=_ws" in enforce
    gen = inspect.getsource(spec_generator._ground_contracts)
    i = gen.index("find_producers_for_endpoint(")
    assert "workspace_id=workspace_id" in gen[i:i + 200]
    assert fc.tenant_and_workspace({"tenant_id": "t", "workspace_id": "w"}) == ("t", "w")
    assert fc.tenant_and_workspace(None) == ("", "")


# ── 2. every completed milestone binds; latest attempt wins ──────────────

_PROJECTS = {"proj_be": {"id": "proj_be", "tenant_id": "t"},
             "proj_fe": {"id": "proj_fe", "tenant_id": "t", "settings": {"languages": ["typescript"]}}}
_BE_NODIFF = {"todo_id": "t_be", "todo_idx": 0, "project_id": "proj_be", "branch": "",
              "commit_sha": "", "ok": True, "diff_per_file": {}, "no_diff": True}
_FE_MS = {"todo_id": "t_fe", "todo_idx": 1, "project_id": "proj_fe", "branch": "sq/x",
          "commit_sha": "abc", "ok": True,
          "diff_per_file": {"src/a.ts": "+this.http.get('/api/orders');"}}
_COMPLETED = [{"todo_id": "t_be", "idx": 0, "ok": True, "milestones": [_BE_NODIFF]},
              {"todo_id": "t_fe", "idx": 1, "ok": True, "milestones": [_FE_MS]}]
_DELIVERED = {"proj_fe": [_FE_MS]}       # the push loop keeps only branch-bearing rows


def test_branchless_producer_is_bound_from_the_completed_ledger():
    # legacy (delivered map only): the producer todo is invisible
    _d, p_old = fc.collect_finalize_todo_diffs(_DELIVERED, _PROJECTS)
    assert "t_be" not in p_old and 0 not in p_old
    # audited: EVERY completed milestone binds, under both keys
    diffs, projs = fc.collect_finalize_todo_diffs(_DELIVERED, _PROJECTS, _COMPLETED)
    assert projs["t_be"] is _PROJECTS["proj_be"] and projs[0] is _PROJECTS["proj_be"]
    assert projs["t_fe"] is _PROJECTS["proj_fe"] and diffs["t_fe"] == _FE_MS["diff_per_file"]
    assert diffs["t_be"] == {}
    assert fc.finalize_todo_index(_COMPLETED, _DELIVERED) == {0: "t_be", 1: "t_fe"}
    # failure-dict shape (no todo_idx on the milestone) falls back to the todo's idx
    idx = fc.finalize_todo_index(
        [{"todo_id": "t_x", "idx": 3, "milestones": [{"todo_id": "t_x", "project_id": "proj_be", "branch": ""}]}], {})
    assert idx == {3: "t_x"}


def test_no_diff_producer_is_judged_via_atlas_not_party_resolution():
    from v2.contracts.verifier import verify_spec_finalize
    contract = {"id": "orders", "type": "http_api",
                "endpoint": {"method": "GET", "path": "/api/orders"},
                "producer": {"project_id": "proj_be", "todo_id": "t_be", "todo_idx": 0},
                "consumers": [{"project_id": "proj_fe", "todo_id": "t_fe", "todo_idx": 1}]}
    served = lambda project: ([{"method": "GET", "path": "/api/orders"}]      # noqa: E731
                              if (project or {}).get("id") == "proj_be" else [])

    d_old, p_old = fc.collect_finalize_todo_diffs(_DELIVERED, _PROJECTS)
    r_old = verify_spec_finalize(contracts=[contract], todo_diffs=d_old, todo_projects=p_old,
                                 tenant_id="t", producer_routes_lookup=served)
    assert "producer_party_resolved" in {v["check"] for v in r_old.verdicts}   # the bug

    d_new, p_new = fc.collect_finalize_todo_diffs(_DELIVERED, _PROJECTS, _COMPLETED)
    r_new = verify_spec_finalize(contracts=[contract], todo_diffs=d_new, todo_projects=p_new,
                                 tenant_id="t", producer_routes_lookup=served)
    checks = {v["check"]: v for v in r_new.verdicts}
    assert "producer_party_resolved" not in checks
    assert checks["producer_preexisting"]["passed"] is True
    assert "orders" not in r_new.unresolved_producers


def test_superseded_attempt_diff_never_merges_over_the_retry():
    attempt1 = {"todo_id": "t_be", "todo_idx": 0, "project_id": "proj_be", "branch": "sq/a",
                "diff_per_file": {"Old.cs": "+[HttpGet(\"wrong\")]"}}
    attempt2 = {"todo_id": "t_be", "todo_idx": 0, "project_id": "proj_be", "branch": "sq/a",
                "diff_per_file": {"New.cs": "+[HttpGet(\"right\")]"}}
    completed = [{"todo_id": "t_be", "idx": 0, "ok": False, "milestones": [attempt1]},
                 {"todo_id": "t_be", "idx": 0, "ok": True, "milestones": [attempt2]}]
    diffs, _p = fc.collect_finalize_todo_diffs({"proj_be": [attempt1, attempt2]}, _PROJECTS, completed)
    assert diffs["t_be"] == {"New.cs": "+[HttpGet(\"right\")]"}
    assert diffs[0] == diffs["t_be"]
    # the same todo on TWO projects keeps both latest diffs
    other = {"todo_id": "t_be", "todo_idx": 0, "project_id": "proj_fe", "branch": "sq/b",
             "diff_per_file": {"x.ts": "+x"}}
    diffs, _p = fc.collect_finalize_todo_diffs(
        {}, _PROJECTS, completed + [{"todo_id": "t_be", "idx": 0, "milestones": [other]}])
    assert diffs["t_be"] == {"New.cs": "+[HttpGet(\"right\")]", "x.ts": "+x"}


def test_pipeline_finalize_uses_the_completed_ledger():
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "_idx_to_id = _fc.finalize_todo_index(completed, milestones_per_project)" in body
    assert "milestones_per_project, all_projects, completed)" in body
    assert "completed_todos=completed," in body        # zero-contract pass too


# ── 3. no branch protection; seed on the GitHub default branch ──

def test_finalize_never_touches_branch_protection():
    """2026-10-22 owner decision: merge enforcement on customer repos is not
    SquadCode's business — finalize posts the status only (autoprotect removed)."""
    from v2.orchestration import spec_pipeline_v2 as sp
    assert not hasattr(sp, "_autoprotect_target_repos")
    src = inspect.getsource(sp._publish_contract_statuses)
    assert "autoprotect" not in src and "publish_spec_contract_statuses(" in src


def test_compliance_seed_probes_the_github_default_branch(monkeypatch):
    import sys
    import types

    from pr_lifecycle import pr as prm

    async def _def_branch(repo_full, token):
        return "master"
    monkeypatch.setattr(prm, "resolve_default_branch", _def_branch)
    assert _run(compliance_seed.resolve_protected_branch("o/r", "tok")) == "master"

    # the sweep: projects row says `main`-ish nothing; GitHub says master → seed_repo gets master
    cur = _patch_db(monkeypatch, _FakeCur(rows=[{"tenant_id": "t", "repos": {"main": "https://github.com/o/r.git"},
                                                 "default_branch": "develop"}]))
    stub = types.ModuleType("api.github_app")

    async def _tok(tenant_id, repo_full):
        return "tok"
    stub.get_token_for_tenant = _tok
    monkeypatch.setitem(sys.modules, "api.github_app", stub)
    got: list = []

    async def _seed(client, repo_full, token, branch):
        got.append((repo_full, branch))
        return 0
    monkeypatch.setattr(compliance_seed, "seed_repo", _seed)
    res = _run(compliance_seed.seed_compliance_once())
    assert got == [("o/r", "master")] and res["repos"] == 1
    assert "default_branch" not in cur.calls[0][0]      # the projects column is no longer read


# ── 4. zombie-opened PR is never status-less ──────────────────────────────

_ZOMBIE_ROWS = [
    {"id": "m1", "status": "complete", "pr_url": "", "pr_branch": "sq/x", "commit_sha": "abc123",
     "project_id": "p", "spec_id": "sp", "session_id": "sess"},
    {"id": "p", "name": "proj", "repos": {}, "settings": {}, "workspace_id": "w", "tenant_id": "t"},
    {"id": "sess", "data": {}},
    {"analysis": {"intent": "Do the thing"}, "user_message": "hi"},
]


class _SeqCur(_FakeCur):
    def __init__(self, rows):
        super().__init__(rows)
        self._i = -1

    def execute(self, sql, params=None):
        self._i += 1
        self.calls.append((sql, tuple(params or ())))

    def fetchone(self):
        return self.rows[self._i] if self._i < len(self.rows) else None


def _zombie_env(monkeypatch, posted):
    import v2.orchestration.spec_pipeline as sp_facade
    from pr_lifecycle import pr as prm
    from v2.contracts import contract_status
    _patch_db(monkeypatch, _SeqCur(list(_ZOMBIE_ROWS)))

    async def _open(**k):
        return "https://github.com/o/r/pull/9", ""

    async def _none(project, branch):
        return None

    async def _post(**kw):
        posted.append(kw)
        return True

    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _open)
    monkeypatch.setattr(sp_facade, "_project_repo_slug", lambda project: "o/r")
    monkeypatch.setattr(prm, "_gh_token", lambda repo_full: "tok")
    monkeypatch.setattr(fr, "_branch_exists_on_remote", _none)
    monkeypatch.setattr(fr, "_branch_has_commits_vs_base", _none)
    monkeypatch.setattr(contract_status, "post_commit_status", _post)


def test_zombie_open_posts_pending_contract_status_on_head(monkeypatch):
    posted: list = []
    _zombie_env(monkeypatch, posted)
    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is True and res["pr_url"].endswith("/pull/9")
    assert len(posted) == 1
    p = posted[0]
    assert p["repo_full"] == "o/r" and p["sha"] == "abc123" and p["state"] == "pending"
    assert p["description"] == "verdict not yet reported by finalize"
    assert p["target_url"] == res["pr_url"] and p["github_token"] == "tok"


def test_recovery_agent_zombie_path_goes_through_the_shared_opener():
    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_pr_open_zombies)
    assert "open_pr_for_zombie_milestone as _open_zombie_pr" in src
    opener = inspect.getsource(fr.open_pr_for_zombie_milestone)
    assert "await post_pending_contract_status_for_zombie(" in opener


# ── 5. one shared field is not the same DTO ───────────────────────────────

def test_single_shared_field_across_different_dtos_is_not_a_mismatch():
    # `id` shared by an orders DTO and a users DTO → NOT the same DTO → silent
    r = dto_guard.detect_dto_mismatch({"id", "total", "currency"}, {"id", "name", "email"})
    assert r["mismatch"] is False and r["consumer_only"] == []
    # two shared fields → same DTO → the odd one is a real mismatch
    r = dto_guard.detect_dto_mismatch({"id", "total", "currency"}, {"id", "total", "amount"})
    assert r["mismatch"] is True and r["consumer_only"] == ["amount"]
    # a 1-field producer: 1 shared = 100% of the smaller side → still compared
    r = dto_guard.detect_dto_mismatch({"id"}, {"id", "name"})
    assert r["mismatch"] is True and r["consumer_only"] == ["name"]
    assert dto_guard.same_dto_overlap(1, 3, 3) is False
    assert dto_guard.same_dto_overlap(1, 2, 5) is True      # 50% of the smaller set
    assert dto_guard.same_dto_overlap(2, 9, 9) is True
    assert dto_guard.same_dto_overlap("1", 2, 2) is False   # junk → never judged


def test_real_incident_fixture_still_flags():
    # spec_77d21d: orderId + selectedCourseIds shared → same DTO → the *Ids drift is caught
    r = dto_guard.detect_dto_mismatch(
        {"orderId", "selectedCourseIds", "skippedCourses", "extendedCourses"},
        {"orderId", "selectedCourseIds", "skippedCourseIds", "extendedCourseIds"})
    assert r["mismatch"] is True
    assert set(r["consumer_only"]) == {"skippedCourseIds", "extendedCourseIds"}


def test_register_spec_contracts_logs_the_swallowed_db_error(monkeypatch):
    _patch_db(monkeypatch, _FakeCur(raise_on_execute=RuntimeError("connection refused")))
    warned: list = []
    monkeypatch.setattr(contract_registry, "_reg_log",
                        lambda: NS(warning=lambda *a, **k: warned.append(a),
                                   debug=lambda *a, **k: None, info=lambda *a, **k: None))
    n = contract_registry.register_spec_contracts(
        spec_id="spec_abc", tenant_id="t", workspace_id="w", contracts=[_CONTRACT])
    assert n == 0
    assert warned and "registry write failed" in warned[0][0]
    assert "connection refused" in str(warned[0][-1])


def test_pipeline_wires_notify_through_safe_send():
    from v2.orchestration import spec_pipeline_v2 as sp
    body = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert "notify=lambda _t: _safe_send(wa_send, phone, _t, channel, chat_id)," in body
