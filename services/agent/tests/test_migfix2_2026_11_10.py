"""migfix2 2026-11-10 (owner 13:02 UTC, Example v1API PR #431 / S-3T1YSE): a generic
migration fix for every tenant / stack —
  migration-integrity-gate a data-model change carries a sound migration before its PR leaves
                                draft (EF attrs/Designer, id order, snapshot, Up/Down; Alembic, Django,
                                Prisma, Rails, Knex, TypeORM, Laravel); ONE executor follow-up pass;
                                else draft + honest card; never 'merge X first' for it
  ef-design-time-fallback 'dotnet ef migrations add' dies at design time → ONE retry with a
                                temporary, never-committed IDesignTimeDbContextFactory
  migration-followup add the migration to a finished request's open PR, same branch,
                                no new spec / card / impersonation, ONE completion message
  honest failure classes        design_time_context & co + one redacted error line
  migration-owner-one-tap one tap = recorded + card closed; no confirm re-prompt
  card-dnt-terms Squad / pull request / PR / branch names never translated
  scope-context-phrases display / purpose phrases are context, not work items
  ac-decode double-encoded acceptance criteria decoded

Synthetic fixtures only — made-up repos, entities, migrations; no customer code.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

import flags  # noqa: E402
import flags.service as fsvc  # noqa: E402
from v2 import migration_check as mc  # noqa: E402
from v2 import migration_designtime as dt  # noqa: E402
from v2 import migration_followup as mf  # noqa: E402
from v2 import migration_integrity as mi  # noqa: E402
from v2 import migration_owner as mo  # noqa: E402

FLAGS = ()

# the exact shape of the prod failure (synthetic names)
DT_ERR = ("Build started...\nBuild succeeded.\nAn error occurred while accessing the Microsoft.Extensions."
          "Hosting services. Continuing without the application service provider. Error: Value cannot be "
          "null. (Parameter 's')\nUnable to create a 'DbContext' of type ''. The exception 'Unable to resolve "
          "service for type 'Microsoft.EntityFrameworkCore.DbContextOptions\x601[Acme.Data.DataContext]' while "
          "attempting to activate 'Acme.Data.DataContext'.' was thrown while attempting to create an instance. "
          "For the different patterns supported at design time, see https://go.microsoft.com/fwlink/?linkid=851728")

@pytest.fixture(autouse=True)
def _legacy_card_path(monkeypatch):
    """These pin the owner-card flow: migration-auto-repair off (2026-11-24 default on = no card)."""
    from v2 import migration_owner as _mo
    monkeypatch.setattr(_mo, "auto_repair_on", lambda *a, **k: False)



@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    _store(monkeypatch, {})
    yield


def _store(monkeypatch, rows: dict):
    def fake_get(key, tenant_id=None, user_id=None, default=None, **kw):
        return rows.get(key, default)

    def fake_is_on(key, tenant_id=None, user_id=None, default=False):
        if key not in rows:
            return default
        return str(rows[key]).strip().lower() in ("1", "true", "yes", "on")
    monkeypatch.setattr(fsvc, "get", fake_get)
    monkeypatch.setattr(flags, "is_on", fake_is_on)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr, self.ok, self.error = rc, out, "", rc == 0, ""


def _sh(cmd, cwd=None, deadline_seconds=60, **_):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return _R(r.returncode, r.stdout)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


# ── fixtures: a synthetic EF solution whose startup needs a missing setting ──────────

INIT_BODY = '''using Microsoft.EntityFrameworkCore.Migrations;
namespace Acme.Data.Migrations
{
    public partial class Init : Migration
    {
        protected override void Up(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.CreateTable(
                name: "Customers",
                columns: table => new { Id = table.Column<int>(type: "int", nullable: false) });
        }
        protected override void Down(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.DropTable(
                name: "Customers");
        }
    }
}
'''
INIT_DESIGNER = '''using Acme.Data;
using Microsoft.EntityFrameworkCore.Infrastructure;
using Microsoft.EntityFrameworkCore.Migrations;
namespace Acme.Data.Migrations
{
    [DbContext(typeof(DataContext))]
    [Migration("20261101000000_Init")]
    partial class Init { }
}
'''
SNAP = '''namespace Acme.Data.Migrations
{
    [DbContext(typeof(DataContext))]
    partial class DataContextModelSnapshot : ModelSnapshot
    {
        protected override void BuildModel(ModelBuilder modelBuilder)
        {
            modelBuilder.HasAnnotation("ProductVersion", "8.0.11");
            SqlServerModelBuilderExtensions.UseIdentityColumns(modelBuilder);
            modelBuilder.Entity("Acme.Data.Models.Customer", b => { b.ToTable("Customers"); });
        }
    }
}
'''
CTX = '''using Microsoft.EntityFrameworkCore;
using Acme.Data.Models;
namespace Acme.Data
{
    public class DataContext : DbContext
    {
        public DataContext(DbContextOptions<DataContext> options) : base(options) { }
        public DbSet<Customer> Customers { get; set; }
    }
}
'''


@pytest.fixture
def efrepo(tmp_path):
    root = tmp_path / "ws"
    (root / "Acme.Data/Migrations").mkdir(parents=True)
    (root / "Acme.Data/Models").mkdir()
    (root / "Acme.Api").mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "Acme.Data/Acme.Data.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
        '<PackageReference Include="Microsoft.EntityFrameworkCore.SqlServer" Version="8.0.11" />'
        '</ItemGroup></Project>')
    (root / "Acme.Api/Acme.Api.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    (root / ".gitignore").write_text("obj/\nbin/\n")
    (root / "Acme.Api/obj").mkdir()
    (root / "Acme.Api/obj/project.assets.json").write_text("{}")   # restored (the prod case: restore rc=0)
    (root / "Acme.Api/Program.cs").write_text('var key = Encoding.UTF8.GetBytes(builder.Configuration["Jwt:Key"]!);')
    (root / "Acme.Data/DataContext.cs").write_text(CTX)
    (root / "Acme.Data/Models/Customer.cs").write_text("namespace Acme.Data.Models { public class Customer { public int Id { get; set; } } }")
    (root / "Acme.Data/Migrations/20261101000000_Init.cs").write_text(INIT_BODY)
    (root / "Acme.Data/Migrations/20261101000000_Init.Designer.cs").write_text(INIT_DESIGNER)
    (root / "Acme.Data/Migrations/DataContextModelSnapshot.cs").write_text(SNAP)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    # the request's step: two new tables (entity + DbSets)
    (root / "Acme.Data/Models/Results.cs").write_text(
        "namespace Acme.Data.Models { public class ActivityResult { public int Id { get; set; } "
        "public string ActivityType { get; set; } } public class QuizResult { public int Id { get; set; } } }")
    (root / "Acme.Data/DataContext.cs").write_text(CTX.replace(
        "public DbSet<Customer> Customers { get; set; }",
        "public DbSet<Customer> Customers { get; set; }\n        public DbSet<ActivityResult> ActivityResults "
        "{ get; set; }\n        public DbSet<QuizResult> QuizResults { get; set; }"))
    _git(root, "add", ".")
    return root


NEW_ID = "20261110120000_AddResults"
GEN_BODY = '''namespace Acme.Data.Migrations
{
    public partial class AddResults : Migration
    {
        protected override void Up(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.CreateTable(
                name: "ActivityResults",
                columns: table => new { Id = table.Column<int>(type: "int", nullable: false),
                    ActivityType = table.Column<string>(type: "nvarchar(max)", nullable: false) });
            migrationBuilder.CreateTable(
                name: "QuizResults",
                columns: table => new { Id = table.Column<int>(type: "int", nullable: false) });
        }
        protected override void Down(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.DropTable(
                name: "ActivityResults");
            migrationBuilder.DropTable(
                name: "QuizResults");
        }
    }
}
'''
GEN_DESIGNER = INIT_DESIGNER.replace("20261101000000_Init", NEW_ID).replace("class Init", "class AddResults")


def _write_generated(root, *, designer=True, snapshot=True, body=GEN_BODY, mid=NEW_ID):
    d = root / "Acme.Data/Migrations"
    (d / f"{mid}.cs").write_text(body)
    if designer:
        (d / f"{mid}.Designer.cs").write_text(GEN_DESIGNER.replace(NEW_ID, mid))
    if snapshot:
        (d / "DataContextModelSnapshot.cs").write_text(SNAP.replace(
            'modelBuilder.Entity("Acme.Data.Models.Customer"',
            'modelBuilder.Entity("Acme.Data.Models.ActivityResult", b => { b.ToTable("ActivityResults"); });\n'
            '            modelBuilder.Entity("Acme.Data.Models.QuizResult", b => { b.ToTable("QuizResults"); });\n'
            '            modelBuilder.Entity("Acme.Data.Models.Customer"'))


CHANGED = ["Acme.Data/Models/Results.cs", "Acme.Data/DataContext.cs"]
DIFFS = {"Acme.Data/DataContext.cs": "+        public DbSet<ActivityResult> ActivityResults { get; set; }\n"
                                     "+        public DbSet<QuizResult> QuizResults { get; set; }\n",
         "Acme.Data/Models/Results.cs": "+    public string ActivityType { get; set; }\n"}


def _step(root, monkeypatch, builder, saved, *, authoring="off", todos=None):
    _store(monkeypatch, {})
    monkeypatch.setattr(mc, "save_record", lambda s, p, t, rec, update_spec=None: saved.append(rec) or True)

    async def emit(kind, data):
        pass
    return run(mc.run_step(
        tmpdir=str(root), changed_files=CHANGED, diff_per_file=DIFFS, commit_title="Add results tables",
        emit=emit, safe_run=_sh, pr_meta={"spec_id": "spec_x", "todo_id": "todo_a", "todo_index": 0},
        project_id="proj_x", branch="squadcode/x", run_builder=builder,
        load_todos=lambda s: todos or []))


# ── 1. ef-design-time-fallback ──────────────────────────────────────────────

def test_the_prod_error_is_a_design_time_failure_and_names_the_context():
    assert dt.is_design_time_failure(DT_ERR)
    assert dt.context_hint(DT_ERR) == "Acme.Data.DataContext"
    assert not dt.is_design_time_failure("error CS1002: ; expected\nBuild FAILED.")


def test_provider_context_and_factory_from_the_repo(efrepo):
    assert dt.detect_provider(str(efrepo), "Acme.Data/Acme.Data.csproj", "Acme.Api/Acme.Api.csproj") == \
        ("sqlserver", "Acme.Data/Acme.Data.csproj")
    ctxs = dt.find_contexts(str(efrepo), "Acme.Data/Acme.Data.csproj")
    assert [(c["fqcn"], c["ctor"]) for c in ctxs] == [("Acme.Data.DataContext", "typed")]
    plan = dt.plan_factory(str(efrepo), "Acme.Data/Acme.Data.csproj", "Acme.Api/Acme.Api.csproj", DT_ERR)
    assert plan["path"].startswith("Acme.Data/SquadDesignTimeFactory_") and plan["path"].endswith(".cs")
    src = plan["source"]
    assert "IDesignTimeDbContextFactory<global::Acme.Data.DataContext>" in src
    assert "UseSqlServer(" in src and "new global::Acme.Data.DataContext(b.Options)" in src
    assert "never committed" in src


@pytest.mark.parametrize("pkg,call,prov", [
    ("Npgsql.EntityFrameworkCore.PostgreSQL", "UseNpgsql(", "npgsql"),
    ("Pomelo.EntityFrameworkCore.MySql", "UseMySql(", "pomelo"),
    ("Microsoft.EntityFrameworkCore.Sqlite", "UseSqlite(", "sqlite"),
])
def test_other_providers(tmp_path, pkg, call, prov):
    (tmp_path / "D").mkdir()
    (tmp_path / "D/D.csproj").write_text(f'<Project><ItemGroup><PackageReference Include="{pkg}" /></ItemGroup></Project>')
    (tmp_path / "D/Ctx.cs").write_text("namespace N { public class Ctx : DbContext { public Ctx(DbContextOptions<Ctx> o) : base(o) {} } }")
    plan = dt.plan_factory(str(tmp_path), "D/D.csproj", "", "Unable to create a 'DbContext' of type ''")
    assert plan["provider"] == prov and call in plan["source"]


def test_no_factory_when_the_context_needs_other_services(tmp_path):
    (tmp_path / "D").mkdir()
    (tmp_path / "D/D.csproj").write_text('<Project><ItemGroup><PackageReference Include="Microsoft.EntityFrameworkCore.SqlServer" /></ItemGroup></Project>')
    (tmp_path / "D/Ctx.cs").write_text("namespace N { public class Ctx : DbContext { public Ctx(DbContextOptions<Ctx> o, ITenant t) : base(o) {} } }")
    assert dt.plan_factory(str(tmp_path), "D/D.csproj", "", DT_ERR) is None


def test_fallback_retries_once_with_the_factory_and_always_removes_it(efrepo):
    seen = []

    def builder(cmd, cwd, t):
        fac = [f for f in os.listdir(efrepo / "Acme.Data") if f.startswith(dt.FACTORY_PREFIX)]
        seen.append((cmd, fac))
        if not fac:
            return (1, DT_ERR, "", False)
        _write_generated(efrepo)
        return (0, "Done.", "", False)
    run_, info = dt.run_with_fallback(builder, "dotnet ef migrations add X", str(efrepo), 300,
                                      ef_project="Acme.Data/Acme.Data.csproj", ef_startup="Acme.Api/Acme.Api.csproj")
    assert run_[0] == 0 and info["fallback"] == "tried" and info["provider"] == "sqlserver"
    assert [bool(f) for _c, f in seen] == [False, True]                       # exactly one retry
    assert not [f for f in os.listdir(efrepo / "Acme.Data") if f.startswith(dt.FACTORY_PREFIX)]   # removed


def test_leftover_factory_is_purged_before_a_step(efrepo):
    (efrepo / "Acme.Data/SquadDesignTimeFactory_dead.cs").write_text("x")
    _git(efrepo, "add", ".")
    gone = dt.purge_leftovers(str(efrepo), _sh)
    assert gone and not (efrepo / "Acme.Data/SquadDesignTimeFactory_dead.cs").exists()
    staged = _sh(["git", "diff", "--cached", "--name-only"], cwd=str(efrepo)).stdout
    assert "SquadDesignTimeFactory" not in staged


def test_run_step_generates_through_the_fallback_and_stages_only_migrations(efrepo, monkeypatch):
    saved = []

    def builder(cmd, cwd, t):
        if not cmd.startswith("dotnet ef"):
            return (0, "", "", False)
        if not [f for f in os.listdir(efrepo / "Acme.Data") if f.startswith(dt.FACTORY_PREFIX)]:
            return (1, DT_ERR, "", False)
        _write_generated(efrepo)
        return (0, "Done.", "", False)
    res = _step(efrepo, monkeypatch, builder, saved)
    assert res["action"] == "generated_additive" and res["integrity"] == []
    assert saved[-1]["designtime"]["fallback"] == "tried"
    staged = _sh(["git", "diff", "--cached", "--name-only"], cwd=str(efrepo)).stdout.split()
    assert f"Acme.Data/Migrations/{NEW_ID}.cs" in staged and f"Acme.Data/Migrations/{NEW_ID}.Designer.cs" in staged
    assert "Acme.Data/Migrations/DataContextModelSnapshot.cs" in staged
    assert not dt.leftover_factories(staged)


# ── 2. honest failure ────────────────────────────────────────────────────────

def test_classify_design_time_and_friends():
    assert mc.classify_failure(1, DT_ERR) == "design_time_context"
    assert mc.classify_failure(1, "No DbContext was found in assembly 'X'.") == "no_dbcontext"
    assert mc.classify_failure(1, "More than one DbContext was found. Specify which one to use.") == "multiple_contexts"
    assert mc.classify_failure(1, "The name 'AddX' is used by an existing migration.") == "name_taken"
    assert mc.classify_failure(1, "Something odd happened") == "tool_error"     # output, unrecognised
    assert mc.classify_failure(1, "", "") == "other"                              # 'unexpected' only w/o output
    assert "unexpected" not in mc.REASON_EN["design_time_context"]


def test_error_line_is_one_plain_redacted_line():
    tl = mc.tail(DT_ERR + "\nServer=db;Password=hunter2", "", "/ws")
    line = mc.error_line(tl)
    assert line.startswith("Unable to create a 'DbContext' of type")
    assert "http" not in line and "hunter2" not in line and len(line) <= 220
    assert mc.error_line("") == ""


def test_run_step_failure_records_the_class_the_line_and_a_missing_problem(efrepo, monkeypatch):
    saved = []
    res = _step(efrepo, monkeypatch, lambda c, w, t: (1, DT_ERR, "", False), saved)
    # the factory retry ran too (both attempts fail here) → still the honest class
    assert res["action"] == "failed" and res["failure_class"] == "design_time_context"
    assert res["error_line"].startswith("Unable to create a 'DbContext'")
    assert res["integrity"][0]["kind"] == "migration_missing"
    assert saved[-1]["designtime"]["fallback"] == "tried"


# ── 3. the checks ─────────────────────────────────

def _ns(root):
    out = _sh(["git", "diff", "--cached", "--name-status", "--no-renames"], cwd=str(root)).stdout
    return [(ln.split("\t")[0][:1], ln.split("\t")[-1]) for ln in out.splitlines() if "\t" in ln]


def _check(root):
    _git(root, "add", ".")
    ns = _ns(root)
    added = {p for s, p in ns if s == "A"}
    return mi.check(str(root), ns, {p for p in mi.scan(str(root)) if p not in added})


def test_generated_migration_passes(efrepo):
    _write_generated(efrepo)
    assert _check(efrepo) == []


def test_hand_written_without_designer_or_attributes(efrepo):
    _write_generated(efrepo, designer=False)
    kinds = {p["kind"] for p in _check(efrepo)}
    assert "missing_attributes" in kinds


def test_attributes_in_the_main_file_are_enough(efrepo):
    body = GEN_BODY.replace("    public partial class AddResults", '    [DbContext(typeof(DataContext))]\n'
                            f'    [Migration("{NEW_ID}")]\n    public partial class AddResults')
    _write_generated(efrepo, designer=False, body=body)
    assert "missing_attributes" not in {p["kind"] for p in _check(efrepo)}


def test_backdated_id_and_snapshot_not_updated(efrepo):
    _write_generated(efrepo, mid="20261001000000_AddResults", snapshot=False)
    kinds = {p["kind"] for p in _check(efrepo)}
    assert {"id_not_latest", "snapshot_not_updated"} <= kinds


def test_snapshot_without_the_new_tables(efrepo):
    _write_generated(efrepo, snapshot=False)
    (efrepo / "Acme.Data/Migrations/DataContextModelSnapshot.cs").write_text(SNAP + "\n// touched")
    probs = _check(efrepo)
    assert any(p["kind"] == "snapshot_missing_entity" and "QuizResults" in p["detail"] for p in probs)


def test_up_down_mismatch(efrepo):
    _write_generated(efrepo, body=GEN_BODY.replace('            migrationBuilder.DropTable(\n                name: "QuizResults");\n', ""))
    assert any(p["kind"] == "up_down_mismatch" and "QuizResults" in p["detail"] for p in _check(efrepo))
    assert mi.up_down_problems("void Up(MigrationBuilder m) { migrationBuilder.CreateTable(name: \"T\"); } "
                               "void Down(MigrationBuilder m) { }")[0]["kind"] == "up_down_mismatch"


def _repo(tmp_path, files: dict, new: dict):
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    for p, t in files.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(t)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "b")
    for p, t in new.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(t)
    return root


def test_alembic_must_point_at_the_current_head(tmp_path):
    root = _repo(tmp_path, {"alembic/versions/a1_init.py": "revision = 'a1'\ndown_revision = None\ndef upgrade(): pass\ndef downgrade(): pass\n",
                            "alembic/versions/b2_more.py": "revision = 'b2'\ndown_revision = 'a1'\ndef upgrade(): pass\ndef downgrade(): pass\n"},
                 {"alembic/versions/c3_new.py": "revision = 'c3'\ndown_revision = 'a1'\ndef upgrade(): pass\n"})
    kinds = {p["kind"] for p in _check(root)}
    assert {"id_not_latest", "up_down_missing"} <= kinds


def test_django_laravel_prisma_rails(tmp_path):
    root = _repo(tmp_path, {
        "shop/migrations/0001_initial.py": "class Migration(migrations.Migration): pass",
        "shop/migrations/0002_more.py": "class Migration(migrations.Migration): dependencies=[('shop','0001_initial')]",
        "database/migrations/2026_01_01_000000_init.php": "function up() {} function down() {}",
        "prisma/schema.prisma": "model A {}", "prisma/migrations/20260101000000_init/migration.sql": "CREATE TABLE a();",
        "db/migrate/20260101000000_init.rb": "def change; end", "db/schema.rb": "x"}, {
        "shop/migrations/0003_new.py": "class Migration(migrations.Migration): dependencies=[('shop','0001_initial')]",
        "database/migrations/2026_02_01_000000_new.php": "function up() {}",
        "prisma/migrations/20260201000000_new/migration.sql": "CREATE TABLE b();",
        "db/migrate/20260201000000_new.rb": "def change; end"})
    probs = _check(root)
    by = {(mi.stack_of(p["path"])[0], p["kind"]) for p in probs}
    assert ("django", "id_not_latest") in by           # depends on 0001, not the newest 0002
    assert ("laravel", "up_down_missing") in by
    assert ("prisma", "snapshot_not_updated") in by    # schema.prisma not changed with it
    assert ("rails", "snapshot_not_updated") in by     # db/schema.rb not updated


def test_prisma_model_change_without_a_migration_is_owed():
    assert mi.prisma_owed(["prisma/schema.prisma"], True)
    assert not mi.prisma_owed(["prisma/schema.prisma", "prisma/migrations/20260101000000_x/migration.sql"], True)
    assert not mi.prisma_owed(["prisma/schema.prisma"], False)


# ── 4. the follow-up pass in the same step + the draft gate ─────────────────────

def test_followup_task_once_with_a_precise_directive():
    res = {"ok": True, "migration_integrity": [{"kind": "missing_attributes", "path": "A/Migrations/1_x.cs",
                                                "detail": "missing [Migration(\"…\")]"}]}
    d = mi.followup_task(res, 0, 2)
    assert "REQUIRED — database migration integrity" in d and "[Migration(" in d and ".Designer.cs" in d
    assert mi.followup_task(res, 2, 2) == ""                              # bounded by the repair iterations
    assert mi.followup_task({"ok": True}, 0, 2) == ""


def test_serial_loop_and_pr_open_are_wired():
    import inspect

    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._run_one_serial_todo_inner)
    assert "_mig_integrity.followup_task(result, _repair_iter, _max_repair_iters)" in src
    po = inspect.getsource(sp._open_pr_after_final_approval)
    assert po.index("keep_draft_for_session(session, project_id)") < po.index("_prl_ready(repo_full=repo_full")
    import claude_runner
    cr = inspect.getsource(claude_runner.run_claude_code)
    assert "_mig_step = await _mchk.run_step(" in cr and '"migration_integrity":' in cr
    assert "keep_draft_for_pr as _sg_keep_draft" in cr


def _an_431(failure="design_time_context", line="Unable to create a 'DbContext' of type ''."):
    rec = {"stack": "ef", "action": "failed", "failure_class": failure, "error_line": line,
           "branch": "squadcode/20261110-x", "project_id": "proj_api", "todo_id": "todo_1", "todo_index": 0,
           "entity": [{"path": "Acme.Data/Models/Results.cs", "why": "new data model", "fields": ["ActivityType"]},
                      {"path": "Acme.Data/DataContext.cs", "why": "adds a table to the database context", "fields": []}],
           "integrity": [{"kind": "migration_missing", "path": "Acme.Data/Models/Results.cs"}]}
    return {mc.rec_key("proj_api", "todo_1"): rec,
            "success_gate": {"prs": [{"url": "https://github.com/acme/api/pull/431", "project_id": "proj_api"}]}}


def test_keep_draft_for_records_the_marker():
    writes = []
    an = _an_431()
    assert mi.keep_draft_for("spec_x", "proj_api", get_spec=lambda s: {"analysis": an},
                             update_spec=lambda s, analysis: writes.append(analysis))
    assert list(writes[0]) == ["mig_draft:proj_api"]
    assert not mi.keep_draft_for("spec_x", "proj_other", get_spec=lambda s: {"analysis": an},
                                 update_spec=lambda s, analysis: writes.append(analysis))


def test_keep_draft_for_pr_combines_build_and_migration(monkeypatch):
    from v2.orchestration import success_gate as sg
    monkeypatch.setattr(sg, "keep_draft", lambda t="": False)
    monkeypatch.setattr(mi, "keep_draft_for", lambda s, p, **k: (s, p) == ("spec_x", "proj_api"))
    assert sg.keep_draft_for_pr("t", "spec_x", "proj_api") and not sg.keep_draft_for_pr("t", "spec_x", "p2")


def test_evaluate_request_carries_integrity_and_the_error_line():
    ev = mc.evaluate_request(mc.records_of(_an_431(), "proj_api"))
    assert ev["owed"] and ev["needs_card"] and ev["failure"] == "design_time_context"
    assert ev["error_line"].startswith("Unable to create")
    present = {"stack": "ef", "action": "present", "project_id": "p", "migrations_added": ["M/Migrations/1_x.cs"],
               "integrity": [{"kind": "missing_attributes", "path": "M/Migrations/1_x.cs", "detail": "missing x"}]}
    ev2 = mc.evaluate_request([present])
    assert ev2["needs_card"] and ev2["warnings"][0]["kind"] == "missing_attributes"


def test_merge_order_never_says_merge_first_for_a_pr_without_its_migration():
    from v2.contracts import merge_order as mo_
    rows = [{"producer_pr": "https://github.com/acme/api/pull/431", "consumer_pr": "https://github.com/acme/web/pull/77",
             "endpoint": "GET /v1/results", "producer_pid": "a", "consumer_pid": "b"}]
    held = {"https://github.com/acme/api/pull/431"}
    s = mo_.summary_block(rows, held)
    assert "Merge api#431 before" not in s and "Don't merge web#77 yet" in s and "database change file" in s
    assert "Merge api#431 before web#77" in mo_.summary_block(rows)
    assert "Don't merge web#77 yet" in mo_.pr_comment(rows, rows[0]["consumer_pr"], held)


def test_result_card_says_do_not_merge_on_needs_migration():
    from v2.orchestration import result_card as rc
    from v2.orchestration import success_gate as sg
    g = {"status": sg.BLOCKED, "positive": False, "blockers": [{"kind": "needs_migration", "ref": "proj_api"}]}
    assert rc.verdict(g) == rc.DO_NOT_MERGE and rc.no_merge_offer(g) and sg.migration_hold(g)


# ── 5. migration-followup ─────────────────────────────────────────────────

def _spec_431():
    return {"id": "spec_x", "tenant_id": "tenant_t", "state": "completed_unverified", "analysis": _an_431()}


def test_items_for_a_finished_request():
    items = mf.items_for(_spec_431())
    assert len(items) == 1
    it = items[0]
    assert it["project_id"] == "proj_api" and it["pr_url"].endswith("/pull/431") and it["branch"] == "squadcode/20261110-x"
    assert it["owed"] and it["stack"] == "ef"


def test_followup_adds_to_the_same_pr_with_one_message_and_no_new_spec():
    calls, writes, posts = [], [], []

    async def regen(spec_id, item, tenant_id):
        calls.append(("regen", item["branch"]))
        return {"project_id": item["project_id"], "pr_url": item["pr_url"], "ok": True,
                "files": [f"{NEW_ID}.cs"], "sha": "abc123"}

    async def post(spec_id, results):
        posts.append(mf.completion_text(results))
        return True
    out = run(mf.run("spec_x", actor="system", trigger="admin", regenerate=regen,
                     handwrite=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no hand-write")),
                     get_spec=lambda s: _spec_431(), update_spec=lambda s, analysis: writes.append(analysis),
                     post=post, mark_ready=lambda spec, item: False))
    assert calls == [("regen", "squadcode/20261110-x")]
    assert out["results"][0]["ok"] and len(posts) == 1
    assert posts[0].startswith("✅ api · PR #431: added the database change file") and "requester" not in posts[0]
    assert list(writes[0]) == ["mig_followup:proj_api"] and writes[0]["mig_followup:proj_api"]["trigger"] == "admin"


def test_followup_hand_writes_only_when_the_tool_cannot():
    seen = []

    async def regen(spec_id, item, tenant_id):
        return {"project_id": item["project_id"], "pr_url": item["pr_url"], "ok": False, "why": "design_time_context",
                "error_line": "Unable to create a 'DbContext'"}

    async def hand(spec_id, item, tenant_id, why):
        seen.append(why)
        return {"project_id": item["project_id"], "pr_url": item["pr_url"], "ok": True, "how": "handwrite",
                "files": ["20261110130000_AddResults.cs"]}

    async def post(spec_id, results):
        return True
    out = run(mf.run("spec_x", regenerate=regen, handwrite=hand, get_spec=lambda s: _spec_431(),
                     update_spec=lambda s, analysis: None, post=post, mark_ready=lambda s, i: False))
    assert seen == ["design_time_context"] and out["results"][0]["how"] == "handwrite"

    async def regen_merged(spec_id, item, tenant_id):
        return {"project_id": item["project_id"], "ok": False, "why": "pr_merged"}
    seen.clear()
    run(mf.run("spec_x", regenerate=regen_merged, handwrite=hand, get_spec=lambda s: _spec_431(),
               update_spec=lambda s, analysis: None, post=post, mark_ready=lambda s, i: False))
    assert seen == []                                       # a merged PR is never written to


def test_handwrite_pushes_only_migration_files():
    assert mf.only_migration_files(["A/Migrations/20261110130000_X.cs", "A/Migrations/20261110130000_X.Designer.cs",
                                    "A/Migrations/DataContextModelSnapshot.cs"])
    assert not mf.only_migration_files(["A/Migrations/20261110130000_X.cs", "A/Controllers/X.cs"])
    assert not mf.only_migration_files([])


def test_admin_route_is_super_admin_only():
    from api import admin_specs_lifecycle as asl
    route = next(r for r in asl.router.routes if getattr(r, "path", "") == "/api/admin/specs/{spec_id}/migration-followup")
    deps = [d.dependency for d in route.dependencies]
    assert asl.verify_super_admin in deps


# ── 6. the owner card: one tap, honest text, no blank options ──────────────────

class _Here:
    tenant_id, user_id, channel, phone, chat_id, lang = "t", "u_owner", "slack", "u", "D1", "en"


def _card_env(monkeypatch):
    marks, made, audits = [], [], []
    monkeypatch.setattr(mo, "_is_owner", lambda t, u: True)
    monkeypatch.setattr(mo, "_mark", lambda s, k, v: marks.append((k, v)))
    monkeypatch.setattr(mo, "_audit", lambda *a, **k: audits.append(a))
    from chat import ui
    monkeypatch.setattr(ui, "make", lambda *a, **k: made.append(a) or {})

    async def present(*a, **k):
        made.append(("present",))
        return ""
    monkeypatch.setattr(ui, "present", present)
    return marks, made, audits


def test_one_tap_i_will_add_it_myself_records_without_a_confirm_card(monkeypatch):
    marks, made, audits = _card_env(monkeypatch)
    data = {"op": "migration", "stage": "choose", "spec_id": "spec_x",
            "items": [{"project_id": "proj_api"}], "thread_ts": "1.2"}
    reply = run(mo.click(_Here(), {"id": "u_owner"}, {}, mo.SELF, data))
    assert made == []                                                   # no second card
    assert marks and marks[0][0] == "mig_owner:proj_api" and marks[0][1]["choice"] == mo.SELF
    assert reply.startswith("✍️ OK")


def test_one_tap_generate_starts_the_followup(monkeypatch):
    _marks, made, _a = _card_env(monkeypatch)
    started = []

    async def fake_from_card(here, user, data):
        started.append(data["spec_id"])
    monkeypatch.setattr(mf, "from_card", fake_from_card)
    data = {"op": "migration", "stage": "choose", "spec_id": "spec_gen1", "items": [{"project_id": "p"}]}

    async def go():
        r = await mo.click(_Here(), {"id": "u_owner"}, {}, mo.GEN, data)
        await asyncio.sleep(0)
        return r
    reply = run(go())
    assert made == [] and started == ["spec_gen1"] and reply.startswith("🔁")
    mo._RUNNING.discard("spec_gen1")


def test_never_an_options_header_over_blank_explanations():
    assert mo._options_block(("✅ Yes", "↩️ No"), ("", "")) == ""
    txt = mo.confirm_english(mo.SELF, {"items": []})
    assert "Your options:" in txt and "✅ Yes — I'll add it — recorded" in txt and "↩️ No — nothing changes" in txt
    head, labs = run(mo._options(("✅ Yes", "↩️ No"), ("", ""), "en"))
    assert head == "" and labs == ["✅ Yes", "↩️ No"]


def test_card_text_is_honest_for_the_431_shape():
    item = {**mf.items_for(_spec_431())[0], "draft": True}
    body = mo.card_english({"items": [item]})
    assert "unexpected" not in body
    assert "couldn't start outside your servers" in body
    assert "What the tool said:" in body and "Unable to create a 'DbContext'" in body
    assert "stays a draft" in body
    assert "merge" not in body.lower().replace("don't merge before it's there", "")


# ── 7. do-not-translate terms ───────────────────────────────────────────────────

def test_dnt_terms_are_protected_before_translation():
    from v2.language_layer import _protect_code, _restore_code
    text = ("Squad tried to add it to the pull request (PR #431) on squadcode/20261110-115812-orbit_tables; "
            "a squad of people opened a pr.")
    prot, rep = _protect_code(text)
    vals = set(rep.values())
    assert {"Squad", "pull request", "PR #431", "squadcode/20261110-115812-orbit_tables"} <= vals
    assert "a squad of people" in prot and "opened a pr." in prot           # common words stay translatable
    assert _restore_code(prot, rep) == text


# ── 8. scope: context phrases are not work items ───────────────────────────────

def test_context_phrases_found_in_the_431_request_shape():
    from v2.agents import scope_context as sc
    msg = ("المطلوب منك الان مايلي: اريد جداول جديدة لهذا الموضوع، يعني جدول الانشطة وجدول الاختبارات، "
           "والنشاط ماذا كان ( يعني سيتم اظهاره في لوحة العميل والادارة )")
    assert sc.context_phrases(msg) == ["( يعني سيتم اظهاره في لوحة العميل والادارة )"]
    b = sc.block(msg)
    assert "context only, not work items" in b and "لوحة العميل" in b and "Suggested follow-up" in b
    assert sc.context_phrases("Add a results table. It will be shown in the admin dashboard.") == \
        ["It will be shown in the admin dashboard"]
    assert sc.context_phrases("Add a table and also show it in the admin panel") == []   # an explicit ask


# ── 9. acceptance criteria: double-encoded JSON ─────────────────────────────────

def test_ac_decode_once_and_twice():
    from v2.agents.ac_decode import decode
    obj = {"criterion": "A table exists for activities", "covered_by_todo_titles": ["tables"]}
    once = json.dumps(obj)
    assert decode(once) == obj and decode(json.dumps(once)) == obj
    assert decode("plain criterion") == "plain criterion" and decode('{"x": 1}') == '{"x": 1}'


def test_acceptance_wiring_reads_stored_double_encoded_rows():
    from v2.agents.acceptance_wiring import acceptance_criteria_for_todo
    enc = json.dumps({"criterion": "A table exists", "covered_by_todo_titles": ["tables (api)"]})
    spec = {"analysis": {"acceptance_coverage": [{"criterion": enc, "covered_by_todo_titles": []}]}}
    got = acceptance_criteria_for_todo(spec, {"data": {"title": "tables (api)"}})
    assert got and "A table exists" in str(got[0]) and "{" not in str(got[0])


def test_a_generated_create_table_migration_is_additive_not_destructive():
    from v2 import migration_autogen as ma
    assert ma.classify_migration(GEN_BODY, "ef") == "additive"          # DropTable lives in Down() only
    up_drop = GEN_BODY.replace('migrationBuilder.CreateTable(\n                name: "QuizResults"',
                               'migrationBuilder.DropColumn(name: "Old", table: "QuizResults");\n'
                               '            migrationBuilder.CreateTable(\n                name: "QuizResults"')
    assert ma.classify_migration(up_drop, "ef") == "destructive"
    assert ma.classify_migration('migrationBuilder.DropTable(name: "x");', "ef") == "destructive"   # no Up(): whole text


def test_regenerate_on_the_pr_branch_uses_the_fallback_and_lifts_the_gate(efrepo, monkeypatch):
    """The follow-up's generator path end to end on a synthetic repo (the #431 shape): design-time
    failure → temporary factory → migration + Designer + snapshot committed and pushed to the SAME
    branch; the record proves exactly the 2 new tables; the gate no longer owes a migration."""
    from v2.orchestration import success_gate as sg
    cleared, saved, pushed = [], [], []
    monkeypatch.setattr(sg, "clear_blocker", lambda *a, **k: cleared.append(a) or True)
    monkeypatch.setattr(mc, "save_record", lambda s, p, t, rec, update_spec=None: saved.append(rec) or True)
    _git(efrepo, "commit", "-qm", "step")

    def builder(cmd, cwd, t):
        if not cmd.startswith("dotnet ef"):
            return (0, "", "", False)
        if not [f for f in os.listdir(efrepo / "Acme.Data") if f.startswith(dt.FACTORY_PREFIX)]:
            return (1, DT_ERR, "", False)
        _write_generated(efrepo)
        return (0, "Done.", "", False)

    async def ensure(**kw):
        return True

    async def push(**kw):
        pushed.append(kw)
        return True, ""
    item = mf.items_for(_spec_431())[0]
    item["entity"] = [{"path": p, "why": "", "fields": []} for p in CHANGED]
    res = run(mo.regenerate("spec_x", item, "tenant_t", run_builder=builder, ensure_ws=ensure, push=push,
                            get_project=lambda p: {"id": p}, pr_state=lambda t, u: {"state": "open", "merged": False},
                            spec_state=lambda s: "completed_unverified", workspace=str(efrepo)))
    assert res["ok"] and res["designtime"] == "tried"
    assert res["created_tables"] == ["ActivityResults", "QuizResults"] and res["up_ops"] == ["CreateTable"]
    assert pushed[0]["branch"] == "squadcode/20261110-x" and cleared[0][1] == mc.NEEDS_MIGRATION
    files = _sh(["git", "show", "--name-only", "--format=", "HEAD"], cwd=str(efrepo)).stdout.split()
    subj = _sh(["git", "log", "-1", "--format=%s"], cwd=str(efrepo)).stdout.strip()
    assert subj == "feat(squad): add the database change file (owner: generate again)"
    assert sorted(files) == sorted([f"Acme.Data/Migrations/{NEW_ID}.Designer.cs", f"Acme.Data/Migrations/{NEW_ID}.cs",
                                    "Acme.Data/Migrations/DataContextModelSnapshot.cs"])
    an = {**_an_431(), mc.rec_key("proj_api", "owner_regen"): {**saved[-1], "project_id": "proj_api"}}
    ev = mc.evaluate_request(mc.records_of(an, "proj_api"))
    assert not ev["owed"] and not ev["needs_card"]                     # the gate no longer needs a migration
    assert mf.items_for({"analysis": an}) == []
