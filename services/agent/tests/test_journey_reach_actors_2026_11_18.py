"""sq-journey-reach-actors (2026-11-18, owner approved 2026-11-17 / 2026-11-18): the journey check
  1. REACHES other services of the stack: their own server-rendered pages (Razor / MVC / static /
     Express / Next / Flask, from code), their API (a step with "app"), and the front's config keys
     that point at a service go to the local front's same-origin /__sq/<service>/ proxy; the visual
     check screenshots changed service pages on the service's own URL;
  2. seeds a MEMBER / end-user (student / trainee / customer …, role from the code) next to the owner;
     a journey picks the actor the request implies (owner | member | visitor) and the member gets a
     locally minted session like the owner.
Synthetic multi-service stacks; no per-tenant code.
"""
import asyncio
import http.server
import json
import os
import socket
import threading
import urllib.request

from v2.journey import actors, reach, run, seed, spec, stackplan, walk
from v2.journey import stack_journey as sj
from v2.journey import visual as vis


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


# ── 2. actors from code ──────────────────────────────────────────────────────
def test_member_and_owner_roles_from_a_csharp_enum_typed_on_the_membership(tmp_path):
    d = str(tmp_path / "api")
    _w(d, "Data/Models/Academy.cs", '''
    public enum Status { Active = 1, Owner = 2, Member = 3 }            // not a role enum, not typed
    public enum AcademyRoles
    {
        Owner = 1,
        Trainer = 2,
        Trainee = 3,
        Admin = 6,
        Suspended = 7
    }
    public class ACA_USR_ACA { public int? academyId { get; set; } public int? userId { get; set; }
        public AcademyRoles role { get; set; } }
    ''')
    got = actors.from_code(d)
    assert got["enum"] == "AcademyRoles" and got["owner"] == {"name": "Owner", "value": 1}
    assert got["member"] == {"name": "Trainee", "value": 3} and got["string_values"] is False


def test_member_roles_from_ts_python_prisma_and_authorization_checks(tmp_path):
    t = str(tmp_path / "ts")
    _w(t, "src/roles.ts", "export enum UserRole { Admin = 'admin', Customer = 'customer', Guest = 'guest' }\n"
                          "interface U { role: UserRole }\n")
    got = actors.from_code(t)
    assert got["member"] == {"name": "Customer", "value": "customer"} and got["string_values"]
    p = str(tmp_path / "py")
    _w(p, "app/models.py", "class Role(IntEnum):\n    OWNER = 1\n    STUDENT = 2\n\nclass X:\n    pass\n")
    assert actors.from_code(p)["member"] == {"name": "STUDENT", "value": 2}
    pr = str(tmp_path / "prisma")
    _w(pr, "prisma/schema.prisma", "enum MemberRole {\n  OWNER\n  SUBSCRIBER\n}\nmodel M { role MemberRole }\n")
    assert actors.from_code(pr)["member"]["name"] == "SUBSCRIBER"
    a = str(tmp_path / "auth")
    _w(a, "Controllers/C.cs", '[Authorize(Roles = "Admin")] class A {} [Authorize(Roles = "Student")] class B {}')
    got = actors.from_code(a)
    assert got["member"]["name"] == "Student" and got["owner"]["name"] == "Admin" and got["source"] == "authorization checks"
    n = str(tmp_path / "none")
    _w(n, "x.cs", "public enum Color { Red, Green }")
    assert actors.from_code(n) == {}


# ── 2. the seed: a member next to the owner ─────────────────────────────────
def _schema(role_type="int"):
    cols = []

    def t(name, *cs):
        for c, ty, n, i in cs:
            cols.append({"t": name, "c": c, "ty": ty, "n": n, "d": 0, "i": i, "comp": 0})
    t("ACA_DEF_Academies", ("Id", "int", "NO", 1), ("name", "nvarchar", "NO", 0))
    t("Users", ("Id", "int", "NO", 1), ("email", "nvarchar", "NO", 0), ("fullName", "nvarchar", "YES", 0))
    t("ACA_USR_ACA", ("Id", "int", "NO", 1), ("academyId", "int", "YES", 0), ("userId", "int", "YES", 0),
      ("role", role_type, "NO", 0))
    t("ACA_TRN_Trainees", ("Id", "int", "NO", 1), ("academyId", "int", "NO", 0), ("userId", "int", "NO", 0),
      ("joinedAt", "datetime2", "NO", 0))
    t("ACA_CRS_Courses", ("Id", "int", "NO", 1), ("academyId", "int", "NO", 0), ("title", "nvarchar", "NO", 0),
      ("price", "decimal", "NO", 0))
    pks = {"ACA_DEF_Academies": ["Id"], "Users": ["Id"], "ACA_USR_ACA": ["Id"], "ACA_TRN_Trainees": ["Id"],
           "ACA_CRS_Courses": ["Id"]}
    return cols, pks, []


