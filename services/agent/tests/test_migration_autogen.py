"""2026-10-15 — FORCE the ORM migration (Example spec_1fcf4528).

The executor added an EF entity + DbSet with no migration in a migration-using
repo → compiled → shipped "complete" → runtime crash. Founder: don't block, FORCE
the generate. This tests the pure decision + command layer.

The module is stdlib-only (no v2.* imports), so it loads standalone via importlib
WITHOUT triggering the v2 package chain — real behavioral coverage even on py3.9.
"""
from __future__ import annotations

import importlib.util
import os

_MOD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "migration_autogen.py",
)


def _load():
    spec = importlib.util.spec_from_file_location("migration_autogen_standalone", _MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load()


def test_example_case_owes_a_migration():
    """DataContext.cs + a new Models entity changed, repo uses EF migrations, NO
    migration in the diff → owes=True, stack=ef (the exact spec_1fcf4528 shape)."""
    changed = [
        "MAS.Data/Data/DataContext.cs",
        "MAS.Data/Models/MAS_USR_Balance.cs",
        "MAS.Services/Services/UserBalanceService.cs",
    ]
    d = M.owes_migration(changed, repo_migration_stacks={"ef"})
    assert d["owes"] is True and d["stack"] == "ef" and d["reason"] == "entity_changed_no_migration"


def test_real_migration_clears_the_debt():
    changed = ["MAS.Data/Models/MAS_USR_Balance.cs",
               "MAS.Data/Migrations/20261015_AddBalance.cs"]
    d = M.owes_migration(changed, repo_migration_stacks={"ef"})
    assert d["owes"] is False and d["reason"] == "migration_already_present"


def test_modelsnapshot_alone_does_NOT_clear_the_debt():
    """fable R1: the EF ModelSnapshot lives under Migrations/ but editing it alone
    is NOT a migration — it must not clear a real debt (the dangerous false-clear)."""
    changed = ["MAS.Data/Models/MAS_USR_Balance.cs",
               "MAS.Data/Migrations/DataContextModelSnapshot.cs"]
    assert M.migration_present(changed) is False
    d = M.owes_migration(changed, repo_migration_stacks={"ef"})
    assert d["owes"] is True and d["reason"] == "entity_changed_no_migration"


def test_repo_without_that_stacks_migrations_is_never_forced():
    # entity looks 'django' but the repo doesn't use django migrations (e.g. Flask)
    d = M.owes_migration(["app/models.py"], repo_migration_stacks=set())
    assert d["owes"] is False and d["reason"] == "repo_has_no_migrations"
    # EF entity, but repo only registered as a django-migrations repo → not forced
    d2 = M.owes_migration(["MAS.Data/Models/Foo.cs"], repo_migration_stacks={"django"})
    assert d2["owes"] is False and d2["reason"] == "repo_has_no_migrations"


def test_non_entity_change_owes_nothing():
    d = M.owes_migration(["src/app/views/home.component.ts", "README.md"],
                         repo_migration_stacks={"ef", "django"})
    assert d["owes"] is False and d["reason"] == "no_entity_change"


def test_django_models_detected_and_present():
    d = M.owes_migration(["shop/models.py"], repo_migration_stacks={"django"})
    assert d["owes"] is True and d["stack"] == "django"
    assert M.migration_present(["shop/migrations/0002_balance.py"]) is True
    # __init__.py in a migrations dir is NOT a migration
    assert M.migration_present(["shop/migrations/__init__.py"]) is False


def test_content_widens_detection_for_dbset_outside_models():
    changed = ["MAS.Data/Data/AppDb.cs"]
    contents = {"MAS.Data/Data/AppDb.cs": "public DbSet<Balance> Balances { get; set; }"}
    assert M.entity_change_stack(changed, contents) == "ef"


def test_command_builder():
    ef = M.build_migration_command("ef", name="Add Balance!!", ef_project="MAS.Data",
                                   ef_startup="MAS.APII")
    assert ef == "dotnet ef migrations add Add_Balance__ --project MAS.Data --startup-project MAS.APII"
    dj = M.build_migration_command("django", name="x", django_app="shop")
    assert dj == "python manage.py makemigrations shop --noinput"  # --noinput: never hang on a prompt
    assert M.build_migration_command("unknown", name="x") == ""


def test_never_raises_on_garbage_input():
    # non-str paths, non-dict/bytes content — must not raise (best-effort layer)
    assert M.migration_present([123, None, "a.cs"]) in (True, False)
    assert M.entity_change_stack([123, None], file_contents="not-a-dict") == ""
    assert M.entity_change_stack(["x.cs"], file_contents={"x.cs": b"bytes"}) == ""
    assert M.owes_migration(None, repo_migration_stacks=None)["owes"] is False


# ── Activation layer (#618 wiring): classify / scan / resolve ─────────────
def test_classify_migration_ef():
    assert M.classify_migration('migrationBuilder.CreateTable(name: "Bal");', "ef") == "additive"
    assert M.classify_migration('migrationBuilder.DropColumn(name: "x");', "ef") == "destructive"
    assert M.classify_migration('migrationBuilder.RenameColumn(name: "a");', "ef") == "destructive"
    empty = ("protected override void Up(MigrationBuilder migrationBuilder) {\n}\n"
             "protected override void Down(MigrationBuilder migrationBuilder) {\n}")
    assert M.classify_migration(empty, "ef") == "empty"
    # destructive wins when both present
    assert M.classify_migration("migrationBuilder.AddColumn(); migrationBuilder.DropTable();", "ef") == "destructive"


def test_classify_migration_django():
    assert M.classify_migration("operations = [migrations.CreateModel(name='B')]", "django") == "additive"
    assert M.classify_migration("operations = [migrations.AddField(name='x')]", "django") == "additive"
    assert M.classify_migration("operations = [migrations.RemoveField(name='x')]", "django") == "destructive"
    assert M.classify_migration("operations = [migrations.DeleteModel(name='B')]", "django") == "destructive"
    assert M.classify_migration("operations = [\n]", "django") == "empty"


def test_is_migration_body_excludes_designer_and_snapshot():
    assert M.is_migration_body("src/Migrations/20261016120000_Add.cs", "ef") is True
    assert M.is_migration_body("src/Migrations/20261016120000_Add.Designer.cs", "ef") is False
    assert M.is_migration_body("src/Migrations/DataContextModelSnapshot.cs", "ef") is False
    assert M.is_migration_body("app/migrations/0002_balance.py", "django") is True
    assert M.is_migration_body("app/migrations/__init__.py", "django") is False
    assert M.is_migration_body("src/Models/Balance.cs", "ef") is False


def test_detect_repo_migration_stacks(tmp_path):
    ef = tmp_path / "ef"
    (ef / "src" / "Migrations").mkdir(parents=True)
    (ef / "src" / "Migrations" / "20260101_Init.cs").write_text("// mig")
    (ef / "src" / "Migrations" / "DataContextModelSnapshot.cs").write_text("// snap")
    assert M.detect_repo_migration_stacks(str(ef)) == ["ef"]

    snap_only = tmp_path / "snaponly"
    (snap_only / "Migrations").mkdir(parents=True)
    (snap_only / "Migrations" / "AppDbModelSnapshot.cs").write_text("// snap")
    assert M.detect_repo_migration_stacks(str(snap_only)) == []  # snapshot alone ≠ uses-migrations

    dj = tmp_path / "dj"
    (dj / "app" / "migrations").mkdir(parents=True)
    (dj / "app" / "migrations" / "0001_initial.py").write_text("# mig")
    assert M.detect_repo_migration_stacks(str(dj)) == ["django"]

    assert M.detect_repo_migration_stacks(str(tmp_path / "nope")) == []


def test_list_migration_files_diff_finds_new_body(tmp_path):
    repo = tmp_path / "r"
    m = repo / "src" / "Migrations"
    m.mkdir(parents=True)
    (m / "AppModelSnapshot.cs").write_text("x")
    before = M.list_migration_files(str(repo), "ef")
    (m / "20261016_AddBalance.cs").write_text("migrationBuilder.CreateTable();")
    (m / "20261016_AddBalance.Designer.cs").write_text("x")
    new = M.list_migration_files(str(repo), "ef") - before
    bodies = [f for f in new if M.is_migration_body(f, "ef")]
    assert bodies == ["src/Migrations/20261016_AddBalance.cs"]  # Designer excluded


def test_resolve_ef_projects(tmp_path):
    repo = tmp_path / "sln"
    (repo / "src" / "Data").mkdir(parents=True)
    (repo / "src" / "Api").mkdir(parents=True)
    (repo / "src" / "Data" / "Data.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
        '<PackageReference Include="Microsoft.EntityFrameworkCore"/></ItemGroup></Project>')
    (repo / "src" / "Api" / "Api.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    proj, startup = M.resolve_ef_projects(str(repo), ["src/Data/Models/Balance.cs"])
    assert proj == "src/Data/Data.csproj" and startup == "src/Api/Api.csproj"


def test_resolve_django_app():
    assert M.resolve_django_app(None, ["billing/models.py"]) == "billing"
    assert M.resolve_django_app(None, ["app/billing/models/balance.py"]) == "billing"
    assert M.resolve_django_app(None, ["README.md"]) == ""
