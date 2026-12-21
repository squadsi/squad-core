"""sq-journey-complete (2026-11-18, owner approved 2026-11-17): the journey check
  1. fills the config an app REQUIRES at startup with throwaway values of the same shape when
     the scrub blanked it (from code + one retry on a startup failure that names the key);
  2. a PASSED journey that built a repo from the PR head is build evidence in pr_ready_gate
     (clears "unverified" for exactly those repos; ❌ / not_run never);
  3. takes the fix-B screenshots inside the CodeBuild run (zip under the run's S3 prefix).
"""
import asyncio
import io
import json
import os
import zipfile

from v2.journey import required, run, stackplan, verdict
from v2.journey import stack_journey as sj
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import result_card as rc
from v2.orchestration import success_gate as sg

SSO_PROGRAM = '''var builder = WebApplication.CreateBuilder(args);
ConfigurationManager configuration = builder.Configuration;
var jwtSharedSecret = configuration["AppSettings:Secret"];
if (string.IsNullOrWhiteSpace(jwtSharedSecret))
{
    throw new InvalidOperationException(
        "Missing required configuration 'AppSettings:Secret'. Set the environment variable 'AppSettings__Secret' " +
        "to a random value of at least 32 characters.");
}
if (Encoding.UTF8.GetByteCount(jwtSharedSecret) < 32)
{
    throw new InvalidOperationException("too short");
}
var stripeModeSetting = configuration["Stripe:Mode"]?.Trim();
var issuer = configuration.GetSection("Authority:Issuer").Value;
'''


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


# ── 1. throwaway values for required config ─────────────────────────────────
def test_required_keys_from_code_dotnet_node_python(tmp_path):
    d = str(tmp_path / "sso")
    _w(d, "Program.cs", SSO_PROGRAM + '''
var k = builder.Configuration.GetValue<string>("Jwt:Key") ?? throw new Exception("x");
var mail = configuration.GetRequiredSection("Mail");
builder.Services.AddOptions<SmtpOptions>().Bind(configuration.GetSection("Smtp")).ValidateDataAnnotations().ValidateOnStart();
''')
    _w(d, "Options/SmtpOptions.cs", "public class SmtpOptions {\n [Required] public string Host { get; set; }\n"
       " [Required, MinLength(12)] public string Password { get; set; }\n public int Port { get; set; }\n}\n")
    _w(d, "bin/Debug/Other.cs", 'var x = configuration["Ignored:Key"]; if (x == null) throw new Exception();')
    req = required.scan(d)
    assert req["AppSettings:Secret"]["min_len"] == 32
    assert {"Jwt:Key", "Mail", "Smtp:Host", "Smtp:Password"} <= set(req) and req["Smtp:Password"]["min_len"] == 12
    assert "Stripe:Mode" not in req and "Authority:Issuer" not in req and "Ignored:Key" not in req   # optional reads
    n = str(tmp_path / "node")
    _w(n, "src/env.ts", "if (!process.env.JWT_SECRET) throw new Error('x');\nconst a = process.env.OPTIONAL || 'x';\n")
    assert set(required.scan(n, "node")) == {"JWT_SECRET"}
    p = str(tmp_path / "py")
    _w(p, "app/settings.py", "import os\nSECRET_KEY = os.environ['DJANGO_SECRET']\nDEBUG = os.environ.get('DEBUG')\n")
    assert set(required.scan(p, "python")) == {"DJANGO_SECRET"}


def test_throwaway_keeps_the_shape_never_the_value():
    real = {"hex": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            "b64": "c2VjcmV0LXNpZ25pbmcta2V5LTEyMzQ1Njc4OTA=", "guid": "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
            "url": "https://u:***@prod.example.com/x", "alnum": "AbCdEf0123456789XyZ"}
    for kind, v in real.items():
        sh = required.shape_of(v)
        tv = required.throwaway("K", sh)
        assert tv != v and v not in tv
        assert required.shape_of(tv)["kind"] == sh["kind"], kind
        if kind != "url":
            assert len(tv) == len(v), kind
    assert required.throwaway("App:BaseUrl") == required.DEAD_URL
    assert len(required.throwaway("AppSettings:Secret", None, 32)) >= 64             # unknown: 32 bytes of hex
    assert len(required.throwaway("K", {"kind": "hex", "len": 16}, 32)) == 32        # never below the code's minimum
    assert required.throwaway("Mcp:SigningKeyPem", None, 0, pem="-----BEGIN PRIVATE KEY-----x") .startswith("-----BEGIN")
    assert required.shape_of("dummy") == {} and required.shape_of("") == {}


