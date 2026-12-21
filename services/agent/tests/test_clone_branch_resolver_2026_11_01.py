"""2026-11-01 — one shared 'which branch to clone' resolver (workspace/branch_resolver.py).

Acme goal 1 (ini_677e5dfb8a / milestone 52): all steps merged, then the goal run
failed every 5 min: clone Acme/acmev1@main -> 'Remote branch main not found'
(Squad stored 'main'; GitHub default 'newversion')."""
import asyncio
import os

import pytest

from workspace import branch_resolver as br


class R:
    def __init__(self, status, js=None):
        self.status_code = status
        self._js = js or {}

    def json(self):
        return self._js


class FakeGH:
    def __init__(self, defaults, branches):
        self.defaults, self.branches, self.asked = defaults, branches, []

    def get(self, url, headers=None):
        self.asked.append(url)
        path = url.split("https://api.github.com/repos/", 1)[1]
        if "/branches/" in path:
            repo, b = path.split("/branches/", 1)
            return R(200 if b in self.branches.get(repo, ()) else 404)
        return R(200, {"default_branch": self.defaults[path]}) if path in self.defaults else R(404)


class FakeDB:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def fetch_one(self, sql, params):
        self.sql.append((sql, params))
        if sql.startswith("SELECT"):
            r = self.rows.get(params[0])
            return dict(r) if r else None
        if sql.startswith("UPDATE"):
            pid, stored = params[-2], params[-1]
            r = self.rows.get(pid)
            if not r or (r.get("default_branch") or "main") != stored:
                return None
            vals = list(params[:-2])
            if "default_branch = %s" in sql:
                r["default_branch"] = vals.pop(0)
            if "repos = %s::jsonb" in sql:
                import json
                r["repos"] = json.loads(vals.pop(0))
            return {"id": pid}
        return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    br._default_cache.clear()
    br._exists_cache.clear()
    audits = []
    from security import audit
    monkeypatch.setattr(audit, "record", lambda action, **k: audits.append((action, k)) or 1)
    yield audits
    br._default_cache.clear()
    br._exists_cache.clear()


def _gh():
    return FakeGH({"Acme/acmev1": "newversion", "Acme/acmeapp": "review",
                   "Acme/landing": "master", "Acme/acmeAI": "main"},
                  {"Acme/acmev1": {"newversion"}, "Acme/acmeapp": {"review"},
                   "Acme/landing": {"master"}, "Acme/acmeAI": {"main", "dev"}})


def test_configured_branch_that_exists_is_kept():
    gh = _gh()
    assert br.resolve_clone_branch("Acme/acmeAI", "main", token="t", http=gh) == "main"
    assert br.resolve_clone_branch("Acme/acmeAI", "dev", token="t", http=gh) == "dev"


def test_missing_configured_branch_falls_back_to_github_default_and_heals(_clean):
    gh = _gh()
    db = FakeDB({"proj_v1": {"id": "proj_v1", "tenant_id": "tenant_a",
                             "repos": {"acmev1": "Acme/acmev1"},
                             "default_branch": "main"}})
    got = br.resolve_clone_branch("Acme/acmev1", "main", token="t",
                                  project_id="proj_v1", site="goal_run", http=gh, db_mod=db)
    assert got == "newversion"
    assert db.rows["proj_v1"]["default_branch"] == "newversion"
    (action, k), = _clean
    assert action == "project.default_branch_healed" and k["target"] == "proj_v1"
    assert k["details"]["from"] == "main" and k["details"]["to"] == "newversion"
    assert k["tenant_id"] == "tenant_a"
    # healed -> next resolve with the stored value needs no fallback / no second audit
    assert br.resolve_clone_branch("Acme/acmev1", "newversion", token="t",
                                   project_id="proj_v1", http=gh, db_mod=db) == "newversion"
    assert len(_clean) == 1


def test_all_three_acme_defaults():
    gh = _gh()
    for repo, real in (("Acme/acmev1", "newversion"),
                       ("Acme/acmeapp", "review"), ("Acme/landing", "master")):
        assert br.resolve_clone_branch(repo, "main", token="t", http=gh) == real