def test_seed_adds_a_member_with_the_codes_member_role_and_keeps_the_owner():
    cols, pks, fks = _schema()
    roles = seed.detect_roles(cols, pks, fks)
    assert roles["membership"] == "ACA_USR_ACA" and roles["role_col"] == "role" and roles["role_table"] == "ACA_USR_ACA"
    assert [m["table"] for m in roles["member_tables"]] == ["ACA_TRN_Trainees"]
    acts = {"owner": {"name": "Owner", "value": 1}, "member": {"name": "Trainee", "value": 3}}
    p = seed.plan("sqlserver", cols, pks, fks, actors=acts)
    sql = "\n".join(p["statements"])
    assert "N'member@squad.local'" in sql and "N'owner@squad.local'" in sql
    mem = [s for s in p["statements"] if s.startswith("SET IDENTITY_INSERT") is False and "INSERT INTO [ACA_USR_ACA]" in s]
    assert len(mem) == 2
    assert "VALUES (7, 11, 1)" in mem[0] and "VALUES (7, 12, 3)" in mem[1]          # owner = Owner(1), member = Trainee(3)
    assert any("INSERT INTO [ACA_TRN_Trainees]" in s and ", 12" in s for s in p["statements"])
    assert p["seed"]["member"]["user_id"] == seed.MEMBER_ID and p["seed"]["member"]["role"] == "Trainee"
    assert p["seed"]["member_user_id"] == 12 and p["seed"]["member"]["tables"] == ["ACA_TRN_Trainees"]
    old = seed.plan("sqlserver", cols, pks, fks)                       # flag off (actors None): exactly as before
    assert "member@squad.local" not in "\n".join(old["statements"]) and "member" not in old["seed"]
    s2 = seed.plan("sqlserver", *_schema("nvarchar"), actors=acts)    # a text role column gets the NAME
    assert any("N'Trainee'" in s for s in s2["statements"] if "ACA_USR_ACA" in s)


def test_member_claims_and_a_member_session_like_the_owner():
    sd = {"tenant_id": 7, "user_id": 11, "member": {"user_id": 12, "role": "Trainee", "name": "Squad Member"}}
    names = ["userId", "academyId", "email", "role"]
    own = seed.claims_for(names, sd, "academy")
    mem = seed.claims_for(names, sd, "academy", actor="member")
    assert own == {"userId": "11", "academyId": "7", "email": "owner@squad.local"}
    assert mem == {"userId": "12", "academyId": "7", "email": "member@squad.local", "role": "Trainee"}
    ready = {"seed": {**sd, "products": []}, "roles": {"tenant_core": "academy"}}
    meta = {"secret": "s" * 64, "auth": {"claims": names}, "api_url": "http://h:1", "front_url": "http://h:1",
            "token_storage": {"kind": "localStorage", "key": "token"}, "session_storage": [],
            "services": {"sso": "http://h:3"}}
    ctx, summary = run.ctx_for(ready, meta, None)
    mtok = ctx.actors["member"]["token"]
    body = json.loads(__import__("base64").urlsafe_b64decode(mtok.split(".")[1] + "=="))
    assert body["userId"] == "12" and body["role"] == "Trainee" and mtok != ctx.token
    assert ctx.actors["member"]["storage"][0] == {"kind": "localStorage", "key": "token", "value": mtok}
    assert summary["member_user_id"] == 12 and ctx.services == {"sso": "http://h:3"}


