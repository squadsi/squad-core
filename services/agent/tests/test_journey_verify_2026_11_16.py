"""Squad fix #1 + #3 (2026-11-16): verify the journey, not the diff — v2/journey.

Stack discovery → recipe, config scrubbing, synthetic seed, journey execution with the
#3 rendered-control rule, ✅/❌ verdict, honest "journey not run: <reason>", gate hold
and card line, flag default on (off = rollback).
"""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

from v2.journey import discover, run, scrub, seed, spec, verdict, walk


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _dotnet_angular(tmp_path):
    b = str(tmp_path / "api")
    _w(b, "Api/Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>')
    _w(b, "Api/Program.cs", 'var b = WebApplication.CreateBuilder(args);\n'
       'b.Services.AddDbContext<ShopContext>(o => o.UseSqlServer(b.Configuration.GetConnectionString("Main")));\n'
       'b.Services.AddAuthentication().AddJwtBearer(o => { o.TokenValidationParameters = new() {\n'
       '  IssuerSigningKey = new SymmetricSecurityKey(Encoding.UTF8.GetBytes(b.Configuration["Jwt:Key"])),\n'
       '  ValidIssuer = b.Configuration["Jwt:Issuer"], ValidAudience = b.Configuration["Jwt:Audience"] }; });\n')
    _w(b, "Data/Data.csproj", '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>')
    _w(b, "Data/ShopContext.cs", "namespace Shop.Data;\npublic class ShopContext : DbContext {\n"
       "  public ShopContext(DbContextOptions<ShopContext> o) : base(o) {}\n}\n")
    _w(b, "Api/appsettings.json", json.dumps({"ConnectionStrings": {"Main": "Server=prod.db;Password=REALPASS123"},
                                               "Jwt": {"Key": "real-signing-secret-xyz", "Issuer": "https://auth.shop.com"},
                                               "Stripe": {"SecretKey": "sk_live_abcdef123"},
                                               "AiService": {"BaseUrl": "https://ai.shop.com"},
                                               "Logging": {"LogLevel": {"Default": "Information"}}}))
    f = str(tmp_path / "web")
    _w(f, "package.json", json.dumps({"dependencies": {"@angular/core": "17.0.0"}}))
    _w(f, "angular.json", json.dumps({"projects": {"web": {"architect": {"build": {"configurations": {"production": {}, "development": {}}}}}}}))
    _w(f, "src/environments/environment.ts", "export const environment = { API: 'https://api.shop.com' };\n")
    _w(f, "src/app/app.routes.ts", "export const routes: Routes = [{ path: 'products/:id' }, { path: 'p/:slug' }];\n")
    _w(f, "src/app/auth.service.ts", "localStorage.setItem('_s', JSON.stringify({ tk: res.token }));\n")
    return {"api": b, "web": f}


def test_discover_dotnet_sqlserver_angular_recipe(tmp_path):
    r = discover.discover(_dotnet_angular(tmp_path))
    assert r["runnable"], r["reason"]
    assert r["back"]["repo"] == "api" and r["db"]["engine"] == "sqlserver"
    assert r["db"]["conn_key"] == "Main" and r["db"]["context"]["class"] == "ShopContext"
    assert r["back"]["auth"]["secret_key"] == "Jwt:Key" and r["back"]["auth"]["issuer_key"] == "Jwt:Issuer"
    assert r["front"]["repo"] == "web" and r["front"]["token_storage"] == {"kind": "localStorage", "key": "_s", "wrap": "tk"}
    assert "p/:slug" in r["front"]["routes"]
    assert r["fingerprint"] and r["resources"]["db_mb"] == 2048


def test_discover_next_prisma_and_unsupported(tmp_path):
    n = str(tmp_path / "next")
    _w(n, "package.json", json.dumps({"dependencies": {"next": "14", "@prisma/client": "5"}}))
    _w(n, "prisma/schema.prisma", 'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n')
    r = discover.discover({"next": n})
    assert r["runnable"] and r["db"]["engine"] == "postgres" and r["db"]["orm"] == "prisma"
    m = str(tmp_path / "m")
    _w(m, "package.json", json.dumps({"dependencies": {"express": "4", "mysql2": "3"}}))
    _w(m, "server.js", "require('express')().listen(3000)\n")
    r2 = discover.discover({"m": m})
    assert not r2["runnable"] and r2["reason"]


def test_scrub_never_keeps_a_secret_and_kills_outbound():
    orig = {"ConnectionStrings": {"Main": "Server=prod;Password=REALPASS123"},
            "Jwt": {"Key": "real-signing-secret-xyz", "Issuer": "https://auth.shop.com"},
            "Stripe": {"SecretKey": "sk_live_abcdef123", "Currency": "usd"},
            "AiService": {"BaseUrl": "https://ai.shop.com"}, "Features": {"Enabled": True, "MaxItems": 5}}
    s = scrub.scrub_settings(orig, conn="Server=127.0.0.1", secret_key="Jwt:Key", secret="LOCAL",
                             issuer_key="Jwt:Issuer", overrides={"AiService:BaseUrl": "http://127.0.0.1:47002"})
    assert s["ConnectionStrings"]["Main"] == "Server=127.0.0.1" and s["Jwt"]["Key"] == "LOCAL"
    assert s["Jwt"]["Issuer"] == scrub.LOCAL_ISS and s["Stripe"]["SecretKey"] == "dummy"
    assert s["AiService"]["BaseUrl"] == "http://127.0.0.1:47002" and s["Features"] == {"Enabled": True, "MaxItems": 5}
    assert scrub.leaked(orig, s) == []
    env = scrub.dotnet_env(conn_key="Main", conn="X", secret_key="Jwt:Key", secret="LOCAL", port=47000)
    assert env["HTTPS_PROXY"] == scrub.DEAD and env["NO_PROXY"].startswith("127.0.0.1") and env["Jwt__Key"] == "LOCAL"
    # a date / time setting (Acme AiQuota:DisableUntil) is not a secret: kept, and no false "leak" stop
    d = {"AiQuota": {"DisableUntil": "2026-01-31", "At": "2026-01-31T10:00:00Z", "Daily": "10:30"},
         "Api": {"Token": "2026-01-31-real-token"}}
    sd = scrub.scrub_settings(d, conn="X")
    assert sd["AiQuota"] == d["AiQuota"] and sd["Api"]["Token"] == "dummy" and scrub.leaked(d, sd) == []


def _schema():
    cols = []
    for t, cs in {"Academies": [("Id", "int", "NO", 1), ("Name", "nvarchar", "NO", 0), ("IsActive", "bit", "NO", 0)],
                  "Users": [("Id", "int", "NO", 1), ("Email", "nvarchar", "NO", 0)],
                  "AcademyUsers": [("Id", "int", "NO", 1), ("AcademyId", "int", "NO", 0), ("UserId", "int", "NO", 0)],
                  "Courses": [("Id", "int", "NO", 1), ("AcademyId", "int", "NO", 0), ("Title", "nvarchar", "NO", 0)],
                  "CoursePlans": [("Id", "int", "NO", 1), ("CourseId", "int", "NO", 0), ("Price", "decimal", "NO", 0)],
                  "Websites": [("Id", "int", "NO", 1), ("AcademyId", "int", "NO", 0), ("Domain", "nvarchar", "NO", 0)]}.items():
        for c, ty, n, i in cs:
            cols.append({"t": t, "c": c, "ty": ty, "n": n, "d": 0, "i": i, "comp": 0})
    pks = {t: ["Id"] for t in {c["t"] for c in cols}}
    return cols, pks, []


def test_seed_is_synthetic_and_domain_shaped():
    cols, pks, fks = _schema()
    p = seed.plan("sqlserver", cols, pks, fks)
    roles = p["roles"]
    assert roles["tenant"] == "Academies" and roles["user"] == "Users" and roles["membership"] == "AcademyUsers"
    assert roles["products"][0]["table"] == "Courses" and roles["products"][0]["price"]["table"] == "CoursePlans"
    sql = "\n".join(p["statements"])
    assert "owner@squad.local" in sql and "localhost" in sql and "199" in sql
    assert [x["id"] for x in p["seed"]["products"]] == [501, 502]
    assert seed.claims_for(["academy_id", "user_id", "email"], p["seed"], roles["tenant_core"]) == \
        {"academy_id": "7", "user_id": "11", "email": "owner@squad.local"}


def test_seed_never_picks_a_cart_line_as_price_and_never_forces_an_identity():
    cols, pks, fks = _schema()
    # a cart line table with a price + courseId and an identity Id (Acme ACA_CAR_Items) sorts first
    for c, ty, i in ((("Id", "int", 1)), ("CartId", "int", 0), ("CourseId", "int", 0), ("Price", "decimal", 0)):
        cols.append({"t": "CartItems", "c": c, "ty": ty, "n": "NO", "d": 0, "i": i, "comp": 0})
    pks["CartItems"] = ["Id"]
    p = seed.plan("sqlserver", cols, pks, fks)
    assert p["roles"]["products"][0]["price"]["table"] == "CoursePlans"
    price_rows = [s for s in p["statements"] if "INSERT INTO [CoursePlans]" in s]
    assert price_rows and all("[Id]" not in s.split("VALUES")[0] and "IDENTITY_INSERT" not in s for s in price_rows)


def test_guard_session_storage_is_discovered_and_filled(tmp_path):
    g = tmp_path / "src" / "app" / "core" / "auth"
    g.mkdir(parents=True)
    (g / "auth.guard.ts").write_text(
        "canActivate() { const userStr = localStorage.getItem('_ac'); const tokenStr = localStorage.getItem('_sv');\n"
        " const user = userStr ? JSON.parse(userStr) : null; const token = tokenStr ? JSON.parse(tokenStr) : null;\n"
        " if (user && user.user_id && token && token.tk) { if (user.role == 'Owner' || user.role == 'Admin') return true; } }")
    items = discover.session_storage(str(tmp_path), "_sv")
    assert items == [{"kind": "localStorage", "key": "_ac", "props": ["user_id", "role"], "roles": ["Owner", "Admin"]}]
    vals = discover.session_values(items, {"user_id": "11", "academy_id": "7"})
    assert vals == [{"kind": "localStorage", "key": "_ac", "value": '{"user_id": "11", "role": "Owner"}'}]


def test_unchecked_ui_never_blames_the_product():
    http, _browser, calls = _fake(offer_control=False)
    rows = walk.run(SPEC, walk.Ctx(api_url="http://x", http=http, seed={"product_ids": [501, 502]},
                                   browser=lambda req: {"error": "the owner page redirected to /account/login"}
                                   if req["op"] == "controls" else {"reached": True, "goal_hit": "checkout", "log": []}))
    assert all(r["ok"] for r in rows if r["journey"] == "owner")
    assert all("UI not checked" in r["steps"][0]["detail"] and not r["ui_missing"] for r in rows if r["journey"] == "owner")


def test_private_key_becomes_a_throwaway_key():
    real = "-----BEGIN PRIVATE KEY-----\nREALKEYMATERIAL\n-----END PRIVATE KEY-----\n"
    pem = scrub.throwaway_pem()
    assert pem.startswith("-----BEGIN PRIVATE KEY-----") and "REALKEYMATERIAL" not in pem
    s = scrub.scrub_settings({"Firebase": {"PrivateKey": real, "ClientEmail": "x@y.iam.gserviceaccount.com"}},
                             conn="X", pem=pem)
    assert s["Firebase"]["PrivateKey"] == pem and s["Firebase"]["ClientEmail"] == "dummy"
    assert scrub.scrub_settings({"K": real}, conn="X")["K"] == "dummy"   # no key given → still never the real one


# ── walk ─────────────────────────────────────────────────────────────────────
SPEC = {"journeys": [
    {"id": "owner", "actor": "owner", "title": "create + publish",
     "for_each": {"from": "GET /v1/templates", "items": "$", "key": "key", "label": "name"},
     "steps": [
         {"kind": "api", "id": "create", "method": "POST", "path": "/v1/funnels/from-template",
          "body": {"templateKey": "{t.key}", "productId": "{seed.product_ids.0}", "offerProductId": "{seed.product_ids.1}"},
          "ui": {"page": "/funnels/templates/{t.key}", "fields": {"productId": ["المنتج"], "offerProductId": ["منتج العرض"]}},
          "save": {"fid": "$"}},
         {"kind": "poll", "id": "build", "path": "/v1/funnels/{fid}/status", "until": {"$.status": ["Done", "Failed"]},
          "expect": {"$.status": ["Done"]}, "timeout_s": 5},
         {"kind": "api", "id": "publish", "method": "PATCH", "path": "/v1/funnels/{fid}/publish", "rules": "$.errors",
          "save": {"slug": "$.slug"}}]},
    {"id": "visitor", "actor": "visitor", "title": "walk to checkout", "after": "owner",
     "steps": [{"kind": "walk", "id": "walk", "start": "/f/{slug}", "goal": ["checkout"]}]}]}


def _fake(offer_control: bool, upsell_tpl=("upsell",)):
    calls = []

    def http(m, p, b=None, auth=True):
        calls.append((m, p, b))
        if p == "/v1/templates":
            return 200, [{"key": "plain", "name": "Plain"}, {"key": "upsell", "name": "With upsell"}]
        if p.endswith("from-template"):
            return 200, 100 + len(calls)
        if p.endswith("/status"):
            return 200, {"status": "Done"}
        if p.endswith("/publish"):
            fid = int(p.split("/")[3])
            tpl = next(c[2]["templateKey"] for c in calls if c[1].endswith("from-template") and c[2] and 100 + calls.index(c) + 1 == fid)
            if tpl in upsell_tpl and not any(c[2] and c[2].get("offerProductId") for c in calls if c[1].endswith("from-template") and c[2]["templateKey"] == tpl):
                return 422, {"errors": [{"rule": "step_price_unresolvable", "field": "offerProductId", "message": "Upsell has no product"}]}
            return 200, {"slug": f"s{fid}"}
        return 404, None

    def browser(req):
        if req["op"] == "controls":
            return {"found": {"productId": {"ok": True, "how": "label"}, "offerProductId": {"ok": offer_control, "how": "x"}}}
        return {"reached": True, "goal_hit": "checkout", "log": ["#0 click «Buy»", "#1 checkout reached"]}
    return http, browser, calls


def test_walk_ui_settable_rule_fails_with_exact_reason():
    http, browser, calls = _fake(offer_control=False)
    rows = walk.run(SPEC, walk.Ctx(api_url="http://x", http=http, browser=browser, seed={"product_ids": [501, 502]},
                                   sleep=lambda s: None))
    by = {(r["journey"], r["key"]): r for r in rows}
    assert by[("owner", "plain")]["ok"] and by[("visitor", "plain")]["ok"]
    bad = by[("owner", "upsell")]
    assert not bad["ok"] and bad["failed_step"] == "publish" and bad["needs_ui"] == ["offerProductId"]
    assert "needs a direct DB/API write the UI can't do: offerProductId" in bad["reason"]
    assert not any(c[2] and "offerProductId" in c[2] for c in calls if c[1].endswith("from-template"))   # never sent
    v = by[("visitor", "upsell")]
    assert not v["ok"] and "owner journey failed at publish" in v["reason"]


def test_walk_all_green_when_the_ui_offers_the_field():
    http, browser, _ = _fake(offer_control=True)
    rows = walk.run(SPEC, walk.Ctx(api_url="http://x", http=http, browser=browser, seed={"product_ids": [501, 502]},
                                   sleep=lambda s: None))
    assert all(r["ok"] for r in rows) and len(rows) == 4
    s = verdict.summarize(rows)
    assert s == {"status": "passed", "items": 2, "passed": 2, "failed": []}


def test_walk_list_failure_and_poll_timeout():
    rows = walk.run(SPEC, walk.Ctx(api_url="http://x", http=lambda *a, **k: (500, "boom"), browser=None))
    assert rows[0]["failed_step"] == "for_each" and "HTTP 500" in rows[0]["reason"]
    t = [0.0]

    def clock():
        t[0] += 3
        return t[0]
    r = walk.run_step({"kind": "poll", "id": "p", "path": "/x", "until": {"$.s": ["Done"]}, "timeout_s": 5}, {},
                      walk.Ctx(api_url="http://x", http=lambda *a, **k: (200, {"s": "Running"}), sleep=lambda s: None,
                               clock=clock), {"ui_missing": []})
    assert not r["ok"] and "did not finish" in r["detail"]


def test_rule_errors_shapes():
    assert walk.rule_errors({"errors": {"WebinarStartsAt": ["required"]}})[0]["field"] == "WebinarStartsAt"
    e = walk.rule_errors({"errors": [{"rule": "missing_next_action", "stepName": "Bridge", "message": "no way"}]})
    assert e[0]["rule"] == "missing_next_action" and e[0]["step"] == "Bridge"
    assert walk.unsettable([{"field": "", "rule": "webinar_starts_at_required", "message": ""}],
                           {"webinarStartsAt": ["موعد"]}, {"webinarStartsAt": False}) == ["webinarStartsAt"]


# ── verdict ──────────────────────────────────────────────────────────────────
def test_verdict_table_section_card():
    http, browser, _ = _fake(offer_control=False)
    rows = walk.run(SPEC, walk.Ctx(api_url="http://x", http=http, browser=browser, seed={"product_ids": [1, 2]},
                                   sleep=lambda s: None))
    rec = {"status": "failed", "rows": rows}
    t = verdict.table(rows)
    assert "| Plain | ✅ | ✅ checkout |" in t and "❌" in t
    sec = verdict.section(rec)
    assert sec.startswith(verdict.SECTION_START) and "1/2 ✅" in sec and "offerProductId" in sec
    body = verdict.with_section("PR body", sec)
    assert verdict.with_section(body, verdict.section({"status": "passed", "rows": rows[:1]})).count(verdict.SECTION_START) == 1
    assert verdict.with_section(body, "").strip() == "PR body"
    assert verdict.card_line(rec).startswith("🧭 User journeys: 1/2 ✅ — first ❌ With upsell")
    assert "offerProductId" in verdict.blocker_detail(rec)
    nr = {"status": "not_run", "reason": "not enough memory"}
    assert verdict.card_line(nr) == "🧭 Journey not run: not enough memory"
    assert "لم تُجرَّب رحلة المستخدم" in verdict.card_line(nr, "ar")   # r7: MSA
    assert "Journey not run:" in verdict.section(nr) and "running" not in verdict.card_line(nr)


# ── capacity / honest not-run ────────────────────────────────────────────────
def test_capacity_reason_with_the_prod_host_numbers():
    res = {"db_mb": 2048, "back_mb": 1536, "front_build_mb": 4096, "browser_mb": 512}
    assert run.need_mb(res) == 4352
    why = run.capacity_reason(res, available_mb=4486, cgroup_free_mb=None, reserve=2048)
    assert why.startswith("not enough memory on the build sandbox host: 4486 MB free") and "2048 MB kept free" in why
    assert run.capacity_reason(res, available_mb=16000, cgroup_free_mb=None, reserve=2048) == ""
    assert "memory cap" in run.capacity_reason(res, available_mb=16000, cgroup_free_mb=1000, reserve=0)
    assert run.parse_mem("MemAvailable:    4593664 kB\nCG_MAX=max\nCG_CUR=12") == (4486, None)
    assert run.parse_mem("MemAvailable: 1024000 kB\nCG_MAX=5368709120\nCG_CUR=1073741824") == (1000, 4096)


def test_execute_not_runnable_and_no_capacity(tmp_path):
    m = tmp_path / "m"
    _w(str(m), "package.json", json.dumps({"dependencies": {"express": "4", "mysql2": "3"}}))
    rec = asyncio.run(run.execute(str(tmp_path), {"m": "m"}, goals=["x"], request_text="x"))
    assert rec["status"] == "not_run" and "can't be started automatically yet" in rec["reason"]
    repos = _dotnet_angular(tmp_path)

    class R:
        host = "127.0.0.1"

        async def mem(self):
            return 3000, None
    rec = asyncio.run(run.execute(str(tmp_path), {k: os.path.basename(v) for k, v in repos.items()},
                                  goals=["x"], request_text="x", runner=R()))
    assert rec["status"] == "not_run" and rec["reason"].startswith("not enough memory") and rec["capacity"]["available_mb"] == 3000


def test_token_value_and_goals():
    assert run.token_value("T", {"kind": "localStorage", "key": "_s", "wrap": "tk"}) == \
        {"kind": "localStorage", "key": "_s", "value": '{"tk": "T"}'}
    assert run.token_value("T", None) is None
    assert run.goals_of({"acceptance_criteria": [{"text": "a"}, "b"]}) == ["a", "b"]


def test_spec_validate_and_derive_keep_only_real_routes():
    routes = [{"method": "GET", "path": "/v1/templates"}, {"method": "POST", "path": "/v1/funnels/from-template"},
              {"method": "GET", "path": "/v1/funnels/{id}/status"}, {"method": "PATCH", "path": "/v1/funnels/{id}/publish"}]
    assert spec.validate(SPEC, routes=routes, front_routes=["funnels/templates/:key", "f/:slug"]) == []
    bad = {"journeys": [{"id": "x", "actor": "owner", "steps": [{"kind": "api", "id": "a", "method": "POST", "path": "/v1/nope"}]}]}
    assert "not a route of the back" in spec.validate(bad, routes=routes)[0]
    answers = [bad, {"journeys": SPEC["journeys"] + bad["journeys"]}]
    out = spec.derive(["publish funnels"], "templates", {"front": {"routes": ["funnels/templates/:key", "f/:slug"]}}, routes,
                      llm=lambda s, u: answers.pop(0))
    assert [j["id"] for j in out["journeys"]] == ["owner", "visitor"] and out["problems"]
