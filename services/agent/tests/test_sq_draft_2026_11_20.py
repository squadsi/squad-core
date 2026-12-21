"""sq-draft 2026-11-20 — no verification ran on the owner's requests, so every PR stayed a draft.

Live records (11-18/19, read-only): every Example journey check stopped at the seed phase on CodeBuild
("the local copy could not be started (seed): no tenant / owner entity found in the schema" — v1API#458,
#459, #460, mainapp#7, b2bService#48 …): its schema has no tenant / academy / company table, and the
seed planner gave up. Six other checks stayed "running" for good — a deploy restarted the worker
mid-run and nothing ran them again (superagent#57, v1API#453, #456, #457, b2bService#48, mainapp#7).

no tenant table in the default schema → every user schema is read
(a DbContext with its own default schema), still none → a one-owner product is seeded (owner = a user
row, products / member rows without a tenant column), and a failure names what was seen.
a worker cron re-runs a killed check once (70 min – 24 h old).
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import resume as rs  # noqa: E402
from v2.journey import seed as sd  # noqa: E402
from v2.journey import stack_journey as sj  # noqa: E402
from v2.journey import stackplan  # noqa: E402


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before hold-info-only (default on now)."""


def _c(t, c, ty="int", n="NO", i=0, d=0, s="dbo"):
    return {"s": s, "t": t, "c": c, "ty": ty, "n": n, "i": i, "d": d, "comp": 0}


def _identity_lms(prefix=""):
    """A one-owner LMS shaped like an ASP.NET Identity back: users, courses with a price, enrolments."""
    s = prefix.rstrip(".") or "dbo"
    t = lambda n: prefix + n  # noqa: E731
    return [
        _c(t("AspNetUsers"), "Id", "nvarchar", s=s), _c(t("AspNetUsers"), "Email", "nvarchar", "YES", s=s),
        _c(t("AspNetUsers"), "UserName", "nvarchar", "YES", s=s),
        _c(t("AspNetUsers"), "NormalizedEmail", "nvarchar", "YES", s=s),
        _c(t("Courses"), "Id", i=1, s=s), _c(t("Courses"), "Title", "nvarchar", s=s),
        _c(t("Courses"), "Price", "decimal", s=s),
        _c(t("Trainees"), "Id", i=1, s=s), _c(t("Trainees"), "UserId", "nvarchar", s=s),
        _c(t("Trainees"), "FullName", "nvarchar", "YES", s=s),
        _c(t("Logs"), "Id", i=1, s=s), _c(t("Logs"), "Message", "nvarchar", "YES", s=s),
    ]


def _pks(cols):
    out = {}
    for c in cols:
        if c["c"] == "Id":
            out.setdefault(c["t"], []).append("Id")
    return out


def _multi_tenant():
    return [
        _c("Academies", "Id", i=1), _c("Academies", "Name", "nvarchar"),
        _c("AspNetUsers", "Id", "nvarchar"), _c("AspNetUsers", "Email", "nvarchar", "YES"),
        _c("AspNetUsers", "AcademyId"),
        _c("Courses", "Id", i=1), _c("Courses", "AcademyId"), _c("Courses", "Title", "nvarchar"),
        _c("Courses", "Price", "decimal"),
    ]


# ── seed planner ────────────────────────────────────────────────────────────

def test_one_owner_schema_failed_before_and_seeds_now():
    cols = _identity_lms()
    old = sd.plan("sqlserver", cols, _pks(cols), [], actors={})
    assert old["error"] == "no tenant / owner entity found in the schema"
    p = sd.plan("sqlserver", cols, _pks(cols), [], actors={}, single_tenant=True)
    assert not p.get("error")
    assert p["seed"]["single_tenant"] is True and "tenant_id" not in p["seed"]
    assert p["seed"]["user_id"] == sd.USER_ID
    sql = "\n".join(p["statements"])
    assert "INSERT INTO [AspNetUsers]" in sql and "owner@squad.local" in sql
    assert "INSERT INTO [Courses]" in sql and [x["table"] for x in p["seed"]["products"]] == ["Courses", "Courses"]
    assert "INSERT INTO [Trainees]" in sql                      # the member's own end-user row
    assert p["seed"]["member"]["tables"] == ["Trainees"]
    # the statement the stack checks first (s0 / s1) is the owner row
    assert "AspNetUsers" in p["statements"][1]