# ── 1. pages a service renders itself ───────────────────────────────────────
def test_service_pages_from_razor_mvc_static_express_next_flask(tmp_path):
    d = str(tmp_path / "sso")
    _w(d, "Pages/Account/Login.cshtml", "@page\n@model LoginModel\n<form></form>")
    _w(d, "Pages/Index.cshtml", "@page\n<h1>hi</h1>")
    _w(d, "Pages/Account/Reset.cshtml", '@page "{token}"\n<form></form>')
    _w(d, "Pages/Shared/_Layout.cshtml", "<html></html>")
    _w(d, "Pages/_ViewImports.cshtml", "@using X")
    _w(d, "Controllers/AccountController.cs", '''
    [Route("account")]
    public class AccountController : Controller {
        [HttpGet("loginv2")] public IActionResult LoginV2() { return View(); }
        [HttpPost("loginv2")] public IActionResult LoginV2Post(Dto d) { return View(); }
        public async Task<IActionResult> Profile() { return View("Profile"); }
    }
    public class HomeController : Controller { public IActionResult Index() { return View(); } }
    [Route("api/[controller]")] public class UsersController : ControllerBase {
        [HttpGet] public IActionResult Get() { return Ok(); } }
    ''')
    _w(d, "wwwroot/oauth/login.html", "<html></html>")
    _w(d, "wwwroot/emails/welcome.html", "<html></html>")
    paths = {p["path"]: p for p in reach.service_pages(d)}
    assert {"/account/login", "/", "/account/reset/{token}", "/account/loginv2", "/account/profile",
            "/oauth/login.html"} <= set(paths)
    assert not any("email" in p or "_layout" in p.lower() or "api/" in p for p in paths)
    assert paths["/account/loginv2"]["kind"] == "mvc" and paths["/account/login"]["kind"] == "razor"
    e = str(tmp_path / "node")
    _w(e, "server.js", "app.get('/portal', (req, res) => { res.render('portal'); });\n"
                       "app.get('/api/x', (req, res) => res.json({}));\n")
    _w(e, "package.json", '{"name": "x"}')
    assert [p["path"] for p in reach.service_pages(e)] == ["/portal"]
    n = str(tmp_path / "next")
    _w(n, "package.json", '{"dependencies": {"next": "14"}}')
    _w(n, "pages/account/login.tsx", "export default function L() {}")
    _w(n, "pages/api/hello.ts", "export default function h() {}")
    _w(n, "app/(auth)/signup/page.tsx", "export default function S() {}")
    assert {p["path"] for p in reach.service_pages(n)} == {"/account/login", "/signup"}
    f = str(tmp_path / "flask")
    _w(f, "app.py", "@app.route('/admin/login')\ndef login():\n    return render_template('login.html')\n")
    assert [p["path"] for p in reach.service_pages(f)] == ["/admin/login"]


def test_changed_service_pages_from_the_prs_files(tmp_path):
    d = str(tmp_path / "sso")
    _w(d, "Pages/Account/Login.cshtml", "@page\n<form></form>")
    _w(d, "Controllers/AccountController.cs", '[Route("account")] public class AccountController : Controller {\n'
       '  [HttpGet("loginv2")] public IActionResult LoginV2() { return View(); } }')
    pages = reach.service_pages(d)
    assert [p["path"] for p in reach.changed_pages(pages, ["Pages/Account/Login.cshtml"])] == ["/account/login"]
    assert [p["path"] for p in reach.changed_pages(pages, ["Views/Account/LoginV2.cshtml"])] == ["/account/loginv2"]
    assert reach.changed_pages(pages, ["Services/Mailer.cs"]) == []
    assert len(reach.changed_pages(pages, ["wwwroot/css/site.css"])) == 2           # a shared stylesheet: its pages


