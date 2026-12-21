"""sq-advisor-migration 2026-11-18 (owner «اي» 13:07 UTC): the 🔁 Generate again /
migration follow-up path applies migration-scope-trim like the step path does. Synthetic
fixtures only — made-up repo, tables and PR patches; no customer code.
"""
from __future__ import annotations

import os
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from tests.test_migcard_2026_11_08 import _csproj, _git, _run  # noqa: E402
from v2 import migration_check as mc  # noqa: E402
from v2 import migration_owner as mo  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402

MIG = "Acme.Data/Migrations/20261118130000_Squad_database_change"
UP_NEW = ('migrationBuilder.CreateTable(name: "Acme_Chat_Sessions", columns: table => new { Id = '
          'table.Column<int>(nullable: false) }, constraints: table => { table.PrimaryKey("PK_x", x => x.Id); '
          'table.ForeignKey(name: "FK_s_c", column: x => x.companyId, principalTable: "Companies", '
          'principalColumn: "Id"); });\n'
          'migrationBuilder.CreateIndex(name: "IX_s_c", table: "Acme_Chat_Sessions", column: "companyId");\n')
DRIFT = ('migrationBuilder.DropColumn(name: "legacyCode", table: "Invoices");\n'
         'migrationBuilder.AlterColumn<string>(name: "note", table: "Orders", nullable: true);\n')
DOWN = ('migrationBuilder.DropTable(name: "Acme_Chat_Sessions");\n'
        'migrationBuilder.AddColumn<string>(name: "legacyCode", table: "Invoices");\n')
PATCHES = {"Acme.Data/Models/Chat.cs": "@@ -0,0 +1,3 @@\n+public class Acme_Chat_Session { public int Id; }\n",
           "Acme.Data/DataContext.cs": ("@@ -10,3 +10,4 @@\n public DbSet<Invoice> Invoices { get; set; }\n"
                                        "+public DbSet<Acme_Chat_Session> Acme_Chat_Sessions { get; set; }\n")}