def test_multi_tenant_schema_is_planned_exactly_as_before():
    cols = _multi_tenant()
    a = sd.plan("sqlserver", cols, _pks(cols), [], actors={})
    b = sd.plan("sqlserver", cols, _pks(cols), [], actors={}, single_tenant=True)
    assert a == b and a["seed"]["tenant_id"] == sd.TENANT_ID and "single_tenant" not in a["seed"]


def test_no_user_table_still_fails_and_says_what_it_saw():
    cols = [_c("Logs", "Id", i=1), _c("Logs", "Message", "nvarchar"), _c("Jobs", "Id", i=1, s="HangFire")]
    p = sd.plan("sqlserver", cols, _pks(cols), [], single_tenant=True)
    assert p["error"].startswith("no tenant / owner entity found in the schema (2 tables")
    assert "user table: none" in p["error"] and "dbo" in p["error"]
    assert sd.no_tenant_reason([], {}) == "no tenant / owner entity found in the schema (0 tables; user table: none)"


def test_schema_qualified_tables_are_found_and_quoted():
    cols = [{**c, "t": "mas." + c["t"], "s": "mas"} for c in _multi_tenant()]
    p = sd.plan("sqlserver", cols, _pks(cols), [], single_tenant=True)
    assert p["roles"]["tenant"] == "mas.Academies"
    assert "INSERT INTO [mas].[Academies]" in "\n".join(p["statements"])
    assert sd._q("postgres", "app.users") == '"app"."users"'


def test_every_schema_reads_name_non_default_tables_by_schema():
    ms, pg = sd.INTROSPECT_ALL["sqlserver"], sd.INTROSPECT_ALL["postgres"]
    assert set(ms) == set(pg) == {"columns", "pks", "fks"}
    assert "AND c.TABLE_SCHEMA = 'dbo'" not in ms["columns"] and "NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest')" in ms["columns"]
    assert "CASE WHEN c.TABLE_SCHEMA = 'dbo' THEN c.TABLE_NAME ELSE c.TABLE_SCHEMA + '.' + c.TABLE_NAME END t" in ms["columns"]
    assert "OBJECT_SCHEMA_NAME(f.referenced_object_id)" in ms["fks"]
    assert "c.table_schema || '.' || c.table_name" in pg["columns"] and "left(c.table_schema, 3) <> 'pg_'" in pg["columns"]
    # the default-schema reads are unchanged
    assert "c.TABLE_SCHEMA = 'dbo'" in sd.INTROSPECT["sqlserver"]["columns"]


# ── the stack's seed phase (stack_journey.schema_and_seed) ─────────────────

class _Stop(Exception):
    pass


def _run_seed(monkeypatch, tmp_path, default_cols, all_cols, solo=True):
    calls = []
    monkeypatch.setitem(sys.modules, "seed", sd)
    monkeypatch.setattr(sj, "RUN", str(tmp_path))
    monkeypatch.setattr(sj, "sh", lambda *a, **k: (True, str(tmp_path / "x.log")))
    monkeypatch.setattr(sj, "tail", lambda *a, **k: "SQJ schema=migrations")
    monkeypatch.setattr(sj, "phase", lambda *a, **k: None)
    logs = []
    monkeypatch.setattr(sj, "log", lambda m: logs.append(m))

    def fail(ph, err, lf=None):
        raise _Stop(f"{ph}: {err}")
    monkeypatch.setattr(sj, "fail", fail)

    def run_sql(td, env, items, logname):
        calls.append(logname)
        if logname in ("introspect", "introspect_all"):
            cols = default_cols if logname == "introspect" else all_cols
            return [{"tag": "columns", "ok": True, "rows": cols}, {"tag": "pks", "ok": True,
                     "rows": [{"t": t, "c": c} for t, cs in _pks(cols).items() for c in cs]},
                    {"tag": "fks", "ok": True, "rows": []}]
        return [{"tag": i["tag"], "ok": True} for i in items]
    monkeypatch.setattr(sj, "run_sql", run_sql)
    plan = {"tool": {"dir": "sqj_tool", "files": {}}, "seed_actors": {}, "seed_single_tenant": solo}
    db = {"engine": "sqlserver", "host": "127.0.0.1", "port": 1433, "name": "squadjourney", "password": "x"}
    return sj.schema_and_seed(plan, db), calls, logs