# ── 1. the front's keys that point at a service ─────────────────────────────
def _multi_stack(tmp_path):
    """A synthetic stack: dotnet back + SSO service + billing service + Angular front."""
    b = str(tmp_path / "back")
    _w(b, "Api/Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(b, "Api/Program.cs", "var b = WebApplication.CreateBuilder(args);\n")
    _w(b, "Api/appsettings.json", json.dumps({"AppSettings": {"Secret": "x" * 40}}))
    _w(b, "Api/Controllers/CoursesController.cs", '[ApiController][Route("v1/courses")] public class CoursesController : ControllerBase {\n'
       '  [HttpGet] public IActionResult All() => Ok(); }')
    _w(b, "Api/Roles.cs", "public enum AcademyRoles { Owner = 1, Trainee = 3 }\n"
                          "public class M { public AcademyRoles role { get; set; } }")
    s = str(tmp_path / "sso")
    _w(s, "SSO.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(s, "Program.cs", "var b = WebApplication.CreateBuilder(args);\n")
    _w(s, "Controllers/AuthenticationController.cs", '[ApiController][Route("account")]\n'
       'public class AuthenticationController : ControllerBase {\n'
       '  [HttpPost("loginv2")] public IActionResult LoginV2() => Ok();\n'
       '  [HttpPost("refresh-token/{academyId}")] public IActionResult R(int academyId) => Ok();\n'
       '  [HttpGet("/")] public IActionResult Root() => Ok(); }')
    _w(s, "Pages/Account/Login.cshtml", "@page\n<form><input name=email></form>")
    p = str(tmp_path / "billing")
    _w(p, "Billing.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(p, "Controllers/PayController.cs", '[ApiController][Route("pay")] public class PayController : ControllerBase {\n'
       '  [HttpPost("checkout")] public IActionResult C() => Ok(); }')
    f = str(tmp_path / "front")
    _w(f, "src/environments/environment.ts", "export const environment = {\n  API: 'https://v1.example.com',\n"
       "  authServer: 'https://auth.example.com',\n  ssoServer: 'https://sso.example.com',\n"
       "  paymentUrl: 'https://payment.example.com/',\n  deployDomain: 'https://{0}.example.com',\n  defaultImage: 'https://cdn.example.com/x.png'\n};\n")
    _w(f, "src/app/auth.service.ts", "login(m) { return this.http.post(this.authServer + '/account/loginv2', m); }\n"
       "refresh(a) { return this.http.post(\x60${this.authServer}/account/refresh-token/${a}\x60, {}); }\n")
    _w(f, "src/app/pay.service.ts", "go() { return this.http.post(environment.paymentUrl + '/pay/checkout', {}); }\n"
       "home() { location.href = this.deployDomain + '/'; }\n")
    recipe = {"back": {"repo": "back", "framework": "dotnet", "project": "Api/Api.csproj",
                       "auth": {"secret_key": "AppSettings:Secret", "claims": ["userId", "academyId", "role"]}},
              "db": {"engine": "sqlserver", "image": "mcr.microsoft.com/mssql/server:2022-latest",
                     "context": {"project": "Api/Api.csproj", "class": "C", "namespace": "N"}},
              "front": {"repo": "front", "framework": "angular", "api_keys": {"src/environments/environment.ts": ["API"]},
                        "routes": ["account/login", "home"]},
              "repos": {"back": {"kind": "back", "framework": "dotnet"},
                        "sso": {"kind": "back", "framework": "dotnet", "project": "SSO.csproj"},
                        "billing": {"kind": "back", "framework": "dotnet", "project": "Billing.csproj"},
                        "front": {"kind": "front", "framework": "angular"}},
              "resources": {}}
    repos = {"back": "back", "sso": "sso", "billing": "billing", "front": "front"}
    return recipe, repos


def test_front_keys_that_point_at_a_service_are_found_from_the_calls_and_names(tmp_path):
    recipe, repos = _multi_stack(tmp_path)
    abs_repos = {n: str(tmp_path / d) for n, d in repos.items()}
    facts = run.service_facts([{"repo": "sso"}, {"repo": "billing"}], abs_repos)
    assert any(r["path"].strip("/").lower() == "account/loginv2" for r in facts["sso"]["routes"])
    assert facts["sso"]["pages"] == ["/account/login"]
    got = {w["key"]: w for w in reach.front_service_keys(abs_repos["front"],
                                                        [{"repo": n, **facts[n]} for n in ("sso", "billing")],
                                                        skip_keys={"API"})}
    assert got["authServer"]["service"] == "sso" and "call" in got["authServer"]["why"]
    assert got["paymentUrl"]["service"] == "billing"
    assert got["ssoServer"]["service"] == "sso" and got["ssoServer"]["why"] == "the key names the service"
    assert "API" not in got and "defaultImage" not in got
    assert "deployDomain" not in got           # only "/" matched (a root / catch-all route is never evidence)


def test_plan_wires_services_into_the_front_and_opens_their_own_urls(tmp_path):
    recipe, repos = _multi_stack(tmp_path)
    abs_repos = {n: str(tmp_path / d) for n, d in repos.items()}
    services = [{"repo": "sso", "project": "SSO.csproj"}, {"repo": "billing", "project": "Billing.csproj"}]
    facts = run.service_facts(services, abs_repos)
    for s in services:
        s.update(facts[s["repo"]])
    acts = actors.from_code(abs_repos["back"])
    built = stackplan.build(recipe, repos, str(tmp_path), run_id="r", services=services, host="builder",
                            base_port=47100, reach_services=True, actors=acts)
    plan = built["plan"]
    assert built["services"] == {"sso": "http://builder:47102", "billing": "http://builder:47103"}
    assert [s["env"]["ASPNETCORE_URLS"] for s in plan["services"]] == ["http://0.0.0.0:47102", "http://0.0.0.0:47103"]
    pt = {p["key"]: p["value"] for p in plan["front"]["patches"]}
    assert pt["authServer"] == "http://builder:47101/__sq/sso" and pt["paymentUrl"] == "http://builder:47101/__sq/billing"
    assert pt["API"] == "http://builder:47101"
    assert plan["front"]["service_proxy"] == {"/__sq/sso/": 47102, "/__sq/billing/": 47103}
    assert plan["seed_actors"]["member"] == {"name": "Trainee", "value": 3}
    off = stackplan.build(recipe, repos, str(tmp_path), run_id="r", services=services, host="builder", base_port=47100)
    assert off["services"] == {} and off["plan"]["front"]["service_proxy"] == {} and "seed_actors" not in off["plan"]
    assert off["plan"]["services"][0]["env"]["ASPNETCORE_URLS"] == "http://127.0.0.1:47102"
    # the visual check's base front keeps the /__sq/<service> part of each patched key
    vctx = {"base_dir": "front__base"}
    vis.plan_base_front(plan, vctx, built)
    bp = {p["key"]: p["value"] for p in plan["front"]["base"]["patches"]}
    assert bp["authServer"].endswith("/__sq/sso") and bp["API"] == vctx["base_url"]


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_front_proxy_forwards_the_service_prefix_to_that_service(tmp_path):
    seen = []

    def echo(name):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def _h(self):
                seen.append((name, self.command, self.path))
                b = json.dumps({"who": name, "path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            do_GET = do_POST = _h
        return H
    servers = []
    ports = {}
    for name in ("back", "sso"):
        ports[name] = _free_port()
        srv = sj.TServer(("127.0.0.1", ports[name]), echo(name))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
    _w(str(tmp_path / "dist"), "index.html", "<html>spa</html>")
    handler = type("P", (sj.Proxy,), {"root": str(tmp_path / "dist"), "prefixes": ("/v1/",), "back_port": ports["back"],
                                      "services": {"/__sq/sso/": ports["sso"]}})
    fp = _free_port()
    fsrv = sj.TServer(("127.0.0.1", fp), handler)
    threading.Thread(target=fsrv.serve_forever, daemon=True).start()
    try:
        def call(method, path):
            req = urllib.request.Request(f"http://127.0.0.1:{fp}{path}", data=b"{}" if method == "POST" else None,
                                         method=method)
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read().decode()
        assert json.loads(call("POST", "/__sq/sso/account/loginv2")) == {"who": "sso", "path": "/account/loginv2"}
        assert json.loads(call("GET", "/v1/courses"))["who"] == "back"
        assert "spa" in call("GET", "/account/login")                     # the front's own page stays the SPA
    finally:
        for s in servers + [fsrv]:
            s.shutdown()


# ── journeys: actor + app ────────────────────────────────────────────────────
def test_validate_accepts_member_and_service_steps_and_rejects_made_up_ones():
    svcs = {"sso": {"routes": [{"method": "POST", "path": "account/loginv2"}], "pages": ["/account/login"]}}
    good = {"journeys": [
        {"id": "m", "actor": "member", "steps": [{"id": "a", "kind": "api", "method": "GET", "path": "/v1/courses"}]},
        {"id": "v", "actor": "visitor", "steps": [
            {"id": "p", "kind": "ui", "app": "sso", "page": "/account/login", "fields": {"email": ["Email"]}},
            {"id": "c", "kind": "api", "app": "sso", "method": "POST", "path": "/account/loginv2", "auth": False,
             "body": {"loginName": "nobody@squad.local"}, "expect": {"status": [400, 404]}}]}]}
    routes = [{"method": "GET", "path": "v1/courses"}]
    assert spec.validate(good, routes=routes, front_routes=["home"], services=svcs) == []
    bad = {"journeys": [{"id": "x", "actor": "visitor", "steps": [
        {"id": "a", "kind": "api", "app": "sso", "method": "POST", "path": "/account/nope"},
        {"id": "b", "kind": "ui", "app": "sso", "page": "/admin", "fields": {}},
        {"id": "c", "kind": "api", "app": "ghost", "method": "GET", "path": "/x"}]}]}
    probs = spec.validate(bad, routes=routes, services=svcs)
    assert any("not a route of sso" in p for p in probs) and any("not a page sso serves itself" in p for p in probs)
    assert any("'ghost' is not a service" in p for p in probs)
    assert spec.validate(good, routes=routes, services=svcs, actors=("owner", "visitor"))  # member flag off


def test_derive_tells_the_model_about_services_changed_pages_and_the_member():
    seen = {}

    def llm(system, user):
        seen["system"], seen["user"] = system, json.loads(user.split("\n\nYour previous")[0])
        return {"journeys": [{"id": "m", "actor": "member", "title": "t", "steps": [
            {"id": "s", "kind": "api", "app": "sso", "method": "POST", "path": "/account/loginv2", "auth": False}]}]}
    svcs = {"sso": {"routes": [{"method": "POST", "path": "account/loginv2"}], "pages": ["/account/login"]}}
    out = spec.derive(["unregistered email shows a message"], "https://auth.x.com/account/loginv2", {"front": {"routes": []}},
                      [], llm=llm, services=svcs, changed_pages=["/account/login", "sso:/account/login"],
                      member={"user_id": 12, "role": "Trainee"})
    assert out["journeys"] and not out["problems"]
    u = seen["user"]
    assert u["services"]["sso"]["api_routes"] == [{"method": "POST", "path": "account/loginv2"}]
    assert u["changed_pages"] == ["/account/login", "sso:/account/login"] and u["member"]["role"] == "Trainee"
    assert "MEMBER" in seen["system"] and '"app"' in seen["system"]
    nom = spec.derive(["g"], "r", {"front": {"routes": []}}, [], llm=llm)       # no member: a member journey is invalid
    assert nom["journeys"] == [] and any("actor must be owner|visitor" in p for p in nom["problems"])


def test_walk_uses_the_actor_login_and_the_services_own_url():
    calls, shots = [], []

    def browser(req):
        shots.append(req)
        return {"found": {f: {"ok": True, "how": "input"} for f in req["fields"]}}
    ctx = walk.Ctx(api_url="http://front:1", token="OWNER", storage=[{"key": "t", "value": "OWNER"}], browser=browser,
                   services={"sso": "http://front:3"},
                   actors={"member": {"token": "MEMBER", "storage": [{"key": "t", "value": "MEMBER"}]}})
    orig = walk.http_call
    walk.http_call = lambda base, m, p, b=None, token="", timeout=120: (calls.append((base, m, p, token)) or (200, {"ok": 1}))
    try:
        doc = {"journeys": [
            {"id": "m", "actor": "member", "steps": [
                {"id": "a", "kind": "api", "method": "POST", "path": "/v1/users/suspend-my-account", "body": {}},
                {"id": "u", "kind": "ui", "page": "/account", "fields": {"x": ["X"]}}]},
            {"id": "v", "actor": "visitor", "steps": [
                {"id": "p", "kind": "ui", "app": "sso", "page": "/account/login", "fields": {"email": ["Email"]}},
                {"id": "c", "kind": "api", "app": "sso", "method": "POST", "path": "/account/loginv2", "body": {}}]},
            {"id": "o", "actor": "owner", "steps": [{"id": "g", "kind": "api", "method": "GET", "path": "/v1/me"}]}]}
        rows = walk.run(doc, ctx)
    finally:
        walk.http_call = orig
    assert all(r["ok"] for r in rows), rows
    assert calls[0] == ("http://front:1", "POST", "/v1/users/suspend-my-account", "MEMBER")
    assert calls[1] == ("http://front:3", "POST", "/account/loginv2", "")          # a visitor: no login
    assert calls[2] == ("http://front:1", "GET", "/v1/me", "OWNER")
    assert shots[0]["storage"] == [{"key": "t", "value": "MEMBER"}] and shots[0]["front_url"] == "http://front:1"
    assert shots[1]["front_url"] == "http://front:3" and shots[1]["storage"] == []
    assert "sso POST /account/loginv2" in rows[1]["steps"][1]["detail"]
    nom = walk.Ctx(api_url="http://h", token="T")
    r = walk.run({"journeys": [{"id": "m", "actor": "member", "steps": [
        {"id": "a", "kind": "api", "method": "GET", "path": "/x"}]}]}, nom)
    assert not r[0]["ok"] and "no member login" in r[0]["reason"]


def test_derive_on_codebuild_knows_the_member_before_the_stack_exists(tmp_path):
    seen = {}

    def llm(system, user):
        seen["u"] = json.loads(user)
        return {"journeys": []}
    reach_ctx = {"services": {"sso": {"routes": [], "pages": ["/account/login"]}}, "member": {"user_id": 12, "role": "Trainee"},
                 "changed_pages": ["sso:/account/login"]}
    asyncio.run(run._derive(None, goals=["g"], request_text="r", recipe={"front": {}}, routes=[], touched_paths=None,
                            seed_summary=None, llm=llm, abs_repos={}, reach=reach_ctx))
    assert seen["u"]["seed"]["member_user_id"] == 12 and seen["u"]["services"]["sso"]["pages"] == ["/account/login"]
    assert run.member_brief(None) is None and run.member_brief({})["role"].startswith("member (no role")



# ── found by the real-PR proof (r1 on 1bea808e) ──────────────────────────────
def test_derivation_sees_the_request_body_fields_the_server_reads(tmp_path):
    d = str(tmp_path / "sso")
    _w(d, "Controllers/AuthenticationController.cs", '''[ApiController][Route("account")]
public class AuthenticationController : ControllerBase {
    [AllowAnonymous]
    [HttpPost("loginv2")]
    [ProducesResponseType(typeof(ProblemDetails), 400)]
    public async Task<IActionResult> NewLogin([FromBody] UserDTO UserDTO) { return Ok(); }
    [HttpPost("ping")]
    public IActionResult Ping(CancellationToken ct) { return Ok(); }
    [HttpPut("profile")]
    public IActionResult Profile(ProfileCommand command) { return Ok(); }
}''')
    _w(d, "Dtos/UserDTO.cs", "public class UserDTO { public string loginName { get; set; } public int? academyId { get; set; }\n"
       " [JsonPropertyName(\"device\")] public string DeviceToken { get; set; } }\n"
       "public class ProfileCommand { public string FullName { get; set; } }")
    routes = [{"method": "POST", "path": "/Account/loginv2", "file": "Controllers/AuthenticationController.cs"},
              {"method": "POST", "path": "/Account/ping", "file": "Controllers/AuthenticationController.cs"},
              {"method": "PUT", "path": "/Account/profile", "file": "Controllers/AuthenticationController.cs"},
              {"method": "GET", "path": "/Account/me", "file": "Controllers/AuthenticationController.cs"}]
    got = run.body_fields(d, routes)
    assert got == {"POST /Account/loginv2": ["loginName", "academyId", "device"], "PUT /Account/profile": ["fullName"]}
    assert run.annotate_bodies(routes, d, "login account profile") == 2
    rel = spec.relevant_routes(routes, "login account", None)
    lg = next(r for r in rel if r["path"] == "/Account/loginv2")
    assert lg["method"] == "POST" and lg["body"] == ["loginName", "academyId", "device"] and lg["tenant_field"] == "academyId"
    assert all("file" not in r for r in rel)          # the model sees the fields, not our file paths
    assert "never invented ones" in spec.SYSTEM


def test_a_signed_in_actor_checks_a_login_page_as_a_guest():
    calls = []

    def browser(req):
        calls.append(req)
        if req["storage"]:
            return {"found": {}, "redirected": "http://h/", "error": "the owner page redirected to / (local login not accepted)"}
        return {"found": {"email": {"ok": True, "how": "input"}}}
    ctx = walk.Ctx(api_url="http://h", token="O", storage=[{"key": "t", "value": "O"}], browser=browser,
                   actors={"member": {"token": "M", "storage": [{"key": "t", "value": "M"}]}})
    out = walk.run_step({"id": "s", "kind": "ui", "page": "/account/login", "fields": {"email": ["Email"]}}, {}, ctx,
                        {"actor": "member", "ui_missing": []})
    assert out["ok"], out
    assert [c["storage"] for c in calls] == [[{"key": "t", "value": "M"}], []]



def test_the_routes_this_change_is_about_reach_the_derivation():
    back = [{"method": "POST", "path": "/v1/users/suspend-my-account", "file": "Api/Controllers/UsersController.cs"},
            {"method": "GET", "path": "/v1/courses", "file": "Api/Controllers/CoursesController.cs"}]
    svc = {"sso": {"routes": [{"method": "POST", "path": "/Account/loginv2", "file": "Controllers/AuthenticationController.cs"},
                              {"method": "POST", "path": "/Account/new-authenticate", "file": "Controllers/AuthenticationController.cs"},
                              {"method": "POST", "path": "/oauth/otp/request", "file": "Controllers/McpOAuthController.cs"}]}}
    changes = [{"repo": "Org/sso", "files": [{"path": "Controllers/AuthenticationController.cs", "status": "modified"}]},
               {"repo": "Org/back", "files": [{"path": "Api/Controllers/CoursesController.cs", "status": "removed"}]}]
    got = run.changed_routes(changes, back, "back", svc, "<https://auth.example.com/account/loginv2|https://auth.example.com/account/loginv2>\nfix")
    assert got == ["sso POST /Account/loginv2", "sso POST /Account/new-authenticate"]     # named first, then changed files
    assert "sso POST /oauth/otp/request" not in got and run.changed_routes(None, back, "back", svc, "no path") == []
    seen = {}

    def llm(system, user):
        seen["u"] = json.loads(user)
        seen["s"] = system
        return {"journeys": []}
    spec.derive(["g"], "r", {"front": {"routes": []}}, [], llm=llm, changed_routes=got)
    assert seen["u"]["changed_routes"] == got and "never a neighbouring route" in seen["s"]



def test_an_api_step_can_require_the_answer_the_request_names_and_ui_steps_do_not_submit():
    ctx = walk.Ctx(api_url="http://h", token="T", services={"sso": "http://s"},
                   http=lambda m, p, b=None, auth=True, app="", actor="owner": (200, {"message": "If the account exists"}))
    row = {"actor": "visitor", "ui_missing": []}
    bad = walk.run_step({"id": "x", "kind": "api", "app": "sso", "method": "POST", "path": "/Account/loginv2",
                         "body": {"loginName": "member@squad.local"},
                         "expect": {"status": [200], "$.message": ["User Suspended"]}}, {}, ctx, row)
    assert not bad["ok"] and "expected" in bad["detail"] and "If the account exists" in bad["detail"]
    ok = walk.run_step({"id": "y", "kind": "api", "app": "sso", "method": "POST", "path": "/Account/loginv2",
                        "body": {}, "expect": {"status": [200], "$.message": ["if the account exists"]}}, {}, ctx, row)
    assert ok["ok"]
    assert "does not type or submit" in spec.SYSTEM and '"$.field":["value"]' in spec.SYSTEM



def test_route_hints_give_the_codes_answers_and_the_tenant_field(tmp_path):
    d = str(tmp_path / "sso")
    _w(d, "Controllers/AuthenticationController.cs", '''[ApiController][Route("account")]
public class AuthenticationController : ControllerBase {
    [AllowAnonymous]
    [HttpPost("loginv2")]
    public async Task<IActionResult> NewLogin([FromBody] UserDTO UserDTO)
    {
        if (IsThrottled()) return StatusCode(429, new { message = "Too many requests" });
        if (string.IsNullOrWhiteSpace(UserDTO?.loginName))
            return BadRequest(new { message = "loginName is required" });
        var user = await _context.Users.FirstOrDefaultAsync(x => x.Email == UserDTO.loginName);
        if (user == null)
            return NotFound(new { message = "Not Found" });
        if (role.role == AcademyRoles.Suspended) { return Ok(new { message = "User Suspended" }); }
        return Ok(uniformResponse);
    }
    [HttpGet("me")]
    public IActionResult Me() => Unauthorized();
}''')
    _w(d, "Dtos/UserDTO.cs", "public class UserDTO { public string loginName { get; set; } public int? academyId { get; set; } }")
    routes = [{"method": "POST", "path": "/Account/loginv2", "file": "Controllers/AuthenticationController.cs"},
              {"method": "GET", "path": "/Account/me", "file": "Controllers/AuthenticationController.cs"}]
    run.annotate_bodies(routes, d, "unrelated words", also=["POST /Account/loginv2", "GET /Account/me"])
    lg = routes[0]
    assert lg["body"] == ["loginName", "academyId"] and lg["tenant_field"] == "academyId"
    # sq-e2e-followalong: each answer also names the JSON field holding its text
    assert lg["responses"] == [{"status": 429, "says": "Too many requests", "field": "message"},
                               {"status": 400, "says": "loginName is required", "field": "message"},
                               {"status": 404, "says": "Not Found", "field": "message"},
                               {"status": 200, "says": "User Suspended", "field": "message"}, {"status": 200}]
    assert routes[1]["responses"] == [{"status": 401}]
    rel = spec.relevant_routes(routes, "loginv2", None)
    assert rel[0]["tenant_field"] == "academyId" and rel[0]["responses"][2] == {"status": 404, "says": "Not Found", "field": "message"}
    assert "never in the API answer" in spec.SYSTEM and "tenant_field" in spec.SYSTEM



def test_a_services_body_dto_from_a_project_it_references_in_another_repo(tmp_path):
    sso = str(tmp_path / "sso")
    api = str(tmp_path / "AcmeAPI")
    _w(sso, "Controllers/AuthenticationController.cs", '[ApiController][Route("account")]\n'
       'public class AuthenticationController : ControllerBase {\n'
       '    [HttpPost("loginv2")]\n    public async Task<IActionResult> NewLogin([FromBody] UserDTO UserDTO)\n'
       '    { if (u == null) return NotFound(new { message = "Not Found" }); return Ok(); } }')
    _w(sso, "SSO.csproj", '<ProjectReference Include="..\\\\AcmeAPI\\\\ACA.Data\\\\Data.csproj" />')
    _w(api, "ACA.Data/Dtos/UserDTO.cs", "public class UserDTO { public string loginName { get; set; } public int? academyId { get; set; } }")
    routes = [{"method": "POST", "path": "/Account/loginv2", "file": "Controllers/AuthenticationController.cs"}]
    run.annotate_bodies(routes, sso, "x", also=["POST /Account/loginv2"])
    assert "body" not in routes[0] and "tenant_field" not in routes[0]           # not in the service's own repo
    run.annotate_bodies(routes, sso, "x", also=["POST /Account/loginv2"], other_roots=[api, sso])
    assert routes[0]["body"] == ["loginName", "academyId"] and routes[0]["tenant_field"] == "academyId"