def test_default_branch_is_cached():
    gh = _gh()
    br.resolve_clone_branch("Acme/landing", "main", token="t", http=gh)
    n = len(gh.asked)
    br.resolve_clone_branch("Acme/landing", "main", token="t", http=gh)
    assert len(gh.asked) == n          # exists(404) + default both cached
    br.invalidate("Acme/landing")
    br.resolve_clone_branch("Acme/landing", "main", token="t", http=gh)
    assert len(gh.asked) == 2 * n


def test_github_unreachable_keeps_configured():
    class Down:
        def get(self, url, headers=None):
            raise OSError("down")
    assert br.resolve_clone_branch("Acme/acmev1", "main", token="t", http=Down()) == "main"
    assert br.resolve_clone_branch("Acme/acmev1", "", token="t", http=Down()) == "main"


def test_no_configured_branch_uses_default():
    assert br.resolve_clone_branch("Acme/acmeapp", None, token="t", http=_gh()) == "review"


def test_heal_respects_concurrent_edit_and_secondary_repo(_clean):
    db = FakeDB({"p": {"id": "p", "tenant_id": "t", "default_branch": "develop",
                       "repos": {"a": "Acme/acmev1"}},
                 "q": {"id": "q", "tenant_id": "t", "default_branch": "main",
                       "repos": {"x": "o/other", "v1": "Acme/acmev1"}}})
    assert br.heal_project_branch("p", "Acme/acmev1", "main", "newversion", db_mod=db) is False
    assert db.rows["p"]["default_branch"] == "develop"
    assert br.heal_project_branch("q", "Acme/acmev1", "main", "newversion", db_mod=db) is False
    assert db.rows["q"]["default_branch"] == "main" and _clean == []


def test_heal_updates_repos_entry_branch(_clean):
    db = FakeDB({"p": {"id": "p", "tenant_id": "t", "default_branch": "main",
                       "repos": {"v1": {"url": "Acme/acmev1", "branch": "main"}}}})
    assert br.heal_project_branch("p", "Acme/acmev1", "main", "newversion", db_mod=db)
    assert db.rows["p"]["repos"]["v1"]["branch"] == "newversion"
    assert db.rows["p"]["default_branch"] == "newversion"


def test_missing_branch_error_detection():
    assert br.is_missing_branch_error(
        "warning: Could not find remote branch main to clone.\nfatal: Remote branch main not found in upstream origin")
    assert not br.is_missing_branch_error("fatal: Authentication failed")


def test_goal_run_resolves_branch_before_clone(monkeypatch, tmp_path):
    from initiatives import goal_run, plan_store, store
    monkeypatch.setattr(goal_run, "runs_root", lambda: str(tmp_path))
    monkeypatch.setattr(store, "initiative_repos", lambda t, i, role=None: [{"project_id": "proj_v1"}])
    monkeypatch.setattr(store._db(), "fetch_one",
                        lambda sql, p: {"repos": {"acmev1": "Acme/acmev1"},
                                        "default_branch": "main"})
    seen = []

    def _res(repo, configured, **k):
        seen.append((repo, configured, k.get("project_id"), k.get("site")))
        return "newversion"
    monkeypatch.setattr(br, "resolve_clone_branch", _res)
    cloned = []
    monkeypatch.setattr(goal_run, "_clone", lambda gh, b, dest, tok: cloned.append((gh, b)))

    async def _exec(*a, **k):
        return {"verdict": goal_run.PASSED}
    monkeypatch.setattr(goal_run, "execute", _exec)
    monkeypatch.setattr(goal_run, "_upload_shots", lambda rec, prefix: None)
    import v2.epics.merge_watch as mw
    monkeypatch.setattr(mw, "_token_for", lambda gh: "")
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)
    rec = asyncio.run(goal_run.run_for_milestone("t", {"id": "ini_x"}, {"id": 52, "epic_id": 9}))
    assert cloned == [("Acme/acmev1", "newversion")]
    assert seen == [("Acme/acmev1", "main", "proj_v1", "goal_run")]
    assert rec["verdict"] == goal_run.PASSED