def test_stack_reads_every_schema_when_dbo_has_no_tenant(monkeypatch, tmp_path):
    dbo = _identity_lms()[:4]                                            # only the Identity tables in dbo
    allc = dbo + [{**c, "t": "mas." + c["t"], "s": "mas"} for c in _multi_tenant() if c["t"] != "AspNetUsers"]
    info, calls, logs = _run_seed(monkeypatch, tmp_path, dbo, allc)
    assert calls == ["introspect", "introspect_all", "seed"]
    assert info["roles"]["tenant"] == "mas.Academies" and info["seed"]["tenant_id"] == sd.TENANT_ID
    assert any("reading every schema" in m for m in logs)


def test_stack_seeds_one_owner_product(monkeypatch, tmp_path):
    cols = _identity_lms()
    info, calls, logs = _run_seed(monkeypatch, tmp_path, cols, cols)
    assert info["seed"]["single_tenant"] is True and info["statements"] > 0
    assert any("one-owner product" in m for m in logs)


def test_stack_flag_off_fails_as_before(monkeypatch, tmp_path):
    cols = _identity_lms()
    with pytest.raises(_Stop, match=r"^seed: no tenant / owner entity found in the schema$"):
        _run_seed(monkeypatch, tmp_path, cols, cols, solo=False)


# ── orphaned "running" checks ────────────────────────────────────────────────

def _at(min_ago, now):
    return (datetime.fromtimestamp(now, timezone.utc) - timedelta(minutes=min_ago)).isoformat()


def test_orphans_picks_only_killed_runs():
    now = 1_795_000_000.0
    g = {"prs": [{"url": "https://github.com/o/r/pull/1"}]}
    rows = [
        {"id": "spec_killed", "journey": {"status": "running", "at": _at(120, now)}, "gate": g},
        {"id": "spec_fresh", "journey": {"status": "running", "at": _at(20, now)}, "gate": g},
        {"id": "spec_old", "journey": {"status": "running", "at": _at(26 * 60, now)}, "gate": g},
        {"id": "spec_once", "journey": {"status": "running", "at": _at(120, now), "resumed": 1}, "gate": g},
        {"id": "spec_nopr", "journey": {"status": "running", "at": _at(120, now)}, "gate": {}},
        {"id": "spec_done", "journey": {"status": "passed", "at": _at(120, now)}, "gate": g},
        {"id": "spec_here", "journey": {"status": "running", "at": _at(120, now)}, "gate": g},
        {"id": "spec_bad_at", "journey": {"status": "running", "at": "?"}, "gate": g},
    ]
    assert rs.orphans(rows, now=now, active={"spec_here"}) == ["spec_killed"]


def test_resume_orphans_reruns_from_the_stored_gate(monkeypatch):
    seen = []

    async def fake_resume(sid, **kw):
        seen.append((sid, kw["gate"]["lang"], kw["tenant_id"], kw["resumed"]))
    monkeypatch.setattr(rs, "resume", fake_resume)
    monkeypatch.setattr(rs, "_flag_on", lambda: True)
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    rows = [{"id": "spec_a", "tenant_id": "tenant_x", "journey": {"status": "running", "at": old},
             "gate": {"prs": [{"url": "u"}], "lang": "ar"}}]
    out = asyncio.run(rs.resume_orphans(rows=rows))
    assert {k: out[k] for k in ("running", "resumed")} == {"running": 1, "resumed": 1} \
        and seen == [("spec_a", "ar", "tenant_x", 1)]
    monkeypatch.setattr(rs, "_flag_on", lambda: False)
    assert asyncio.run(rs.resume_orphans(rows=rows)) == {"off": True}


