"""2026-11-02 (owner, "1 + B" on acmev1 PR #77 — step «Rehearse the migration on a
production-data copy with a rollback script and page-open check»): Squad-wide guards.

B1 guard-merged-migrations a PR never edits a migration that exists on the base branch
B2 env-run-steps runs on staging / production data are the team's (needs_owner_run)
B3 pr-ready-requires-build no "Ready for review" without a verified build (draft PR)
B4 bounds                      a tool / check that is a sibling step's deliverable is flagged
Synthetic data only.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from initiatives import env_run
from initiatives import migration_guard as mg
from initiatives import step_bounds as sb
from initiatives import step_bounds_tools as sbt

V1 = "Acme Backend V1"
PR = "https://github.com/Acme/acmev1/pull/77"
REHEARSE = ("Rehearse the migration on a production-data copy with a rollback script and "
            "page-open check")
BRIEF = ("Using the production-data copy from [#375], run the Backend V1 migration on a staging "
         "database restored from production, then run the classification report to confirm 0 "
         "funnels disabled. Add a rollback script and a scripted check that opens every funnel "
         "page through the Main App.")
ES114 = {"id": 114, "epic_id": 31, "phase_id": 56, "title": REHEARSE, "brief": BRIEF, "repo": V1,
         "status": "pr_open", "pr_urls": [PR], "spec_id": "spec_x"}
ES115 = {"id": 115, "epic_id": 31, "phase_id": 56, "repo": "Acme Main App",
         "title": "Add a Main App acceptance check that opens every migrated funnel page",
         "brief": "Add a check that opens every funnel page.", "status": "planned", "pr_urls": []}
ES111 = {"id": 111, "epic_id": 31, "phase_id": 56, "repo": V1, "status": "merged",
         "title": "Add a reversible SQL Server migration that tags existing funnel payment steps "
                  "as legacy mode",
         "brief": "Add a NEW EF Core migration that tags legacy steps. It must be safe to apply to "
                  "production data without loss."}
MIG = "ACA.Data/Migrations/20261101131447_funnelsupdate.cs"


def plain(s: str) -> str:
    """The text without the bidi isolation marks the card layout adds (RLM / FSI / PDI)."""
    return "".join(ch for ch in s or "" if ch not in "\u200f\u200e\u2066\u2067\u2068\u2069")


def f(name, status="added"):
    return {"filename": name, "status": status, "additions": 5, "deletions": 0, "patch": ""}


PR77 = [f(MIG, "modified"), f(MIG.replace(".cs", ".Designer.cs"), "modified"),
        f("ACA.Data/Migrations/AcmeDbContextModelSnapshot.cs", "modified"),
        f("ACA.Data/Models/ACA_DEF_Funnels.cs", "modified"),
        f("docs/Funnel-Migration-Staging-Rehearsal-Runbook.md"), f("scripts/db/README.md"),
        f("scripts/db/revert_updatedforfunnels.sql"),
        f("tools/FunnelPagesCheck/FunnelPagesCheck.csproj"), f("tools/FunnelPagesCheck/Program.cs")]
REDO = [f("docs/Funnel-Migration-Staging-Rehearsal-Runbook.md"), f("scripts/db/README.md"),
        f("scripts/db/revert_updatedforfunnels.sql")]


@pytest.fixture
def events(monkeypatch):
    from initiatives import plan_store
    ev: list = []

    def event(epic_id, kind, data):
        ev.append({"epic_id": epic_id, "kind": kind, "data_json": json.loads(json.dumps(data)),
                   "ts": None})

    def events_for(ids, kind):
        ids = {int(i) for i in ids}
        return [e for e in ev if e["kind"] == kind and int(e["epic_id"]) in ids]
    monkeypatch.setattr(plan_store, "event", event)
    monkeypatch.setattr(plan_store, "events_for", events_for)
    for k in (sb.ENV, mg.FLAG, env_run.FLAG):
        monkeypatch.setenv(k, "on")
    return ev


# ── B1: merged migrations ────────────────────────────────────────────────

@pytest.mark.parametrize("path,kind", [
    (MIG, "ef"), ("ACA.Data/Migrations/20261101131447_funnelsupdate.Designer.cs", "ef"),
    ("services/agent/alembic/versions/105_owner_decision_guard.py", "alembic"),
    ("db/migrate/20240101000000_add_users.rb", "rails"),
    ("prisma/migrations/20240101_init/migration.sql", "prisma"),
    ("shop/migrations/0007_auto.py", "django"),
    ("src/main/resources/db/migration/V3__add_index.sql", "flyway"),
    ("database/migrations/2024_01_01_create_users.php", "generic"),
    ("migrations/20240101_add.ts", "generic"),
])
def test_migration_paths(path, kind):
    assert mg.migration_kind(path) == kind


@pytest.mark.parametrize("path", ["scripts/db/revert_updatedforfunnels.sql", "docs/x.md",
                                  "shop/migrations/__init__.py", "ACA.Data/Models/ACA_DEF_Funnels.cs",
                                  "migrations/README.md", "src/Program.cs"])
def test_not_migrations(path):
    assert mg.migration_kind(path) == ""


def test_pr77_edits_existing_migration_and_snapshot():
    hits = mg.edited_existing(PR77)
    kinds = sorted(h["kind"] for h in hits)
    assert kinds == ["ef", "ef", "snapshot"]
    v = mg.violations(PR77, PR)
    assert [x["check"] for x in v] == [mg.CHECK, mg.CHECK]
    assert "عدّلت migration موجود" in v[0]["ar"] and "20261101131447_funnelsupdate.cs" in v[0]["en"]


def test_new_migration_with_snapshot_is_fine():
    ok = [f("ACA.Data/Migrations/20261103000000_tag_legacy.cs"),
          f("ACA.Data/Migrations/20261103000000_tag_legacy.Designer.cs"),
          f("ACA.Data/Migrations/AcmeDbContextModelSnapshot.cs", "modified")]
    assert mg.edited_existing(ok) == [] and mg.violations(ok) == []


def test_snapshot_alone_or_with_designer_only_is_flagged():
    only = [f("ACA.Data/Migrations/AcmeDbContextModelSnapshot.cs", "modified"),
            f("ACA.Data/Migrations/20261103000000_x.Designer.cs")]
    assert [h["kind"] for h in mg.edited_existing(only)] == ["snapshot"]


@pytest.mark.parametrize("status", ["removed", "renamed", "changed"])
def test_delete_or_rename_is_an_edit(status):
    assert mg.edited_existing([f("db/migrate/2024_x.rb", status)])


def test_rename_away_from_migrations_is_caught():
    c = {"filename": "old/x.rb", "previous_filename": "db/migrate/2024_x.rb", "status": "renamed"}
    assert mg.edited_existing([c])[0]["file"] == "old/x.rb"


@pytest.mark.parametrize("lang,title", [("ar", "عدّل migration موجود — لازم migration جديد"),
                                        ("en", "Edited a merged migration — needs a new one")])
def test_b1_card_snapshot(lang, title):
    en, ar = sb.bounds_card(REHEARSE, mg.violations(PR77, PR), project="Funnels", goal=3)
    body = plain(ar if lang == "ar" else en)
    assert title in body and "20261101131447_funnelsupdate.cs" in body
    assert ("migration جديد" in body) if lang == "ar" else ("NEW migration" in body)


# ── B4: a sibling step's tool ────────────────────────────────────────────

def test_pr77_page_check_tool_is_sibling_deliverable():
    tools = sbt.tools_in(PR77)
    assert [t["label"] for t in tools] == ["FunnelPagesCheck"]
    v = sbt.violations(ES114, PR77, [ES115, ES111], PR)
    assert len(v) == 1 and v[0]["check"] == "other_step" and v[0]["other"] == 115
    assert "FunnelPagesCheck" in v[0]["en"] and "هاد شغل الخطوة" in v[0]["ar"]


def test_own_tool_without_sibling_is_fine():
    assert sbt.violations(ES114, PR77, [ES111], PR) == []
    # a docs-only or a script named after this step's own work is not another step's
    assert sbt.violations(ES114, REDO, [ES115], PR) == []


# ── B2: needs_owner_run ──────────────────────────────────────────────────

@pytest.mark.parametrize("es", [
    ES114,
    {"title": "Run the data migration on staging and confirm counts", "brief": ""},
    {"title": "Smoke-test the checkout against the UAT environment", "brief": ""},
    {"title": "Manual QA of the new payment page", "brief": ""},
    {"title": "Validate the import", "brief": "Restore a copy of production into a sandbox "
     "and run the importer against the production-data copy."},
])
def test_human_run_detected(es):
    assert env_run.is_human_run(es)


@pytest.mark.parametrize("es", [
    ES111, ES115,
    {"title": "Add a staging config file", "brief": "Add appsettings.Staging.json with the keys."},
    {"title": "Add tests for the migration", "brief": "Unit tests run in CI."},
    {"title": "Expose GET /funnels/{id}", "brief": "Read from the production database model."},
])
def test_not_human_run(es):
    assert not env_run.is_human_run(es)


def test_bounds_kind_and_brief_block():
    assert env_run.KIND in sb.bounds_for(ES114)["kinds"]
    assert env_run.KIND not in sb.bounds_for(ES111)["kinds"]
    blk = env_run.brief_block(ES114)
    assert "HUMAN RUN" in blk and "Never claim it was run" in blk and "reference that step" in blk
    from initiatives import plan
    assert "RUNS ON REAL ENVIRONMENTS" in plan.PLAN_SYSTEM


def test_tooling_only_and_artifacts():
    assert env_run.tooling_only(REDO) and not env_run.tooling_only(PR77)
    art = env_run.artifacts(REDO)
    assert art["runbook"] == "docs/Funnel-Migration-Staging-Rehearsal-Runbook.md"
    assert art["files"][0] == "scripts/db/revert_updatedforfunnels.sql"


def _run_hook(events, monkeypatch, es, changes, *, checked=True):
    from initiatives import approvals, plan_store
    asked, sql = [], []

    async def ask(**kw):
        asked.append(kw)
        return 950

    class DB:
        def execute(self, q, args=()):
            sql.append((q, args))
            return 1
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    monkeypatch.setattr(plan_store, "_db", lambda: DB())
    import initiatives.step_bounds_recheck as sbr
    monkeypatch.setattr(sbr, "card_ctx", lambda t, e, i=None: ("Funnels", 3))
    if checked:
        plan_store.event(es["epic_id"], sb.EV_CHECKED, {"epic_spec": es["id"],
                                                        "prs": es["pr_urls"], "rules": 2})
    out = asyncio.run(env_run.on_finished("t", {"id": "ini"}, es, [es], fetch={PR: changes}.get))
    return out, asked, sql


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_owner_run_card_snapshot(lang):
    en, ar = env_run.card(ES114, env_run.artifacts(REDO), project="Funnels", goal=3)
    body = plain(ar if lang == "ar" else en)
    if lang == "ar":
        for s in ("🧪", "بدها تشغيل منكم", "staging مع نسخة من بيانات الإنتاج",
                  "الخطوة لسا مش خالصة", "الـrunbook: docs/Funnel-Migration-Staging-Rehearsal-Runbook.md",
                  PR + "/files", "revert_updatedforfunnels.sql", "اكبس ✅ والصق النتايج"):
            assert s in body, s
    else:
        for s in ("Needs your run", "staging with a production-data copy", "NOT done yet",
                  "Runbook: docs/Funnel-Migration-Staging-Rehearsal-Runbook.md"):
            assert s in body, s


def test_card_kind_buttons_and_labels():
    from chat import actions, card_layout, cards
    q = {"source": "question:squad", "subject_kind": "epic_spec",
         "raci_snapshot": {env_run.SNAP_KEY: {"prs": [PR]}}}
    assert cards.decision_kind(q) == "spec_run"
    c = cards.build("spec_run", "x", iid="ini", did=9, lang="ar")
    labels = [b["label"] if isinstance(b, dict) else b.label for b in c.actions]
    assert labels == ["✅ شغّلناها والنتايج تمام", "⏭️ اعتبرها خلصت بلا merge", "⏭️ تخطّاها",
                      "✏️ تعديل"]
    assert card_layout.H_OPTS[1] in plain(c.text)
    assert actions.command_for("spec_run", "ran", "ini", 9, "all green, 0 broken") == (
        "answer", "ini 9 ran: all green, 0 broken")
    assert actions.command_for("spec_run", "skip", "ini", 9) == ("answer", "ini 9 skip")
    assert cards.outcome_line("spec_run", "ran", "Alex", "telegram", "", "ar").startswith(
        "✅ انشغّلت منكم")


# ── 2026-11-02 17:35 (owner): a session parked on a HUMAN is idle for the deploy gate ──

@pytest.mark.parametrize("state,human", [
    ("spec_awaiting_planner_answer", True), ("awaiting_clarification", True),
    ("awaiting_user_input", True), ("spec_awaiting_preview_approval", True),
    ("spec_pending_approval", True), ("spec_todos_pending_confirmation", True),
    ("awaiting_ci", False), ("spec_executing_parallel", False), ("executing", False), ("", False),
])
def test_awaiting_human_states(state, human):
    from v2.states import is_awaiting_human
    assert is_awaiting_human(state) is human


def test_deploy_guard_parked_on_any_human_wait_is_idle(monkeypatch):
    from reliability import deploy_guard as dg

    class _DB:
        def fetch_all(self, sql, params=None):
            if "epic_specs" in sql:
                return [{"id": i, "status": "dispatched", "spec_id": f"s{i}", "title": "t",
                         "tenant_id": "t", "initiative_id": "ini", "created_by": "u", "project": "P",
                         "session_state": st}
                        for i, st in ((1, "awaiting_user_input"), (2, "spec_pending_approval"),
                                      (3, "spec_executing_parallel"), (4, "awaiting_ci"))]
            return []
    monkeypatch.setattr(dg, "_db", lambda: _DB())
    assert [r["id"] for r in dg.busy_runs()] == ["3", "4"]