def test_goal_run_clone_retries_on_github_default(monkeypatch, tmp_path):
    from initiatives import goal_run
    calls = []

    class P:
        def __init__(self, rc, err=""):
            self.returncode, self.stderr, self.stdout = rc, err, ""

    def _run(cmd, **k):
        calls.append(cmd)
        if cmd[1] == "clone":
            b = cmd[cmd.index("--branch") + 1]
            return P(0) if b == "newversion" else P(128, "fatal: Remote branch main not found in upstream origin")
        return P(0)
    monkeypatch.setattr(goal_run.subprocess, "run", _run)
    monkeypatch.setattr(br, "github_default_branch", lambda repo, tok=None, **k: "newversion")
    goal_run._clone("Acme/acmev1", "main", str(tmp_path / "v1"), "")
    clones = [c for c in calls if c[1] == "clone"]
    assert [c[c.index("--branch") + 1] for c in clones] == ["main", "newversion"]


def test_every_clone_site_uses_the_shared_resolver():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("initiatives/goal_run.py", "v2/runtime_diag/wiring.py", "v2/contracts/route_truth.py",
                "v2/orchestration/spec_pipeline_v2.py", "v2/orchestration/spec_pipeline.py",
                "indexer/scanner.py", "workspace/local_repo.py", "initiatives/design_check.py"):
        with open(os.path.join(here, rel)) as f:
            assert "branch_resolver" in f.read(), rel


# ── goal_run.latest() reads epic_events rows (data_json) + bounded infra retry ──

def _rows(*recs):
    return [{"epic_id": 29, "data_json": dict(r, milestone=52), "ts": None} for r in recs]


def test_latest_reads_data_json_rows(monkeypatch):
    from initiatives import goal_run, plan_store
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: _rows(
        {"verdict": "not_run", "reason": "x"}, {"verdict": "passed", "run_id": "r2"}))
    assert goal_run.latest({"epic_id": 29, "id": 52})["run_id"] == "r2"
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: [
        {"epic_id": 29, "data_json": '{"milestone": 52, "verdict": "failed"}', "ts": None}])
    assert goal_run.latest({"epic_id": 29, "id": 52})["verdict"] == "failed"
    assert goal_run.latest({"epic_id": 29, "id": 53}) is None


def _gate(monkeypatch, rows):
    from initiatives import goal_run, plan_store
    monkeypatch.setattr(goal_run, "enabled", lambda: True)
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: rows)
    started = []

    async def _run(*a, **k):
        started.append(a)
    monkeypatch.setattr(goal_run, "run_for_milestone", _run)
    goal_run._running.pop(52, None)
    m = {"id": 52, "epic_id": 29, "specs": []}

    async def go():
        out = await goal_run.gate("t", {"id": "ini"}, m)
        await asyncio.sleep(0)
        return out
    out = asyncio.run(go())
    goal_run._running.pop(52, None)
    return out, started


CLONE = "RuntimeError: clone Acme/acmev1@main failed: Remote branch main not found"


def test_gate_reruns_after_legacy_clone_failures(monkeypatch):
    out, started = _gate(monkeypatch, _rows(*[{"verdict": "not_run", "reason": CLONE}] * 10))
    assert out["state"] == "running" and len(started) == 1


def test_gate_ready_after_three_flagged_infra_failures(monkeypatch):
    rows = _rows(*([{"verdict": "not_run", "reason": CLONE}] * 5
                   + [{"verdict": "not_run", "reason": CLONE, "infra": True}] * 3))
    out, started = _gate(monkeypatch, rows)
    assert out["state"] == "ready" and out["record"]["infra"] and not started


def test_gate_ready_on_real_verdicts_and_not_runnable(monkeypatch):
    for rec in ({"verdict": "passed"}, {"verdict": "failed"},
                {"verdict": "not_run", "reason": "no runnable front-end found"}):
        out, started = _gate(monkeypatch, _rows(rec))
        assert out["state"] == "ready" and not started, rec