def test_resume_runs_the_check_and_finishes_through_the_gate(monkeypatch):
    from v2.journey import run as jr
    recs, fin = [], []
    monkeypatch.setattr(jr, "_record", lambda sid, rec, update_spec=None: recs.append(dict(rec)))

    async def fake_run(sid, verdict, gate, runner=None):
        assert sid in jr._active and verdict["prs"] == gate["prs"]
        return {"status": "passed", "rows": []}

    async def fake_finish(sid, rec, verdict, gate, notify=True):
        fin.append((sid, rec["status"], rec["resumed"], notify))
    monkeypatch.setattr(jr, "_run_for_spec", fake_run)
    monkeypatch.setattr(jr, "finish", fake_finish)
    monkeypatch.setattr(rs, "enabled", lambda t: True)
    gate = {"status": "unverified_no_ci", "prs": [{"url": "https://github.com/o/r/pull/2"}], "lang": "en"}
    rec = asyncio.run(rs.resume("spec_b", gate=gate, tenant_id="t", notify=False, schedule=False))
    assert rec["status"] == "running" and recs[0]["resumed"] == 1
    assert fin == [("spec_b", "passed", 1, False)] and "spec_b" not in jr._active


def test_worker_runs_the_sweep():
    from job_queue import cost_scope
    assert "journey_orphan_sweep" in cost_scope.JOBS
    src = open(os.path.join(os.path.dirname(cost_scope.__file__), "worker.py")).read()
    assert "_arq_cron(journey_orphan_sweep," in src


# ── a config value the back parses at startup ───────

_LIVE_LOG = """fail: Microsoft.Extensions.Hosting.Internal.Host[11]
      Hosting failed to start
      System.ArgumentNullException: Value cannot be null. (Parameter 's')
         at System.Int32.Parse(String s)
         at MAS.Helpers.Constants.get_FileExpirationInMinutes() in /codebuild/output/src1/src/v1API/MAS.Services/Helpers/Constants.cs:line 40
         at MAS.Services.FileService..ctor(IConfiguration configuration)
"""


def _back(tmp_path):
    (tmp_path / "MAS.APII").mkdir()
    (tmp_path / "MAS.Services" / "Helpers").mkdir(parents=True)
    (tmp_path / "MAS.Services" / "Helpers" / "Constants.cs").write_text(
        'public static class Constants {\n'
        '  public static IConfiguration StaticConfig { get; set; }\n'
        '  public static int FileExpirationInMinutes => int.Parse(StaticConfig["AppSettings:FileExpirationInMinutes"]);\n'
        '  public static bool UseCdn => bool.Parse(StaticConfig.GetSection("Cdn:Enabled").Value);\n'
        '  public static int Page(HttpRequest Request) => int.Parse(Request.Query["page"]);\n'
        '}\n')
    return tmp_path


def test_parsed_config_keys_found_in_any_project_of_the_back(tmp_path):
    from v2.journey import required as rq
    root = _back(tmp_path)
    got = rq.scan_parsed(str(root))
    assert got == {"AppSettings:FileExpirationInMinutes": {"min_len": 0, "why": "parse:int"},
                   "Cdn:Enabled": {"min_len": 0, "why": "parse:bool"}}           # Request.Query is not config
    adds = rq.fill(got, settings={"AppSettings": {"Secret": "dummy"}}, env={})
    assert adds == {"AppSettings__FileExpirationInMinutes": "60", "Cdn__Enabled": "false"}
    assert rq.fill(got, settings={"AppSettings": {"FileExpirationInMinutes": "15"}, "Cdn": {"Enabled": "true"}}, env={}) == {}


