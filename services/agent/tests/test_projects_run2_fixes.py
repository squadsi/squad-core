"""test_projects_run2_fixes — gaps found in the Projects sandbox real run
(2026-10-25), fixed before the second (multi-milestone) run:

  1. GitHub App webhook: a merged PR stamps specs.merged_at + enqueues ONE atlas
     re-index (same path as the repo webhook, idempotent across both);
  2. sibling scope: each planned spec's brief is fenced to its own scope, and a
     brief covering a sibling is warned about at plan time;
  3. a step the A skipped is recorded 'skipped' (not 'merged'), counts as done;
  4. wording after the LAST goal; pipeline lines follow the session language;
  5. /project new repos= accepts the GitHub repo name.
No DB, no network.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import pathlib
import sys
import types

import pytest

from initiatives import execution, gates, plan_store, store
from initiatives import plan as pl

pytestmark = pytest.mark.unit

T = "tenant_r2"


# ── 1. PR merged: one side-effect path for both webhooks ──────────────────

@pytest.fixture
def merged_env(monkeypatch):
    import webhooks.github as gh
    from initiatives import timestamps
    from utils import once
    once._reset_for_tests()
    calls = {"stamp": [], "index": []}
    monkeypatch.setattr(timestamps, "stamp_merged_for_pr_url",
                        lambda url: calls["stamp"].append(url) or 1)
    monkeypatch.setattr(gh, "_find_project_for_repo",
                        lambda repo: "proj_sb" if repo == "acme-org/sb" else None)
    import identity.resolver as res
    monkeypatch.setattr(res, "load_json", lambda name: {"proj_sb": {"repos": {"sb": "acme-org/sb"},
                                                                   "admins": ["u1"]}})

    async def _enq(pid, proj, admins, force_full=False):
        calls["index"].append((pid, admins, force_full))
    monkeypatch.setitem(sys.modules, "job_queue.enqueue",
                        types.SimpleNamespace(enqueue_indexing=_enq))
    yield gh, calls
    once._reset_for_tests()


def test_on_pr_merged_stamps_and_reindexes_once(merged_env):
    gh, calls = merged_env
    url = "https://github.com/acme-org/sb/pull/3"
    out = asyncio.run(gh.on_pr_merged("acme-org/sb", url, 3, source="github_app"))
    assert out["reindex"] == "enqueued" and out["stamped"] == 1
    assert calls["index"] == [("proj_sb", ["u1"], False)]
    # the repo webhook (or a redelivery) for the same merge: stamp is
    # idempotent in SQL, the re-index is NOT enqueued twice
    out2 = asyncio.run(gh.on_pr_merged("acme-org/sb", url + "/", 3, source="repo_webhook"))
    assert out2["reindex"] == "duplicate" and len(calls["index"]) == 1
    assert calls["stamp"] == [url, url + "/"]
    # unknown repo → stamp only; no PR url → nothing
    assert asyncio.run(gh.on_pr_merged("Other/x", url.replace("sb", "x"), 1))["reindex"] == "no_project"
    assert asyncio.run(gh.on_pr_merged("acme-org/sb", "", 1))["reindex"] == "no_pr"


def test_on_pr_merged_enqueue_failure_releases_claim(merged_env, monkeypatch):
    gh, calls = merged_env
    url = "https://github.com/acme-org/sb/pull/4"

    async def _boom(*a, **k):
        raise RuntimeError("redis down")
    monkeypatch.setitem(sys.modules, "job_queue.enqueue",
                        types.SimpleNamespace(enqueue_indexing=_boom))
    assert asyncio.run(gh.on_pr_merged("acme-org/sb", url, 4))["reindex"] == "failed"

    async def _ok(pid, proj, admins, force_full=False):
        calls["index"].append(pid)
    monkeypatch.setitem(sys.modules, "job_queue.enqueue",
                        types.SimpleNamespace(enqueue_indexing=_ok))
    assert asyncio.run(gh.on_pr_merged("acme-org/sb", url, 4))["reindex"] == "enqueued"


def test_merged_at_stamp_is_first_stamp_wins():
    from initiatives import timestamps
    assert "COALESCE(merged_at, NOW())" in timestamps._SQL_MERGED_BY_PR


def _app_post(monkeypatch, payload):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.github_app as ga
    import webhooks.github as gh
    from v2 import merged_final_state as mfs
    seen = []

    async def _mf(payload, *, signed=True):
        return []

    async def _om(repo, url, number=None, *, source=""):
        seen.append((repo, url, number, source))
        return {}
    monkeypatch.setattr(mfs, "handle_pull_request", _mf)
    monkeypatch.setattr(gh, "on_pr_merged", _om)
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "s3")
    app = FastAPI()
    app.include_router(ga.router)
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"s3", body, hashlib.sha256).hexdigest()
    r = TestClient(app).post("/api/github/webhook", content=body,
                             headers={"X-GitHub-Event": "pull_request",
                                      "X-Hub-Signature-256": sig})
    assert r.status_code == 200
    return seen


def _pr_payload(merged: bool):
    return {"action": "closed", "number": 5,
            "repository": {"full_name": "acme-org/sb"},
            "pull_request": {"merged": merged, "number": 5,
                             "html_url": "https://github.com/acme-org/sb/pull/5"}}


def test_github_app_webhook_merged_runs_on_pr_merged(monkeypatch):
    seen = _app_post(monkeypatch, _pr_payload(True))
    assert seen == [("acme-org/sb", "https://github.com/acme-org/sb/pull/5", 5,
                     "github_app")]


def test_github_app_webhook_closed_unmerged_does_not(monkeypatch):
    assert _app_post(monkeypatch, _pr_payload(False)) == []


# ── 2. sibling scope isolation ───────────────────────────────────────────

SANDBOX = [
    {"title": "Tag model and tags API", "brief": "Add an in-memory tag store with POST /tags.",
     "depends_on": []},
    {"title": "Tags on notes", "depends_on": ["Tag model and tags API"],
     "brief": "Notes accept a tags list; deleting a tag removes it from notes; the notes "
              "list can filter by a single tag."},
    {"title": "Filter notes by tag", "depends_on": ["Tags on notes"],
     "brief": "GET /notes?tag=x returns only notes with that tag."},
]


def test_sibling_overlap_detected_and_warned_first():
    ov = pl.sibling_overlaps(SANDBOX)
    assert {"spec": "Tags on notes", "sibling": "Filter notes by tag",
            "shared": ["filter", "notes", "tag"]} in ov
    # a spec relying on its DEPENDENCY is not a bleed
    assert not any(o["spec"] == "Filter notes by tag" and o["sibling"] == "Tags on notes"
                   for o in ov)
    v = pl.validate_specs(SANDBOX)
    assert "also seems to cover sibling 'Filter notes by tag'" in v["warnings"][0]
    assert not v["errors"]


def test_no_overlap_for_distinct_specs():
    specs = [{"title": "Export notes to CSV", "brief": "GET /notes/export.csv streams notes."},
             {"title": "Archive a note", "brief": "POST /notes/{id}/archive hides it."},
             {"title": "Archived notes view", "brief": "GET /notes?archived=true.",
              "depends_on": ["Archive a note"]}]
    assert pl.sibling_overlaps(specs) == []


def test_scope_block_fences_siblings():
    es = dict(SANDBOX[1], status="planned")
    sib = [dict(SANDBOX[0], status="merged"), es, dict(SANDBOX[2], status="planned")]
    fence = pl.scope_block(es, sib)
    assert "In scope: ONLY 'Tags on notes'" in fence
    out_part = fence.split("Already done")[0]
    assert "- Filter notes by tag: GET /notes?tag=x" in out_part
    assert "Do NOT implement" in fence
    assert "Already done by earlier steps" in fence and "- Tag model and tags API" in fence
    assert pl.scope_block(es, [es]) == ""
    assert "must NOT overlap" in pl.PLAN_SYSTEM and "must NOT overlap" in pl.DETAIL_SYSTEM


def test_prepare_appends_scope_fence_to_brief(monkeypatch):
    from initiatives import memory
    monkeypatch.setattr(memory, "select", lambda *a, **k: {"ids": [], "tokens": 0, "block": "",
                                                           "decisions": []})
    monkeypatch.setattr(memory, "inject", lambda text, block: text)
    monkeypatch.setattr(memory, "check_contradiction", lambda *a, **k: {})
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)
    specs = [dict(s, id=i + 1, epic_id=1, status="planned") for i, s in enumerate(SANDBOX)]
    out = asyncio.run(execution.prepare(T, {"id": "ini_1", "name": "Notes"},
                                        {"outcome": "tags", "specs": specs}, specs[1]))
    assert out["brief"].startswith(SANDBOX[1]["brief"])
    assert "Out of scope" in out["brief"] and "- Filter notes by tag" in out["brief"]


# ── 3. skipped ≠ merged ─────────────────────────────────────────────────

_MIG = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
        / "094_epic_specs_skipped.py")


def test_migration_094_is_a_superset_check():
    stub = types.ModuleType("alembic")
    stub.op = types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig094", _MIG)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    assert m.revision == "094" and m.down_revision == "093"
    assert set(m.OLD_STATUSES) < set(m.STATUSES) and "skipped" in m.STATUSES
    assert "NOT VALID" in m.STATUS_CHECK_UP and "VALIDATE CONSTRAINT" in m.VALIDATE
    assert "DROP COLUMN" not in m.STATUS_CHECK_UP and "DELETE" not in m.STATUS_CHECK_UP


def test_skip_answer_records_skipped(monkeypatch):
    upd, ev = [], []
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {
        "id": i, "brief": "b", "status": "failed", "initiative_id": "ini_1", "epic_id": 1})
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append(f))
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: ev.append(kind))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    res = execution.on_answer(tenant_id=T, initiative_id="ini_1",
                              question={"id": 9, "subject_kind": "epic_spec", "subject_key": "3"},
                              answer="skip", user_id="u_a")
    assert res == {"skipped_epic_spec": 3}
    assert upd[-1]["status"] == "skipped" and ev == ["skipped_by_a"]


def test_mark_skipped_falls_back_before_migration(monkeypatch):
    seen = []

    def upd(t, i, **f):
        seen.append(f["status"])
        if f["status"] == "skipped":
            raise RuntimeError("violates check constraint epic_specs_status_check")
    monkeypatch.setattr(plan_store, "update_epic_spec", upd)
    assert execution.mark_skipped(T, 3, "b") == "merged" and seen == ["skipped", "merged"]


def test_skipped_counts_as_done_everywhere():
    from v2.epics import merge_watch
    from v2.epics.orchestrator import phase_status_from_specs
    assert "skipped" in execution.DONE
    assert phase_status_from_specs(["merged", "skipped"]) == "complete"
    assert phase_status_from_specs(["skipped", "pr_open"]) == "active"
    assert merge_watch.phase_complete(["skipped", "merged"])
    assert execution.roll_up([{"status": "merged"}, {"status": "skipped"}]) == "complete"
    ms = [{"specs": [{"title": "A", "status": "merged"}, {"title": "B", "status": "skipped"},
                     {"title": "C", "status": "planned", "depends_on": ["B"], "id": 3,
                      "repo": "r"}]}]
    merged = {t.lower() for t in plan_store.merged_titles(ms)}
    assert merged == {"a", "b"}
    picked, _ = execution.select_for_dispatch(ms[0]["specs"], merged=merged)
    assert [p["id"] for p in picked] == [3]


def test_tree_and_status_show_skipped():
    from commands.handlers import project_exec
    ms = [{"id": 1, "epic_id": 1, "n": 1, "feature_title": "F", "status": "active",
           "outcome": "Goal", "specs": [{"title": "A", "status": "merged", "repo": "r"},
                                        {"title": "B", "status": "skipped", "repo": "r"}]}]
    txt = project_exec.render_tree({"name": "P"}, ms, "en", True)
    assert "[skipped] B" in txt and "[merged] A" in txt


def test_done_card_names_skipped_steps(monkeypatch):
    from initiatives import approvals
    sent = []

    async def req(**k):
        sent.append(k)
    monkeypatch.setattr(approvals, "request_decision", req)
    monkeypatch.setattr(gates, "_pending_for", lambda *a: None)
    monkeypatch.setattr(gates, "judge_done", lambda *a, **k: {})
    monkeypatch.setattr(gates, "_a_user", lambda *a: ({}, {"id": "u"}))
    bodies = []

    class Cur:
        pass

    class DB:
        import contextlib

        @contextlib.contextmanager
        def get_cursor(self):
            yield Cur()
    monkeypatch.setattr(plan_store, "_db", lambda: DB())
    monkeypatch.setattr(plan_store, "insert_decision", lambda cur, **k: bodies.append(k["body"]) or 7)
    m = {"id": 2, "epic_id": 1, "n": 1, "outcome": "Tags", "acceptance": ["try"],
         "specs": [{"title": "A", "status": "merged"}, {"title": "B", "status": "skipped"}]}
    asyncio.run(gates.ensure_done(T, {"id": "ini_1", "name": "P"}, m, [m]))
    assert bodies[0] == {"merged": ["A"], "skipped": ["B"]}
    assert "1 step(s) skipped by you: B" in sent[0]["en"]


# ── 4. wording + language ────────────────────────────────────────────────

def test_done_text_after_last_goal_never_promises_a_next_one():
    last = gates.done_confirmed_text(None, "en")
    assert "last goal" in last and "next one" not in last
    nxt = gates.done_confirmed_text({"outcome": "Export notes to CSV"}, "en")
    assert "Next goal: Export notes to CSV" in nxt and "check in" in nxt
    assert "آخر هدف" in gates.done_confirmed_text(None, "ar")


def test_pipeline_lines_follow_session_language():
    from v2.orchestration import spec_pipeline_v2 as sp
    from v2.orchestration import weighted_acceptance_scorer as was
    score = {"total": 3, "delivered": 3, "verified": 1, "unverifiable": 2, "weighted_pct": 100}
    assert was.customer_line(score, "en").startswith("📋 Acceptance criteria: 1/3 verified")
    assert sp._session_reply_lang({"phone": "epic:1:2", "context_summary": ""}) == "en"
    assert sp._session_reply_lang({"phone": "x", "context_summary": "[lang:ar]..."}) == "ar"
    en = sp.security_advisory_text("store is global", "en")
    assert en.startswith("⚠️ Squad's security review") and "مراجعة" not in en
    assert sp.security_advisory_text("x", "ar").startswith("⚠️ مراجعة Squad الأمنية")
    src = pathlib.Path(sp.__file__).read_text(encoding="utf-8")
    assert 'customer_line(_was_score, "ar"' not in src


def test_epic_session_seeds_the_project_language(monkeypatch):
    from v2.epics import driver
    from v2.orchestration import session_manager as sm
    monkeypatch.setattr(driver, "epic_lang", lambda phone: "ar" if phone == "epic:1:2" else "")
    monkeypatch.setattr(sm, "_cache_lang", lambda phone: "ar")
    assert sm._seed_lang("epic:1:2") == "ar"
    assert sm._seed_lang("epic:9:9") == "en"   # English / unknown project → English
    assert sm._seed_lang("+9665000") == "ar"   # normal users: the detector cache


def test_epic_lang_reads_the_project_kickoff_language(monkeypatch):
    from v2.epics import driver
    seen = []

    class DB:
        def fetch_one(self, sql, params):
            seen.append((sql, params))
            return {"lang": "ar"}
    monkeypatch.setattr(plan_store, "_db", lambda: DB())
    assert driver.epic_lang("epic:17:38") == "ar"
    assert "kickoff" in seen[0][0] and seen[0][1] == (17,)
    assert driver.epic_lang("+966") == "" and len(seen) == 1


# ── 5. repos= accepts the GitHub repo name ───────────────────────────────

REPOS = [{"project_id": "proj_a", "name": "Projects Sandbox", "workspace_id": "ws",
          "github": ["acme-org/squadcode-projects-sandbox"]},
         {"project_id": "proj_b", "name": "Web app", "workspace_id": "ws",
          "github": ["Acme/web"]},
         {"project_id": "proj_c", "name": "Web mirror", "workspace_id": "ws",
          "github": ["Other/web"]}]


def test_repo_refs_accept_github_names(monkeypatch):
    monkeypatch.setattr(store, "tenant_repos", lambda t: REPOS)
    ids = lambda refs: [r["project_id"] for r in store.resolve_repo_refs(T, refs)]  # noqa: E731
    assert ids(["squadcode-projects-sandbox"]) == ["proj_a"]
    assert ids(["acme-org/squadcode-projects-sandbox"]) == ["proj_a"]
    assert ids(["https://github.com/acme-org/squadcode-projects-sandbox.git"]) == ["proj_a"]
    assert ids(["Projects Sandbox", "1", "proj_a"]) == ["proj_a"]
    assert ids(["Acme/web"]) == ["proj_b"]
    with pytest.raises(store.StoreError):
        store.resolve_repo_refs(T, ["web"])          # ambiguous bare name
    with pytest.raises(store.StoreError):
        store.resolve_repo_refs(T, ["Evil/squadcode-projects-sandbox"])


def test_tenant_repos_exposes_github_names(monkeypatch):
    class DB:
        def fetch_all(self, sql, params):
            assert "repos" in sql
            return [{"id": "proj_a", "name": "Sandbox", "workspace_id": "ws",
                     "repos": '{"sb": "acme-org/sb", "bad": 3}'}]
    monkeypatch.setattr(store, "_db", lambda: DB())
    assert store.tenant_repos(T)[0]["github"] == ["acme-org/sb"]
