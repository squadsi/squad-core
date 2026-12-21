"""sq-draft r5 2026-11-20 — the pre-stack (CodeBuild) journey writer hears what the seed will do; the member's
enrollments (one EXPIRED) and unit are seeded; member screens of an app the stack does not build are "front not built".

1. spec_22aec792: the CodeBuild writer (run._derive, seed_summary=None) still expected the seeded owner to be refused by
   Advisor:AllowedCompanyIds although the seed puts its company in.
2. mainapp#7: GET /v1/usr_courses/12 → 204 — no trainee enrollment / department for the member
; the member was sent to Panel /extensions (admin front) although its screens live in
   the Flutter app the stack does not build.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import (
    prestack,  # noqa: E402
    seed,  # noqa: E402
    walk,  # noqa: E402
)
from v2.journey import run as jr  # noqa: E402
from v2.journey import spec as jspec  # noqa: E402


def _c(t, c, ty="int", n="YES", i=False):
    return {"t": t, "c": c, "ty": ty, "n": n, "d": None, "i": i}


def _schema():
    cols = [
        _c("AspNetUsers", "Id", "nvarchar", "NO"), _c("AspNetUsers", "userId", "int", "NO", True),
        _c("AspNetUsers", "Email", "nvarchar"), _c("AspNetUsers", "companyId"), _c("AspNetUsers", "departmentId"),
        _c("AspNetUsers", "groupId"),
        _c("MAS_B2B_Departments", "Id", "int", "NO", True), _c("MAS_B2B_Departments", "name", "nvarchar"),
        _c("MAS_B2B_Departments", "companyId"), _c("MAS_B2B_Departments", "supervisorId"),
        _c("MAS_DEF_Trainees", "Id", "int", "NO", True), _c("MAS_DEF_Trainees", "userId"),
        _c("MAS_DEF_Trainees", "name", "nvarchar"), _c("MAS_DEF_Trainees", "email", "nvarchar"),
        _c("MAS_DEF_Course", "Id", "int", "NO", True), _c("MAS_DEF_Course", "name", "nvarchar"),
        _c("MAS_DEF_Course", "price", "decimal"),
        _c("MAS_TRA_Courses", "Id", "int", "NO", True), _c("MAS_TRA_Courses", "traineeId"),
        _c("MAS_TRA_Courses", "courseId"), _c("MAS_TRA_Courses", "orderId"),
        _c("MAS_TRA_Courses", "enrolledAt", "datetime2", "NO"), _c("MAS_TRA_Courses", "validUntil", "datetime2", "NO"),
        _c("MAS_TRA_Courses", "dateToEnd", "datetime2"), _c("MAS_TRA_Courses", "isAssigned", "bit"),
    ]
    pks = {"AspNetUsers": ["Id"], "MAS_B2B_Departments": ["Id"], "MAS_DEF_Trainees": ["Id"], "MAS_DEF_Course": ["Id"],
           "MAS_TRA_Courses": ["Id"]}
    fks = [{"t": "MAS_TRA_Courses", "c": "traineeId", "rt": "MAS_DEF_Trainees"},
           {"t": "MAS_TRA_Courses", "c": "courseId", "rt": "MAS_DEF_Course"},
           {"t": "AspNetUsers", "c": "departmentId", "rt": "MAS_B2B_Departments"},
           {"t": "MAS_DEF_Trainees", "c": "userId", "rt": "AspNetUsers"}]
    return cols, pks, fks


ACTORS = {"owner": {"name": "admin"}, "member": {"name": "trainee"}}


def _plan(gates):
    cols, pks, fks = _schema()
    return seed.plan("sqlserver", cols, pks, fks, actors=ACTORS, single_tenant=True, gates=gates)


# ── 2. the member's records ──────────────────────────────────────────────────
def test_member_gets_an_expired_and_an_active_enrollment_and_a_department():
    p = _plan({"tenant_cols": True, "member_records": True})
    sd, sql = p["seed"], "\n".join(p["statements"])
    recs = sd.get("member_records") or []
    assert [(r["table"], r["state"]) for r in recs] == [("MAS_TRA_Courses", "expired"), ("MAS_TRA_Courses", "active")]
    assert sd["member_expired_product_id"] == recs[0]["product"] and sd["member_active_product_id"] == recs[1]["product"]
    assert {r["product"] for r in recs} <= {x["id"] for x in sd["products"] if x["table"] == "MAS_DEF_Course"}
    enr = [s for s in p["statements"] if "INSERT INTO [MAS_TRA_Courses]" in s]
    assert len(enr) == 2
    assert "DATEADD(day, -30, SYSUTCDATETIME())" in enr[0] and "DATEADD(day, 30, SYSUTCDATETIME())" in enr[1]
    assert "[traineeId]" in enr[0] and ", 960," in enr[0].replace("(960,", ", 960,")
    assert "[isAssigned]" in enr[0]
    assert sd["member"]["unit"] == {"col": "departmentId", "table": "MAS_B2B_Departments", "id": seed.UNIT_ID}
    assert "INSERT INTO [MAS_B2B_Departments]" in sql
    member_ins = [s for s in p["statements"] if "INSERT INTO [AspNetUsers]" in s and "member@squad.local" in s]
    owner_ins = [s for s in p["statements"] if "INSERT INTO [AspNetUsers]" in s and "owner@squad.local" in s]
    assert member_ins and str(seed.UNIT_ID) in member_ins[0]
    assert owner_ins and str(seed.UNIT_ID) not in owner_ins[0]        # the owner stays a company-wide admin


def test_enrollment_table_with_an_end_date_comes_first():
    cols, pks, fks = _schema()
    for k in range(5):      # smaller trainee ↔ course tables with only a created date
        t = "MAS_B2B_Log%d" % k if k == 0 else "MAS_X_Note%d" % k
        cols += [_c(t, "Id", "int", "NO", True), _c(t, "traineeId"), _c(t, "courseId"), _c(t, "createdAt", "datetime2")]
        pks[t] = ["Id"]
        fks += [{"t": t, "c": "traineeId", "rt": "MAS_DEF_Trainees"}, {"t": t, "c": "courseId", "rt": "MAS_DEF_Course"}]
    p = seed.plan("sqlserver", cols, pks, fks, actors=ACTORS, single_tenant=True,
                  gates={"tenant_cols": True, "member_records": True})
    assert p["seed"]["member_records"][0]["table"] == "MAS_TRA_Courses"


def test_unit_without_fk_is_found_by_its_last_name_segment():
    cols, pks, fks = _schema()
    fks = [f for f in fks if f["c"] != "departmentId"]       # AspNetUsers.departmentId has no FK in Example
    p = seed.plan("sqlserver", cols, pks, fks, actors=ACTORS, single_tenant=True,
                  gates={"tenant_cols": True, "member_records": True})
    assert p["seed"]["member"]["unit"]["table"] == "MAS_B2B_Departments"


def test_member_records_off_is_as_before():
    p = _plan({"tenant_cols": True})
    assert not p["seed"].get("member_records")
    assert not any("MAS_TRA_Courses" in s or "MAS_B2B_Departments" in s for s in p["statements"])
    assert "unit" not in p["seed"]["member"]


def test_records_line_and_facts():
    p = _plan({"tenant_cols": True, "member_records": True})
    line = prestack.records_line(p["seed"])
    assert "EXPIRED" in line and "{seed.member_expired_product_id}" in line and "MAS_B2B_Departments" in line
    from v2.journey import gates
    f = gates.record_facts({"seed": p["seed"]})
    assert f["member_records"][0].endswith("expired") and f["member_unit"].startswith("MAS_B2B_Departments.departmentId")


# ── 1. the pre-stack summary ─────────────────────────────────────────────────
GATES = {"tenant_cols": True, "allow_lists": ["Advisor:AllowedCompanyIds"], "grants": {"names": ["Advisor"], "level": 3},
         "member_records": True}


def test_prestack_summary_names_the_gates_the_owner_passes():
    s = prestack.summary(GATES, {"user_id": 12})
    assert "IS in the allow-list(s) Advisor:AllowedCompanyIds" in s["owner_access"]
    assert "member holds none" in s["owner_access"]
    assert "linked" in s and "{seed.member_expired_product_id}" in s["member_records"]
    assert prestack.summary({}, {"user_id": 12}) == {}
    assert "member_records" not in prestack.summary(GATES, None)


def _capture_derive(monkeypatch):
    seen = {}

    def fake(goals, request_text, recipe, routes, **kw):
        seen.update(kw)
        return {"journeys": [{"id": "j"}], "problems": []}
    monkeypatch.setattr(jspec, "derive", fake)
    return seen


def test_codebuild_derivation_gets_the_owner_access(monkeypatch):
    seen = _capture_derive(monkeypatch)
    reach = {"member": {"user_id": 12, "role": "trainee"}, "seed_gates": GATES, "unbuilt_fronts": [{"repo": "mainapp", "kind": "Flutter app"}]}
    asyncio.run(jr._derive(None, goals=["g"], request_text="r", recipe={}, routes=[], touched_paths=[],
                           seed_summary=None, llm=None, abs_repos={}, reach=reach))
    ss = seen["seed_summary"]
    assert ss["member_user_id"] == 12 and "Advisor:AllowedCompanyIds" in ss["owner_access"]
    assert "member_records" in ss and "linked" in ss
    assert seen["unbuilt_fronts"] == [{"repo": "mainapp", "kind": "Flutter app"}]


def test_codebuild_derivation_without_gates_is_as_before(monkeypatch):
    seen = _capture_derive(monkeypatch)
    asyncio.run(jr._derive(None, goals=["g"], request_text="r", recipe={}, routes=[], touched_paths=[],
                           seed_summary=None, llm=None, abs_repos={}, reach={"member": {"user_id": 12, "role": "m"}}))
    assert "owner_access" not in seen["seed_summary"] and seen["seed_summary"]["member_user_id"] == 12


def test_after_stack_summary_is_kept(monkeypatch):
    seen = _capture_derive(monkeypatch)
    asyncio.run(jr._derive(None, goals=["g"], request_text="r", recipe={}, routes=[], touched_paths=[],
                           seed_summary={"tenant_id": 7, "x": 1}, llm=None, abs_repos={},
                           reach={"member": {"user_id": 12}, "seed_gates": GATES}))
    assert seen["seed_summary"] == {"tenant_id": 7, "x": 1}


# ── 3. member screens of an app the stack does not build ─────────────────────
CHANGES = [{"repo": "Example-Academy/mainapp", "files": [{"path": "lib/features/x/extension_flow.dart", "status": "added"}]},
           {"repo": "Example-Academy/v1API", "files": [{"path": "MAS.APII/Controllers/API.cs", "status": "modified"}]}]
RECIPE = {"front": {"repo": "Panel", "routes": ["extensions", "home"]}, "back": {"repo": "v1API"}, "repos": {}}


def test_unbuilt_fronts():
    assert prestack.unbuilt_fronts(CHANGES, RECIPE) == [{"repo": "mainapp", "kind": "Flutter app", "labels": []}]
    assert prestack.unbuilt_fronts(CHANGES[1:], RECIPE) == []
    assert prestack.unbuilt_fronts([{"repo": "o/Panel", "files": [{"path": "src/a.tsx"}]}], RECIPE) == []


def test_member_screen_is_marked_and_owner_page_kept():
    doc = {"journeys": [
        {"id": "m", "actor": "member", "steps": [
            {"kind": "api", "id": "a", "method": "GET", "path": "/v1/x", "ui": {"page": "/extensions", "fields": {}}},
            {"kind": "ui", "id": "u", "page": "/extensions", "fields": {"Renew": ["تجديد"]}}]},
        {"id": "o", "actor": "owner", "steps": [{"kind": "ui", "id": "p", "page": "/extensions", "fields": {"a": []}}]}]}
    out = prestack.mark_unbuilt(doc, [{"repo": "mainapp", "kind": "Flutter app"}])
    m, o = out["journeys"]
    assert "ui" not in m["steps"][0] and m["steps"][1]["front_not_built"] == "mainapp (Flutter app)"
    assert "front_not_built" not in o["steps"][0]
    assert prestack.mark_unbuilt(doc, []) is doc


def test_owner_screen_of_an_unbuilt_angular_front_is_marked_by_its_added_label():
    ch = [{"repo": "Example-Academy/Studyportal", "files": [
        {"path": "src/app/views/supervision-v2/components/advisor/advisor.component.html", "status": "added",
         "patch": "@@ -0,0 +1,3 @@\n+<aside>\n+    <button type=\"button\" (click)=\"newChat()\">+ محادثة جديدة</button>\n+</aside>"}]}]
    ub = prestack.unbuilt_fronts(ch, RECIPE)
    assert ub and ub[0]["repo"] == "Studyportal" and ub[0]["kind"] == "web front"
    assert any("محادثة جديدة" in x for x in ub[0]["labels"])
    doc = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"kind": "ui", "id": "u", "page": "/", "fields": {"+ محادثة جديدة": ["new chat"]}},
        {"kind": "ui", "id": "p", "page": "/home", "fields": {"Dashboard": []}}]}]}
    out = prestack.mark_unbuilt(doc, ub)["journeys"][0]["steps"]
    assert out[0]["front_not_built"].startswith("Studyportal") and "front_not_built" not in out[1]


def test_validate_skips_the_page_check_for_a_not_built_screen():
    doc = {"journeys": [{"id": "m", "actor": "member", "steps": [
        {"kind": "ui", "id": "u", "page": "/renew-sheet", "fields": {"a": []}, "front_not_built": "mainapp (Flutter app)"}]}]}
    assert not [e for e in jspec.validate(doc, routes=[], front_routes=["home"]) if "not a route of the front" in e]
    doc["journeys"][0]["steps"][0].pop("front_not_built")
    assert [e for e in jspec.validate(doc, routes=[], front_routes=["home"]) if "not a route of the front" in e]


class _Ctx:
    seed = {}
    guarded_pages: dict = {}
    preview_pages: dict = {}
    browser = None

    def controls(self, *a, **k):
        raise AssertionError("a not-built screen is never opened")


def test_walk_reports_front_not_built_without_failing():
    row = {"actor": "member", "ui_missing": [], "steps": []}
    r = walk.run_step({"kind": "ui", "id": "u", "page": "/renew", "fields": {"a": []},
                       "front_not_built": "mainapp (Flutter app)"}, {"seed": {}}, _Ctx(), row)
    assert r["ok"] is True and r["unreachable"] and r["detail"].startswith(prestack.NOT_BUILT)


def test_root_sends_a_signed_in_owner_to_its_start_page():
    r = {"redirected": "http://h:5000/home", "error": "the owner page redirected to /home (local login not accepted)"}
    assert walk.root_home("/", r) == "/home"
    assert walk.root_home("", r) == "/home"
    assert walk.root_home("/extensions", r) == ""                     # a real page sent away stays an error
    assert walk.root_home("/", {**r, "redirected": "http://h/login"}) == ""
    assert walk.root_home("/", {**r, "denied": ["GET /api/users/test → 401"]}) == ""
    assert walk.root_home("/", {**r, "guest": True}) == ""


def test_derive_tells_the_writer_and_marks_the_answer():
    prompts = []

    def llm(system, user):
        prompts.append((system, json.loads(user.split("\n\nYour previous")[0])))
        return {"journeys": [{"id": "m", "actor": "member", "title": "t", "steps": [
            {"kind": "ui", "id": "u", "page": "/extensions", "fields": {"Renew": ["x"]}}]}]}
    out = jspec.derive(["g"], "renew", RECIPE, [], member={"user_id": 12}, llm=llm, strict=False,
                       unbuilt_fronts=[{"repo": "mainapp", "kind": "Flutter app"}],
                       seed_summary={"tenant_id": 7, "member_records": "x"})
    system, user = prompts[0]
    assert "unbuilt_fronts" in system and user["unbuilt_fronts"] == ["mainapp (Flutter app)"]
    assert out["journeys"][0]["steps"][0]["front_not_built"] == "mainapp (Flutter app)"


# ── cycle 3: a payment SDK used in the action's service method ───────────────
CONTROLLER = '''
public class APIController : ControllerBase
{
    private readonly IAPI _api;
    [HttpPost("request-extend")]
    public async Task<IActionResult> sendExtendRequest([FromBody] ExtendRequest request)
    {
        var identity = (ClaimsIdentity)User.Identity;
        var data = await _api.sendExtendRequest(request);
        return Ok(data);
    }
    [HttpPost("save-note")]
    public async Task<IActionResult> saveNote([FromBody] Note request)
    {
        var data = await _api.saveNote(request);
        return Ok(data);
    }
}
'''
SERVICE = '''
public class APIService : IAPI
{
    public async Task<object> sendExtendRequest(ExtendRequest request)
    {
        var price = await _context.MAS_EXT_Packages.FirstOrDefaultAsync(x => x.Id == request.extendId);
        var stripe = await _context.MAS_DEF_Stripe_API.FirstOrDefaultAsync();
        StripeConfiguration.ApiKey = stripe.key;
        var service = new PaymentIntentService();
        return null;
    }
    public async Task<object> saveNote(Note request)
    {
        await _mail.SendEmailAsync(new Mailgun());
        _context.MAS_DEF_AiPrompts.Add(new MAS_DEF_AiPrompts());
        return null;
    }
}
'''


def test_service_method_with_a_payment_sdk_is_outbound(tmp_path):
    from v2.journey import outbound as ob
    big = SERVICE + ("// pad\n" * 60000)          # past the 300 000-char read: the whole file is read from root
    (tmp_path / "Services").mkdir()
    (tmp_path / "Services" / "APIService.cs").write_text(big)
    texts = {"Controllers/API.cs": CONTROLLER, "Services/APIService.cs": ("// pad\n" * 60000)[:300_000]}
    ln = CONTROLLER.split("\n")
    routes = [{"method": "POST", "path": "/v1/request-extend", "file": "Controllers/API.cs",
               "auth": {"line": next(i + 1 for i, x in enumerate(ln) if "request-extend" in x)}},
              {"method": "POST", "path": "/v1/save-note", "file": "Controllers/API.cs",
               "auth": {"line": next(i + 1 for i, x in enumerate(ln) if "save-note" in x)}}]
    assert ob.service_outbound(routes, texts, str(tmp_path)) == 1
    assert routes[0]["outbound"].endswith("StripeConfiguration") and routes[0]["outbound_skip"] == ""
    assert "outbound" not in routes[1]       # a mail send / an Ai-named table is not a payment / AI SDK
    jspec.mark_outbound(doc := {"journeys": [{"id": "m", "steps": [
        {"kind": "api", "id": "pay", "method": "POST", "path": "/v1/request-extend"}]}]}, routes)
    st = doc["journeys"][0]["steps"][0]
    from v2.journey import outbound as ob2
    assert ob2.unreachable_reason(st, 500, "Object reference not set").startswith("the server calls an AI / outside")