def test_stackplan_merges_parsed_keys_only_when_flag_on(tmp_path, monkeypatch):
    root = _back(tmp_path)
    monkeypatch.setattr(stackplan, "parsed_config", lambda: True)
    adds, names = stackplan.throwaway_env(str(root / "MAS.APII"), {}, {}, {}, parsed_root=str(root))
    assert adds["AppSettings__FileExpirationInMinutes"] == "60"
    assert {"service": "back", "key": "AppSettings:FileExpirationInMinutes", "from": "code"} in names
    monkeypatch.setattr(stackplan, "parsed_config", lambda: False)
    adds, _ = stackplan.throwaway_env(str(root / "MAS.APII"), {}, {}, {}, parsed_root=str(root))
    assert "AppSettings__FileExpirationInMinutes" not in adds


def test_startup_parse_null_names_the_key(tmp_path, monkeypatch):
    from v2.journey import required as rq
    assert rq.parse_null_from_log(_LIVE_LOG) == [("FileExpirationInMinutes", "int")]
    assert rq.parse_null_from_log("at System.Int32.Parse(String s)\n at A.B.get_X()") == []   # no ArgumentNullException
    root = _back(tmp_path)
    assert rq.key_for_member(str(root), "FileExpirationInMinutes") == "AppSettings:FileExpirationInMinutes"
    assert rq.key_for_member(str(root), "Unknown") == "Unknown"
    monkeypatch.setitem(sys.modules, "required", rq)
    monkeypatch.setattr(sj, "RUN", str(tmp_path))
    monkeypatch.setattr(sj, "tail", lambda *a, **k: _LIVE_LOG)
    monkeypatch.setattr(sj, "log", lambda m: None)
    monkeypatch.setattr(sj, "THROWAWAY", {"on": True, "filled": [], "parsed": True})
    adds = sj.retry_env({"dir": "."}, {}, "x.log", "back_run")
    assert adds == {"AppSettings__FileExpirationInMinutes": "60"}
    assert sj.THROWAWAY["filled"][0]["from"] == "startup error (parsed int)"
    monkeypatch.setattr(sj, "THROWAWAY", {"on": True, "filled": [], "parsed": False})
    assert sj.retry_env({"dir": "."}, {}, "x.log", "back_run") == {}


def test_cors_origin_from_config_gets_a_url(tmp_path):
    from v2.journey import required as rq
    (tmp_path / "Startup.cs").write_text(
        'var origin = Configuration["Settings:PanelOrigin"];\n'
        'services.AddCors(o => o.AddPolicy("p", b => b.WithOrigins(origin).AllowAnyHeader()));\n'
        'services.AddCors(o => o.AddPolicy("q", b => b.WithOrigins(_config.GetValue<string>("Cors:Site"))));\n'
        'services.AddCors(o => o.AddPolicy("r", b => b.WithOrigins("https://x.example")));\n')
    got = rq.scan_parsed(str(tmp_path))
    assert got == {"Settings:PanelOrigin": {"min_len": 0, "why": "parse:url"}, "Cors:Site": {"min_len": 0, "why": "parse:url"}}
    assert rq.fill(got, settings={}, env={}) == {"Settings__PanelOrigin": rq.DEAD_URL, "Cors__Site": rq.DEAD_URL}


def test_origin_keys_from_args_variables_and_options(tmp_path):
    from v2.journey import required as rq
    (tmp_path / "Program.cs").write_text(
        'var origins = new[] { builder.Configuration["Settings:PanelUrl"], builder.Configuration["Settings:SiteUrl"] };\n'
        'builder.Services.AddCors(o => o.AddPolicy("a", b => b.WithOrigins(origins).AllowAnyHeader()));\n'
        'builder.Services.AddCors(o => o.AddPolicy("b", b => b.WithOrigins(Configuration["Cors:One"], "https://x.example")));\n'
        'builder.Services.AddCors(o => o.AddPolicy("c", b => b.WithOrigins(appSettings.StudentPortal)));\n'
        'builder.Services.Configure<AppSettings>(builder.Configuration.GetSection("AppSettings"));\n')
    (tmp_path / "AppSettings.cs").write_text('public class AppSettings { public string StudentPortal { get; set; } public int N { get; set; } }\n')
    got = rq.scan_parsed(str(tmp_path))
    assert set(got) == {"Settings:PanelUrl", "Settings:SiteUrl", "Cors:One", "AppSettings:StudentPortal"}
    assert {v["why"] for v in got.values()} == {"parse:url"}