ITEM = {"project_id": "proj_x", "pr_url": "https://github.com/acme/api/pull/9", "branch": "squadcode/x",
        "stack": "ef", "entity": [{"path": "Acme.Data/Models/Chat.cs", "fields": ["Id"]},
                                   {"path": "Acme.Data/DataContext.cs", "fields": ["Acme_Chat_Sessions"]}]}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _csproj(root, "Acme.Data/Acme.Data.csproj")
    _csproj(root, "Acme.Api/Acme.Api.csproj", web=True)
    (root / "Acme.Data/Migrations").mkdir(parents=True)
    (root / "Acme.Data/Migrations/20261101000000_Init.cs").write_text("migrationBuilder.CreateTable(")
    (root / "Acme.Data/Migrations/20261101000000_Init.Designer.cs").write_text("[Migration(\"x\")]")
    (root / "Acme.Data/Migrations/DataContextModelSnapshot.cs").write_text("snap")
    (root / "Acme.Data/Models").mkdir()
    (root / "Acme.Data/Models/Chat.cs").write_text("public class Acme_Chat_Session { public int Id; }\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root


def _builder(root, up):
    def run(cmd, cwd, t):
        if cmd.startswith("dotnet ef"):
            d = root / "Acme.Data/Migrations"
            (root / (MIG + ".cs")).write_text(
                "public partial class X { protected override void Up(MigrationBuilder migrationBuilder)\n{\n"
                + up + "}\nprotected override void Down(MigrationBuilder migrationBuilder)\n{\n" + DOWN + "}\n}\n")
            (root / (MIG + ".Designer.cs")).write_text(
                '[DbContext(typeof(DataContext))]\n[Migration("20261118130000_Squad_database_change")]')
            (d / "DataContextModelSnapshot.cs").write_text(
                'snap\nmodelBuilder.Entity("Acme.Data.Models.Acme_Chat_Session", b => { b.ToTable("Acme_Chat_Sessions"); });')
        return (0, "", "", False)
    return run


def _regen(root, up, monkeypatch, *, patches=None, pushed=None):
    monkeypatch.setattr(sg, "clear_blocker", lambda *a, **k: True)
    monkeypatch.setattr(mc, "save_record", lambda *a, **k: True)
    seen = []

    async def ensure(**kw):
        return True

    async def push(**kw):
        (pushed if pushed is not None else []).append(kw)
        return True, ""

    def diffs(tenant, url):
        seen.append(url)
        return PATCHES if patches is None else patches
    res = _run(mo.regenerate("spec_x", ITEM, "tenant_t", run_builder=_builder(root, up), ensure_ws=ensure,
                             push=push, get_project=lambda p: {"id": p, "repos": {"api": "acme/api"}},
                             pr_state=lambda t, u: {"state": "open", "merged": False},
                             spec_state=lambda s: "partial_success", workspace=str(root), pr_diffs=diffs))
    return res, seen


def test_new_tables_committed_despite_unrelated_drift(repo, monkeypatch):
    pushed = []
    res, seen = _regen(repo, UP_NEW + DRIFT, monkeypatch, pushed=pushed)
    assert res["ok"], res
    assert res["created_tables"] == ["Acme_Chat_Sessions"]
    assert {t["table"] for t in res["trimmed_ops"]} == {"Invoices", "Orders"}
    assert seen == [ITEM["pr_url"]] and pushed
    body = (repo / (MIG + ".cs")).read_text()
    assert "Invoices" not in body and "Orders" not in body          # Up AND Down trimmed
    assert "CreateIndex" in body and "DropTable" in body
    log = subprocess.run(["git", "show", "--name-only", "--format=%s", "HEAD"], cwd=repo,
                         capture_output=True, text=True).stdout
    assert "Squad_database_change" in log and "Chat.cs" not in log
    txt = mo.result_text([res])
    assert txt.startswith("✅") and "Invoices" in txt and "already there" in txt


def test_context_line_is_not_a_mention(repo, monkeypatch):
    """'Invoices' only appears as a diff CONTEXT line → still out of scope (trimmed)."""
    res, _ = _regen(repo, UP_NEW + DRIFT, monkeypatch)
    assert res["ok"] and "Invoices" in {t["table"] for t in res["trimmed_ops"]}


def test_destructive_on_a_table_the_change_touches_still_refuses(repo, monkeypatch):
    patches = {**PATCHES, "Acme.Data/Models/Invoice.cs": ("@@ -1 +1 @@\n-modelBuilder.Entity<Invoice>().ToTable(\"Invoices\")"
                                                         ".Property(x => x.legacyCode);\n")}
    pushed = []
    res, _ = _regen(repo, UP_NEW + DRIFT, monkeypatch, patches=patches, pushed=pushed)
    assert not res["ok"] and res["why"] == "destructive" and not pushed
    assert {"op": "DropColumn", "table": "Invoices"} in res["destructive_ops"]
    assert not (repo / (MIG + ".cs")).exists()                       # undone


def test_no_drift_makes_no_network_call(repo, monkeypatch):
    res, seen = _regen(repo, UP_NEW, monkeypatch)
    assert res["ok"] and seen == [] and not res.get("trimmed_ops")


def test_flag_off_keeps_legacy_refusal(repo, monkeypatch):
    from v2 import migration_autogen as ma
    monkeypatch.setattr(ma, "scope_trim_on", lambda: False)
    res, seen = _regen(repo, UP_NEW + DRIFT, monkeypatch)
    assert not res["ok"] and res["why"] == "destructive" and seen == []


def test_changed_lines_only():
    assert mo._changed_lines("--- a/x\n+++ b/x\n@@\n ctx Invoices\n+new Chat\n-old Thing\n") == "new Chat\nold Thing"


def test_trim_leaves_no_blank_blocks():
    from v2 import migration_autogen as ma2
    src = ("public partial class X : Migration\n{\n    protected override void Up(MigrationBuilder migrationBuilder)\n    {\n"
           "        migrationBuilder.AlterColumn<string>(name: \"k\", table: \"Legacy\", type: \"nvarchar(450)\");\n\n"
           "        migrationBuilder.AlterColumn<string>(name: \"j\", table: \"Legacy\", type: \"nvarchar(450)\");\n\n"
           "        migrationBuilder.CreateTable(name: \"Acme_Chat\", columns: table => new { Id = 1 });\n    }\n\n"
           "    protected override void Down(MigrationBuilder migrationBuilder)\n    {\n"
           "        migrationBuilder.DropTable(name: \"Acme_Chat\");\n\n"
           "        migrationBuilder.AlterColumn<string>(name: \"k\", table: \"Legacy\", type: \"nvarchar(128)\");\n    }\n}\n")
    new, trimmed = ma2.trim_out_of_scope(src, {"acme_chat"})
    assert [t["table"] for t in trimmed] == ["Legacy", "Legacy"]
    assert "Legacy" not in new and "\n\n\n" not in new
    assert "    {\n        migrationBuilder.CreateTable" in new
    assert 'DropTable(name: "Acme_Chat");\n    }' in new