def test_fill_only_blank_required_keys_and_shares_the_run_secret():
    req = {"AppSettings:Secret": {"min_len": 32}, "Jwt:Key": {"min_len": 0}, "Smtp:Host": {"min_len": 0},
           "Short:Key": {"min_len": 32}}
    scrubbed = {"Jwt": {"Key": "dummy"}, "Smtp": {"Host": "http://127.0.0.1:9"}, "Short": {"Key": "abc"}}
    shapes = required.shapes_of({"Jwt": {"Key": "c2VjcmV0LXNpZ25pbmcta2V5LTEyMzQ1Njc4OTA="}})
    adds = required.fill(req, settings=scrubbed, env={}, shapes=shapes, same_as={"AppSettings:Secret": "s" * 64})
    assert adds["AppSettings__Secret"] == "s" * 64
    assert required.shape_of(adds["Jwt__Key"])["kind"] == "base64" and len(adds["Jwt__Key"]) == 40
    assert "Smtp__Host" not in adds and len(adds["Short__Key"]) >= 32
    assert required.fill(req, settings=scrubbed, env={"Jwt__Key": "x", "AppSettings__Secret": "y"}).keys() == \
        {"Short__Key"}


def test_missing_keys_named_by_a_startup_failure():
    log = ("Unhandled exception. System.InvalidOperationException: Missing required configuration 'AppSettings:Secret'. "
           "Set the environment variable 'AppSettings__Secret' (or provide it from your secret store) to a random value "
           "of at least 32 characters. No default value exists.\n"
           "   at Program.<Main>$(String[] args) in /src/sso/Program.cs:line 113\n"
           "System.InvalidOperationException: Section 'Mail' not found in configuration.\n"
           "Error: Missing environment variable: STRIPE_KEY\n"
           "KeyError: 'DJANGO_SECRET'\n"
           "Configuration 'Jwt:Key' (env var 'Jwt__Key') is too short: HS256 requires at least 32 bytes.\n")
    got = dict(required.missing_from_log(log))
    assert got["AppSettings:Secret"] == 32 and "Mail" in got and "STRIPE_KEY" in got and "DJANGO_SECRET" in got
    assert got["Jwt:Key"] == 32
    assert required.missing_from_log("fail: Microsoft.Hosting.Lifetime[0] Application started\n") == []