def test_error_lines_keep_the_apps_own_frames(tmp_path):
    p = tmp_path / "back_run.log"
    p.write_text("Unhandled exception. System.ArgumentNullException: Value cannot be null. (Parameter 'origin')\n"
                 "   at Microsoft.AspNetCore.Cors.Infrastructure.CorsPolicyBuilder.GetNormalizedOrigin(String origin)\n"
                 "   at Program.<>c__DisplayClass0_0.<<Main>$>b__12(CorsPolicyBuilder b) in /src/v1API/MAS.APII/Program.cs:line 120\n"
                 "   at System.Linq.Enumerable.ToArray()\n")
    out = sj.error_lines(str(p))
    assert "Parameter 'origin'" in out and "Program.cs:line 120" in out and "GetNormalizedOrigin" not in out


# ── fix 5: a documentation-only PR is not held as "unverified" (b2bService#48) ──
B48 = "https://github.com/Example-Academy/b2bService/pull/48"


def _gh48(files, checks=None):
    def http_get(url, headers):
        if url.endswith("/pulls/48"):
            return {"head": {"sha": "2955556f"}, "base": {"ref": "main"}, "state": "open"}
        if "/pulls/48/files" in url:
            return files
        if "/check-runs" in url:
            return {"check_runs": checks or []}
        if url.endswith("/status"):
            return {"statuses": []}
        return []          # no workflows on main
    return http_get


def test_docs_only_pr_is_not_held_unverified(monkeypatch):
    import time

    from v2.orchestration import pr_ready_gate as prg
    from v2.orchestration import success_gate as sg
    md = [{"filename": "short-courses-parity-report.md", "status": "added"},
          {"filename": "short-courses-test-scenarios.md", "status": "added"}]
    ci = sg.fetch_ci_sync(B48, token_for=lambda r: "t", http_get=_gh48(md))
    assert ci["state"] == "none" and ci["docs_only"] is True
    now = time.time()
    v = sg.evaluate(prs=[{"url": B48, "project_id": "proj_0a132aa24ec9"}],
                    builds={"proj_0a132aa24ec9": {"verdict": "toggle_off"}}, ci={B48: ci}, blockers=[],
                    started_at=now, now=now)
    assert v["status"] == sg.VERIFIED and v["prs"][0]["verdict"] == "green" and v["prs"][0]["docs_only"] is True
    an = {"success_gate": v, "sg_build:proj_0a132aa24ec9": {"verdict": "toggle_off"},
          "journey": {"status": "not_run", "reason": "no runnable journey could be derived"}}
    assert prg.reasons(an, pr_url=B48, project_id="proj_0a132aa24ec9") == []
    # a regate stores awaiting_ci + the per-PR rows: the PR's own green row releases it
    rec = {**v, "status": sg.AWAITING_CI, "positive": False}
    assert prg.reasons({"success_gate": rec}, pr_url=B48, project_id="proj_0a132aa24ec9") == []


@pytest.mark.parametrize("files", [
    [{"filename": "README.md"}, {"filename": "src/app.ts"}],
    [{"filename": "requirements.txt"}],
    [{"filename": "pages/about.mdx"}],
    [{"filename": "docs/a.md", "previous_filename": "src/a.cs"}],
    [{"filename": "x%d.md" % i} for i in range(100)],
    {"message": "Not Found"},
    [],
])
def test_code_or_unknown_files_stay_held(files):
    import time

    from v2.orchestration import success_gate as sg
    ci = sg.fetch_ci_sync(B48, token_for=lambda r: "t", http_get=_gh48(files))
    assert "docs_only" not in ci
    now = time.time()
    v = sg.evaluate(prs=[{"url": B48, "project_id": "p"}], builds={"p": {"verdict": "toggle_off"}},
                    ci={B48: ci}, blockers=[], started_at=now - 10_000, now=now)
    assert v["status"] == sg.NO_CI
