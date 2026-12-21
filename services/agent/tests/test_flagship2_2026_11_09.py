"""flagship2 2026-11-09 (owner approved 10:50 UTC): the 'turn on' flags from the
flag review become effective by CODE DEFAULT (owner rule: features default ON, the flag
is a rollback switch), and migration-authoring goes OFF for real (env > flag store >
default) after its useful exec guards moved to exec-scaffold-guard (default ON).

Synthetic fixtures only — made-up repos, entities, migrations and todos; no customer code.
"""
from __future__ import annotations

import asyncio
import os
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

import exec_build_budget as ebb  # noqa: E402
import flags  # noqa: E402
import flags.service as fsvc  # noqa: E402
from v2 import migration_check as mc  # noqa: E402
from v2.agents.planning import migration_authoring as mau  # noqa: E402

ENV = ("SQ_EXEC_SCAFFOLD_TIMEOUT_S", "SQ_EXEC_SLEEP_MAX_S")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for f in ENV:
        monkeypatch.delenv(f, raising=False)
    ebb._reset_for_tests()
    yield
    ebb._reset_for_tests()


def _store(monkeypatch, rows: dict):
    """A fake flag store: {key: value}; everything else is unset (None)."""
    def fake_get(key, tenant_id=None, user_id=None, default=None, **kw):
        return rows.get(key, default)

    def fake_is_on(key, tenant_id=None, user_id=None, default=False):
        if key not in rows:
            return default
        return str(rows[key]).strip().lower() in ("1", "true", "yes", "on")
    monkeypatch.setattr(fsvc, "get", fake_get)
    monkeypatch.setattr(flags, "is_on", fake_is_on)


def test_zero_contract_route_check_default_on(monkeypatch):
    from v2.contracts import contract_registry as cr
    seen = {}

    def fake_is_on(key, tenant_id=None, user_id=None, default=False):
        seen[key] = default
        return default
    monkeypatch.setattr(flags, "is_on", fake_is_on)
    r = cr.run_zero_contract_route_check(tenant_id="t", todo_diffs={}, todo_projects={},
                                         spec_id="s", tenant_projects=[], force=False)
    assert seen["route_existence"] is True and r.get("skipped") != "flag_off"


def test_coverage_evidence_credit_default_on(monkeypatch):
    _store(monkeypatch, {})
    from v2.validators import coverage_graph as cg
    res = cg.CoverageResolution(detection_path="covers_graph")
    monkeypatch.setattr("v2.validators.spec_contract._evidence_auto_credit", lambda u, c: {"gap b": "todo 1"})
    res.uncovered = ["gap b (partial)"]
    res.items = []
    cg._apply_evidence_credit(res, [{"component": "gap b"}], [])
    assert res.credit_enforced is True and res.uncovered == []


def test_write_guard_strict_raises_only_on_a_real_violation(monkeypatch):
    from v2 import write_guards as wg
    _store(monkeypatch, {})
    wg.guard_milestone_completion("m1", "complete", error="")                      # clean → no raise
    wg.guard_spec_completion("s1", "completed", pr_url_in_write=None, prev_pr_url=None,
                             milestones=[{"pr_url": "https://example.test/pr/1"}])
    with pytest.raises(wg.WriteGuardError):
        wg.guard_milestone_completion("m1", "complete", error="clone failed")


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "widgets-api"
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    return str(d)


# ── autogen path is taken at the entity step (no M1 deferral while authoring is off) ──
ENTITY = "Acme.Data/Models/Widget.cs"
DIFF = "+++ b/Acme.Data/Models/Widget.cs\n+    public DateTime? firstSeen { get; set; }\n"


class _R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr, self.ok, self.error = rc, out, "", rc == 0, ""


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _csproj(root, rel, web=False):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('<Project Sdk="Microsoft.NET.Sdk.Web"/>' if web else
                 '<Project><ItemGroup><PackageReference Include="Microsoft.EntityFrameworkCore"/>'
                 '</ItemGroup></Project>')


@pytest.fixture
def efrepo(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _csproj(root, "Acme.Data/Acme.Data.csproj")
    _csproj(root, "Acme.Api/Acme.Api.csproj", web=True)
    (root / "Acme.Data/Migrations").mkdir(parents=True)
    (root / "Acme.Data/Migrations/20261101000000_Init.cs").write_text("migrationBuilder.CreateTable(")
    (root / "Acme.Data/Migrations/20261101000000_Init.Designer.cs").write_text('[Migration("x")]')
    (root / "Acme.Data/Migrations/AcmeContextModelSnapshot.cs").write_text("snap")
    (root / "Acme.Data/Models").mkdir()
    (root / "Acme.Data/Models/Widget.cs").write_text("class Widget {}\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    (root / "Acme.Data/Models/Widget.cs").write_text("class Widget { public DateTime? firstSeen { get; set; } }\n")
    _git(root, "add", ".")
    return root


def _todos():
    return [{"id": "todo_a", "description": "add fields", "data": {"todo_type": "code_change", "title": "fields"}},
            {"id": "todo_c", "description": "new migration for the columns",
             "data": {"todo_type": "migration", "title": "db"}}]


def _step(efrepo, monkeypatch, builder, saved):
    monkeypatch.setattr(mc, "save_record", lambda s, p, t, rec, update_spec=None: saved.append(rec) or True)

    async def emit(kind, data):
        pass

    def safe_run(cmd, cwd=None, deadline_seconds=60, **_):
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        return _R(r.returncode, r.stdout)
    return asyncio.new_event_loop().run_until_complete(mc.run_step(
        tmpdir=str(efrepo), changed_files=[ENTITY], diff_per_file={ENTITY: DIFF},
        commit_title="add widget fields", emit=emit, safe_run=safe_run,
        pr_meta={"spec_id": "spec_x", "todo_id": "todo_a", "todo_index": 1},
        project_id="proj_x", branch="squadcode/x", run_builder=builder, load_todos=lambda s: _todos()))


def test_autogen_runs_on_the_entity_step_instead_of_deferring(efrepo, monkeypatch):
    _store(monkeypatch, {})
    cmds, saved = [], []

    def builder(cmd, cwd, t):
        cmds.append(cmd)
        if cmd.startswith("dotnet ef"):
            d = efrepo / "Acme.Data/Migrations"
            (d / "20261109110000_add_widget_fields.cs").write_text('migrationBuilder.AddColumn<DateTime>(name: "firstSeen")')
            (d / "20261109110000_add_widget_fields.Designer.cs").write_text("[Migration]")
        return (0, "Done", "", False)
    res = _step(efrepo, monkeypatch, builder, saved)
    assert res["action"] == "generated_additive"                 # the autogen path, not "deferred"
    assert any(c.startswith("dotnet ef migrations add") for c in cmds)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=efrepo,
                            capture_output=True, text=True).stdout
    assert "20261109110000_add_widget_fields.Designer.cs" in staged   # Designer comes with it
    assert saved[-1]["action"] == "generated_additive"