def _recipe(tmp_path, *, back_requires=False):
    b = str(tmp_path / "AcmeAPI")
    _w(b, "Api/Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>')
    _w(b, "Api/Program.cs", (SSO_PROGRAM if back_requires else "var b = WebApplication.CreateBuilder(args);\n"))
    _w(b, "Api/appsettings.json", json.dumps({"AppSettings": {"Secret": "REAL-prod-secret-0123456789abcdef-REAL"},
                                               "Firebase": {"ApiKey": "AIzaSyREALREALREAL"}}))
    s = str(tmp_path / "sso")
    _w(s, "SSO.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(s, "Program.cs", SSO_PROGRAM)
    recipe = {"back": {"repo": "acmev1", "framework": "dotnet", "project": "Api/Api.csproj",
                       "auth": {"secret_key": "AppSettings:Secret"}},
              "db": {"engine": "sqlserver", "image": "mcr.microsoft.com/mssql/server:2022-latest", "conn_key": "Main",
                     "context": {"project": "Api/Api.csproj", "class": "C", "namespace": "N"}},
              "resources": {}}
    return recipe, {"acmev1": "AcmeAPI", "sso": "sso"}


def test_plan_gives_the_service_its_required_secret_and_never_a_real_value(tmp_path):
    recipe, repos = _recipe(tmp_path)
    built = stackplan.build(recipe, repos, str(tmp_path), run_id="r", services=[{"repo": "sso", "project": "SSO.csproj"}])
    plan = built["plan"]
    senv = plan["services"][0]["env"]
    assert senv["AppSettings__Secret"] == built["secret"]          # SSO and the back agree on the local JWT secret
    assert {"service": "sso", "key": "AppSettings:Secret", "from": "code"} in plan["throwaway_config"]
    assert "REAL-prod-secret" not in json.dumps(plan) and "AIzaSyREAL" not in json.dumps(plan)
    assert plan["throwaway"] is True and plan["back"]["shapes"]["AppSettings:Secret"]["len"] == 38
    off = stackplan.build(recipe, repos, str(tmp_path), run_id="r", services=[{"repo": "sso", "project": "SSO.csproj"}],
                          throwaway=False)["plan"]
    assert "AppSettings__Secret" not in off["services"][0]["env"] and off["throwaway_config"] == []


def test_stack_retries_once_with_a_throwaway_for_the_key_the_app_named(tmp_path, monkeypatch):
    monkeypatch.setattr(sj, "RUN", str(tmp_path))
    monkeypatch.setattr(sj, "LOG", str(tmp_path / "stack.log"))
    import shutil
    shutil.copy(os.path.join(os.path.dirname(sj.__file__), "required.py"), str(tmp_path / "required.py"))
    monkeypatch.syspath_prepend(str(tmp_path))
    od = tmp_path / "svc" / "bin" / "Debug" / "net8.0"
    od.mkdir(parents=True)
    (od / "SSO.dll").write_text("x")
    starts = []

    class P:
        pid = 999999

        def wait(self, timeout=None):
            return 0

    def fake_start(cmd, cwd, env, logname):
        starts.append(dict(env))
        lf = str(tmp_path / (logname + ".log"))
        if len(starts) == 1:
            with open(lf, "a") as f:
                f.write("Unhandled exception. System.InvalidOperationException: Missing required configuration "
                        "'AppSettings:Secret'. Set the environment variable 'AppSettings__Secret' to a random value of "
                        "at least 32 characters.\n")
        return P(), lf

    monkeypatch.setattr(sj, "start", fake_start)
    monkeypatch.setattr(sj, "wait_http", lambda port, path, p, secs: len(starts) == 2)
    monkeypatch.setattr(sj.os, "killpg", lambda *a: None)
    sj.THROWAWAY.update(on=True, filled=[])
    svc = {"dir": "svc", "project": "SSO.csproj", "dll": "SSO.dll", "port": 47282, "env": {"X": "1"},
           "shapes": {}, "settings_files": {}}
    sj.start_dotnet(svc, "service_1_run")
    assert len(starts) == 2 and "AppSettings__Secret" not in starts[0]
    assert len(starts[1]["AppSettings__Secret"]) >= 32
    assert sj.THROWAWAY["filled"] == [{"service": "service_1_run", "key": "AppSettings:Secret", "from": "startup error"}]
    # flag off → the honest failure, no retry
    starts.clear()
    sj.THROWAWAY.update(on=False, filled=[])
    states = []
    monkeypatch.setattr(sj, "write_state", states.append)
    monkeypatch.setattr(sj, "stop_all", lambda: None)
    try:
        sj.start_dotnet(svc, "service_1_run")
    except SystemExit:
        pass
    assert len(starts) == 1 and states and "did not start listening" in states[0]["error"]


# ── 2. a passed journey that built the PR head = build evidence ─────────────
SSO = "https://github.com/Acme/sso/pull/53"
APP = "https://github.com/Acme/acmeapp/pull/129"
V1 = "https://github.com/Acme/acmev1/pull/7"


def test_build_evidence_maps_only_what_was_built_from_a_pr_head():
    built = {"front": "acmeapp", "back": "AcmeAPI", "services": ["sso"]}
    repos = {"acmev1": "AcmeAPI", "sso": "sso", "acmeapp": "acmeapp", "landing": "landing"}
    ghs = {k: "Acme/" + k for k in repos}
    heads = {"Acme/sso": "squadcode/x", "Acme/acmeapp": "squadcode/y"}
    ev = run.build_evidence(built, repos, ghs, heads, {"sso": "a" * 40})
    assert ev == [{"repo": "Acme/sso", "ref": "squadcode/x", "sha": "a" * 40, "parts": ["service"]},
                  {"repo": "Acme/acmeapp", "ref": "squadcode/y", "sha": "", "parts": ["front"]}]
    assert run.build_evidence(None, repos, ghs, heads, {}) == []
    prebuilt = run.build_evidence({"front": None, "back": None, "services": []}, repos, ghs, heads, {})
    assert prebuilt == []


def _an(status, built=None):
    return {"journey": {"status": status, "built": built or [{"repo": "Acme/sso", "parts": ["service"]},
                                                              {"repo": "Acme/acmeapp", "parts": ["front"]}]},
            sg.GATE_KEY: {"status": sg.NO_CI, "positive": False, "prs": [{"url": SSO}, {"url": APP}, {"url": V1}]}}


def test_pr_body_and_card_say_verified_by_the_local_full_stack_check(monkeypatch):
    rec = {"status": "passed", "rows": [{"journey": "o", "actor": "owner", "key": "a", "label": "A", "ok": True}],
           "built": [{"repo": "Acme/sso", "parts": ["service"], "sha": "84e61ac5aa"},
                     {"repo": "Acme/acmeapp", "parts": ["front"]}]}
    sec = verdict.section(rec)
    assert "verified by the local full-stack check (built from this PR)" in sec and "sso (service @ 84e61ac5)" in sec
    assert "verified by the local full-stack check (built from this PR)" in verdict.card_line(rec)
    assert "بُني من طلب الدمج هذا" in verdict.card_line(rec, "ar")   # r7: MSA
    assert verdict.evidence_line({**rec, "status": "failed"}) == "" and verdict.evidence_line({**rec, "status": "not_run"}) == ""
    g = {"status": sg.NO_CI, "positive": False, "prs": [{"url": SSO}, {"url": APP}], "journey": rec}
    w = " ".join(rc.warnings(g))
    assert "not verified" not in w and "local full-stack check" in w
    g2 = {**g, "prs": [{"url": SSO}, {"url": V1}]}
    assert "not verified" in " ".join(rc.warnings(g2))


# ── 3. the fix-B screenshots inside the CodeBuild run ───────────────────────
def _png():
    return b"\x89PNG\r\n\x1a\n" + b"0" * 32


class _S3:
    def __init__(self, shots=None):
        self.put, self.deleted, self.shots = [], [], shots

    def put_object(self, **kw):
        self.put.append(kw)

    def delete_object(self, **kw):
        self.deleted.append(kw)

    def generate_presigned_url(self, op, Params, ExpiresIn):
        assert op == "put_object" and ExpiresIn == 3600 and Params["ContentType"] == "application/zip"
        return "https://s3.example/" + Params["Key"] + "?X-Amz-Signature=sig"

    def get_object(self, Bucket, Key):
        assert Key.endswith("-shots.zip")
        return {"Body": io.BytesIO(self.shots)}


def _shots_zip():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("01-after-desktop-admin_funnels_7.png", _png())
        z.writestr("02-before-desktop-admin_funnels_7.png", _png())
        z.writestr("../evil.png", _png())
        z.writestr("03-after-mobile-x.png", b"not a png")
    return b.getvalue()


# ── found by the real-PR proof (sso#53): login pages send a LOGGED-IN browser home ──
def test_visitor_ui_steps_are_checked_logged_out():
    from v2.journey import walk
    calls = []

    def browser(req):
        calls.append(req)
        if req["storage"]:
            return {"found": {}, "redirected": "http://h/", "error": "the owner page redirected to / (local login not accepted)"}
        return {"found": {"email": {"ok": True, "how": "input"}}}
    ctx = walk.Ctx(api_url="http://h", storage=[{"key": "token", "value": "t"}], browser=browser)
    row = {"actor": "visitor", "ui_missing": []}
    out = walk.run_step({"id": "s", "kind": "ui", "page": "/account/login", "fields": {"email": ["Email"]}}, {}, ctx, row)
    assert out["ok"] and calls[-1]["storage"] == []
    owner = walk.run_step({"id": "s", "kind": "ui", "page": "/account/login", "fields": {"email": ["Email"]}}, {}, ctx,
                          {"actor": "owner", "ui_missing": []})
    # sq-journey-reach-actors: a signed-in actor that the page sends away checks it as a guest page
    assert owner["ok"] and calls[-2]["storage"] and calls[-1]["storage"] == []

    def browser2(req):
        return {"found": {}, "redirected": "http://h/home", "error": "the owner page redirected to /home (local login not accepted)"}
    ctx2 = walk.Ctx(api_url="http://h", storage=[{"key": "token", "value": "t"}], browser=browser2)
    out = walk.run_step({"id": "s", "kind": "ui", "page": "/x", "fields": {"email": []}}, {}, ctx2,
                        {"actor": "visitor", "ui_missing": []})
    assert "redirected a logged-out visitor to http://h/home" in out["detail"]


def test_visual_reshoots_guest_pages_logged_out():
    from v2.journey import visual as vis
    calls = []

    class R:
        def browser(self, req):
            calls.append(req)
            shots = []
            for pg in req["pages"]:
                red = "/" if (pg["path"] == "/account/login" and pg.get("auth", True)) or pg["path"] == "/dead" else ""
                shots.append({"path": pg["path"], "viewport": "desktop", "auth": pg.get("auth", True),
                              **({"redirected": red} if red else {"png_b64": "eA=="})})
            return {"shots": shots}
    req = {"op": "shots", "pages": [{"path": "/account/login", "auth": True}, {"path": "/admin", "auth": True},
                                    {"path": "/dead", "auth": True}]}
    res = asyncio.run(vis._guest_retry(R(), req, R().browser(req)))
    by = {s["path"]: s for s in res["shots"]}
    assert by["/account/login"].get("guest") and not by["/account/login"].get("redirected")
    assert not by["/admin"].get("guest") and by["/dead"].get("redirected")             # redirects both ways: not checked
    assert [p["auth"] for p in calls[-1]["pages"]] == [False, False]
