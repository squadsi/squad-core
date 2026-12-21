"""sq-draft r4 2026-11-20 — the owner passes the access gates the back's own code reads; query parameters;
orphans whose PRs are all closed are not re-run.

1. spec_22aec792 (Example Advisor, superagent#57 / v1API#452 / Studyportal#256): the owner's GET
   /api/advisor/options → 403. The back reads its token's claims BY POSITION (Claims.ElementAt(n)), allow-lists
   companies in config (Advisor:AllowedCompanyIds) and checks module permission rows (isUserPermitted) —
   journey-access-gates (v2/journey/gates.py + seed.plan(gates=…)).
2. mainapp#7: the Panel logged the injected login out after GET /api/users/test → 401 (same positional claims +
   no permission rows); GET /v1/extend-prices answered [] — the action reads ?courseId=
   and no extension package was linked to a seeded course (seed linked priced rows).
3. The orphan sweep re-ran spec_f87c28f8 whose PRs were all closed.
"""
import asyncio
import base64
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import (
    gates,  # noqa: E402
    seed,  # noqa: E402
)
from v2.journey import resume as rs  # noqa: E402
from v2.journey import run as jr  # noqa: E402
from v2.journey import verdict as vd  # noqa: E402

CONSTANTS = '''
public static string getClaimFromRequest(ClaimsIdentity claims, ClaimsNames nameOfClaim)
{
    IEnumerable<Claim> identity = claims.Claims.ToArray();
    switch (nameOfClaim)
    {
        case ClaimsNames.CompanyId:
            return identity.ElementAt(5).Value;
        case ClaimsNames.GroupId:
            return identity.ElementAt(3).Value;
        case ClaimsNames.UserId:
            return identity.ElementAt(1).Value;
    }
}
'''
USERSERVICE = '''
private string generateJwtToken(MAS_DEF_User user)
{
    var tokenDescriptor = new SecurityTokenDescriptor
    {
        Subject = new ClaimsIdentity(new Claim[] {
        // new Claim (ClaimTypes.Name, user.Id.ToString ()),
        new Claim ("name", user.Email),
         new Claim ("iden", user.userId.ToString ()),
         new Claim ("sub", user.Id),
         new Claim ("group", user.groupId.ToString ()),
         new Claim ("departmentId", user.departmentId.ToString ()),
         new Claim ("companyId", user.companyId.ToString ()),
         new Claim ("bsuper",  b2bSuper),
         new Claim ("bown",  user.b2bAdmin.ToString())
         }),
    };
}
var mcp = new[] { new Claim("name", user.Email), new Claim("scope", "mcp") };
public async Task<bool> isUserPermitted(int userId, string[] parentModule, string[] subModule, PermissionsLevel[] level) { }
'''
GUARD = '''
public class AdvisorAccessGuard {
    public IReadOnlyCollection<int> GetAllowedCompanyIds()
    {
        var section = _config.GetSection("Advisor:AllowedCompanyIds");
        var other = _config["Settings:MediaKey"];
    }
    public async Task<AdvisorAccessContext> CheckAsync(ClaimsPrincipal principal)
    {
        if (groupId == 5 || groupId == 6) return null;
        var parentModules = new[] { "Admin", "Business", "Supervision" };
        var subModules = new[]
        {
            "SupervisionDashboard",
            "Reports"
        };
    }
}
'''
OTHER = '''
if (user.groupId == 4) { x(); }
if (user.groupId == 4) { y(); }
if (user.groupId == 6) { z(); }
if (user.groupId == 6) { z(); }
if (user.groupId == 6) { z(); }
if (user.groupId == 2) { w(); }
var parentModules = new string[] { "Admin", "Courses" };
public enum PermissionsLevel {
    Preview = 1,
    Add = 2,
    Super= 6,
    Restricted= 7
}
'''
SRCS = {"Helpers/Constants.cs": CONSTANTS, "Services/UserService.cs": USERSERVICE,
        "Helpers/AdvisorAccessGuard.cs": GUARD, "Controllers/UsersController.cs": OTHER}


def _payload(tok):
    b = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))


# ── 1. positional claims ─────────────────────────────────────────────────────
def test_claim_order_is_the_backs_own_generator_order_when_it_reads_claims_by_position():
    order = gates.claim_order(SRCS)
    assert [c["name"] for c in order] == ["name", "iden", "sub", "group", "departmentId", "companyId", "bsuper", "bown"]
    assert [c["field"] for c in order] == ["Email", "userId", "Id", "groupId", "departmentId", "companyId", "", "b2bAdmin"]


def test_claims_read_by_name_need_no_order():
    srcs = {"a.cs": USERSERVICE, "b.cs": 'var id = User.FindFirst("iden").Value;'}
    assert gates.positional(srcs) is False
    assert gates.claim_order(srcs) == []


def test_role_value_is_the_most_checked_one_no_access_check_refuses():
    assert gates.role_values(SRCS, ["groupId", "companyId", "Email"]) == {"groupId": 4}


def test_ordered_token_puts_the_generator_claims_first_valued_from_the_seeded_row():
    order = gates.claim_order(SRCS)
    row = {"Id": "u-11", "userId": 11, "Email": "owner@squad.local", "groupId": 4, "companyId": 7, "b2bAdmin": None}
    pairs = gates.ordered_claims(order, row, {"name": "Squad Owner"})
    assert pairs == [("name", "owner@squad.local"), ("iden", "11"), ("sub", "u-11"), ("group", "4"),
                     ("departmentId", ""), ("companyId", "7"), ("bsuper", ""), ("bown", "")]
    p = _payload(gates.mint_ordered("s3cret", pairs, {"iss": "http://local", "aud": "http://local"}, now=1000))
    keys = list(p)
    assert keys[:8] == ["name", "iden", "sub", "group", "departmentId", "companyId", "bsuper", "bown"]
    assert keys[8:] == ["iat", "nbf", "exp", "iss", "aud"]
    assert p["iden"] == "11" and p["companyId"] == "7" and p["sub"] == "u-11"


def test_ctx_for_mints_the_owner_and_member_in_claim_order():
    from v2.goal_run import stack as gstack  # noqa: F401 — ctx_for imports it
    order = gates.claim_order(SRCS)
    sd = {"user_id": 11, "owner_row": {"Id": "u-11", "userId": 11, "Email": "owner@squad.local", "groupId": 4,
                                       "companyId": 7},
          "member": {"user_id": 12, "name": "Squad Member", "role": "member",
                     "row": {"Id": "u-12", "userId": 12, "Email": "member@squad.local", "companyId": 7}},
          "products": []}
    meta = {"secret": "x" * 32, "auth": {"claims": ["name", "iden", "sub"], "claim_order": order},
            "api_url": "http://127.0.0.1:47001"}
    ctx, _summary = jr.ctx_for({"seed": sd, "roles": {}}, meta, None)
    p = _payload(ctx.token)
    assert list(p)[:6] == ["name", "iden", "sub", "group", "departmentId", "companyId"]
    assert p["iden"] == "11" and p["group"] == "4" and p["companyId"] == "7"
    m = _payload(ctx.actors["member"]["token"])
    assert list(m)[1] == "iden" and m["iden"] == "12" and m["group"] == "" and m["companyId"] == "7"


def test_without_claim_order_the_token_is_minted_as_before():
    sd = {"user_id": 11, "products": []}
    meta = {"secret": "x" * 32, "auth": {"claims": ["userId"]}, "api_url": "http://127.0.0.1:47001"}
    ctx, _s = jr.ctx_for({"seed": sd, "roles": {}}, meta, None)
    assert list(_payload(ctx.token))[0] == "sub"


# ── allow-lists + grants ─────────────────────────────────────────────────────
def test_allow_list_keys_are_found_and_set_to_the_seeded_tenant():
    keys = gates.allow_list_keys(SRCS)
    assert keys == ["Advisor:AllowedCompanyIds"]
    env = gates.allow_env(keys, seed.TENANT_ID)
    assert env == {"Advisor__AllowedCompanyIds": "7", "Advisor__AllowedCompanyIds__0": "7"}
    node = {"x.ts": "const ids = process.env.ENABLED_ACADEMY_IDS; const k = process.env.API_KEY;"}
    assert gates.allow_list_keys(node) == ["ENABLED_ACADEMY_IDS"]
    assert gates.allow_env(["ENABLED_ACADEMY_IDS"], 7, "node") == {"ENABLED_ACADEMY_IDS": "7"}


def test_grants_name_the_modules_the_permission_checks_ask_for_at_the_top_level():
    g = gates.grants(SRCS)
    assert g["level"] == 6
    assert g["names"][:3] == ["Admin", "Business", "Supervision"] or "Admin" in g["names"]
    assert {"Admin", "Business", "Supervision", "SupervisionDashboard", "Reports", "Courses"} <= set(g["names"])
    sg = gates.seed_gates(SRCS, {"claim_order": gates.claim_order(SRCS)})
    assert sg["tenant_cols"] is True and sg["owner_values"] == {"groupId": 4} and sg["grants"]["level"] == 6


def _col(t, c, ty="int", n="YES", i=0, d=0):
    return {"t": t, "c": c, "ty": ty, "n": n, "i": i, "d": d, "comp": 0}


def _schema():
    cols = [
        _col("AspNetUsers", "Id", "nvarchar", "NO"), _col("AspNetUsers", "userId", "int", "NO"),
        _col("AspNetUsers", "Email", "nvarchar"), _col("AspNetUsers", "groupId"), _col("AspNetUsers", "companyId"),
        _col("AspNetUsers", "departmentId"), _col("AspNetUsers", "b2bAdmin", "bit"),
        _col("MAS_DEF_Modules", "Id", "int", "NO", 1), _col("MAS_DEF_Modules", "name", "nvarchar"),
        _col("MAS_DEF_Modules", "parentId"), _col("MAS_DEF_Modules", "addedBy", "int", "NO"),
        _col("MAS_DEF_Permissions", "Id", "int", "NO", 1), _col("MAS_DEF_Permissions", "moduleId"),
        _col("MAS_DEF_Permissions", "userId"), _col("MAS_DEF_Permissions", "groupId"),
        _col("MAS_DEF_Permissions", "permission", "int", "NO"),
        _col("MAS_DEF_Course", "Id", "int", "NO", 1), _col("MAS_DEF_Course", "name", "nvarchar"),
        _col("MAS_DEF_Course", "price", "float"),
        _col("MAS_EXT_Packages", "Id", "int", "NO", 1), _col("MAS_EXT_Packages", "name", "nvarchar"),
        _col("MAS_EXT_Packages", "duration", "int", "NO"), _col("MAS_EXT_Packages", "price", "float", "NO"),
        _col("MAS_EXT_Courses", "Id", "int", "NO", 1), _col("MAS_EXT_Courses", "courseId", "int", "NO"),
        _col("MAS_EXT_Courses", "MAS_EXT_PackagesId", "int"),
    ]
    pks = {"AspNetUsers": ["Id"], "MAS_DEF_Modules": ["Id"], "MAS_DEF_Permissions": ["Id"], "MAS_DEF_Course": ["Id"],
           "MAS_EXT_Packages": ["Id"], "MAS_EXT_Courses": ["Id"]}
    fks = [{"t": "MAS_DEF_Permissions", "c": "moduleId", "rt": "MAS_DEF_Modules", "rc": "Id"},
           {"t": "MAS_EXT_Courses", "c": "courseId", "rt": "MAS_DEF_Course", "rc": "Id"},
           {"t": "MAS_EXT_Courses", "c": "MAS_EXT_PackagesId", "rt": "MAS_EXT_Packages", "rc": "Id"}]
    return cols, pks, fks


def test_seed_with_gates_fills_the_owner_grants_its_modules_and_links_priced_rows():
    cols, pks, fks = _schema()
    g = {"tenant_cols": True, "owner_values": {"groupId": 4}, "grants": {"names": ["Admin", "Business"], "level": 6}}
    p = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}},
                  single_tenant=True, gates=g)
    assert not p.get("error")
    sd = p["seed"]
    assert sd["owner_row"]["companyId"] == 7 and sd["owner_row"]["groupId"] == 4 and sd["owner_row"]["userId"] == 11
    assert sd["member"]["row"]["companyId"] == 7 and "groupId" not in sd["member"]["row"]
    assert sd["owner_tenant_core"] == "company"
    sql = "\n".join(p["statements"])
    assert "INSERT INTO [MAS_DEF_Modules]" in sql and "N'Admin'" in sql and "N'Business'" in sql
    perms = [s for s in p["statements"] if s.startswith("INSERT INTO [MAS_DEF_Permissions]") or
             "INSERT INTO [MAS_DEF_Permissions]" in s]
    assert len(perms) == 2 and all(", 11, 6)" in s for s in perms)
    assert ", 12, " not in " ".join(perms)          # the member is never granted
    assert sd["grants"]["table"] == "MAS_DEF_Permissions" and sd["grants"]["count"] == 2
    links = sd.get("linked") or []
    assert links and links[0]["via"] == "MAS_EXT_Courses"
    assert any("INSERT INTO [MAS_EXT_Courses]" in s for s in p["statements"])
    # the tenant / owner statements stay first (stack_journey checks s0 / s1)
    assert "AspNetUsers" in p["statements"][1]


def test_seed_without_gates_is_unchanged():
    cols, pks, fks = _schema()
    a = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}}, single_tenant=True)
    assert "owner_row" not in a["seed"] and "grants" not in a["seed"] and "linked" not in a["seed"]
    assert not any("MAS_DEF_Modules" in s for s in a["statements"])


# ── query parameters ─────────────────────────────────────────────────────────
API = '''
        [AllowAnonymous, HttpGet("extend-prices")]
        public async Task<IActionResult> getPricesForExtendingCourse(int courseId)
        {
            var prices = await _api.getExtensionPriceListForCourse(courseId);
            return Ok(prices);
        }

        [HttpGet("course/{id}")]
        public async Task<IActionResult> one([FromRoute] int id, [FromQuery] string lang, [FromServices] IX x, int? page = 1)
        {
            return Ok();
        }

        [HttpPost("request-extend")]
        public async Task<IActionResult> sendExtendRequest([FromBody] ExtendRequest request)
        {
            return Ok();
        }
'''


def test_action_query_lists_the_simple_parameters_outside_the_route_template():
    i = API.index('HttpGet("extend-prices")]') + len('HttpGet("extend-prices")]')
    assert jr.action_query(API, i, "/v1/extend-prices") == ["courseId"]
    i = API.index('HttpGet("course/{id}")]') + len('HttpGet("course/{id}")]')
    assert jr.action_query(API, i, "/v1/course/{id}") == ["lang", "page"]
    i = API.index('HttpPost("request-extend")]') + len('HttpPost("request-extend")]')
    assert jr.action_query(API, i, "/v1/request-extend") == []


def test_route_hints_reads_query_through_a_combined_attribute(tmp_path):
    d = tmp_path / "MAS.APII" / "Controllers"
    d.mkdir(parents=True)
    (d / "API.cs").write_text('[Route("v1")]\npublic class API : Controller {\n' + API + "\n}\n")
    routes = [{"method": "GET", "path": "/v1/extend-prices", "file": "MAS.APII/Controllers/API.cs"}]
    h = jr.route_hints(str(tmp_path), routes)
    assert h["GET /v1/extend-prices"]["query"] == ["courseId"]
    from v2.journey import spec
    rr = spec.relevant_routes(routes + [], "extend prices course", [])
    assert rr == [{"method": "GET", "path": "/v1/extend-prices"}]          # no hint yet → nothing invented
    routes[0].update(h["GET /v1/extend-prices"])
    assert spec.relevant_routes(routes, "extend prices course", [])[0]["query"] == ["courseId"]
    assert '"query"' in spec.SYSTEM and "?courseId=" in spec.SYSTEM


# ── 3. orphans whose PRs are all closed ──────────────────────────────────────
PR1 = "https://github.com/Example-Academy/v1API/pull/453"
PR2 = "https://github.com/Example-Academy/Studyportal/pull/257"


def test_all_closed_needs_every_pr_closed_and_unknown_counts_as_open():
    gate = {"prs": [{"url": PR1}, {"url": PR2}]}
    assert rs.all_closed(gate, lambda u: "closed") is True
    assert rs.all_closed(gate, lambda u: "closed" if u == PR1 else "open") is False
    assert rs.all_closed(gate, lambda u: "closed" if u == PR1 else "") is False
    assert rs.all_closed({"prs": []}, lambda u: "closed") is False


def test_orphan_sweep_closes_a_spec_whose_prs_are_all_closed_without_a_build(monkeypatch):
    now = datetime.now(timezone.utc).timestamp()
    at = datetime.fromtimestamp(now - 3 * 3600, tz=timezone.utc).isoformat()
    rows = [{"id": "spec_f87c28f8", "journey": {"status": vd.RUNNING, "at": at}, "gate": {"prs": [{"url": PR1}, {"url": PR2}]}},
            {"id": "spec_open", "journey": {"status": vd.RUNNING, "at": at}, "gate": {"prs": [{"url": PR1 + "0"}]}}]
    recorded, resumed = [], []
    monkeypatch.setattr(jr, "_flag_on", lambda flag, tenant_id="": True)
    monkeypatch.setattr(jr, "_record", lambda sid, rec: recorded.append((sid, rec)))

    async def fake_resume(sid, **kw):
        resumed.append(sid)
    monkeypatch.setattr(rs, "resume", fake_resume)
    out = asyncio.run(rs.resume_orphans(rows=rows, state_of=lambda u: "closed" if u in (PR1, PR2) else "open"))
    assert resumed == ["spec_open"]
    assert recorded and recorded[0][0] == "spec_f87c28f8"
    assert recorded[0][1]["status"] == vd.NOT_RUN and recorded[0][1]["prs_closed"] is True
    assert "closed or merged" in recorded[0][1]["reason"]
    assert out["prs_closed"] == 1 and out["resumed"] == 1


# ── cycle 2: the record says what the seed did; identity inserts reset themselves ──
def test_record_facts_names_owner_fields_grants_links_and_failed_statements():
    cols, pks, fks = _schema()
    g = {"tenant_cols": True, "owner_values": {"groupId": 4}, "grants": {"names": ["Admin"], "level": 6}}
    p = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}},
                  single_tenant=True, gates=g)
    f = gates.record_facts({"seed": p["seed"], "seed_failed": [("s9", "Invalid column name 'x'.", "INSERT INTO [T]")]})
    assert f["owner"]["companyId"] == 7 and f["owner"]["groupId"] == 4 and f["owner"]["userId"] == 11
    assert "Email" not in f["owner"]
    assert f["grants"]["table"] == "MAS_DEF_Permissions" and f["owner_tenant_col"] == "companyId"
    assert f["linked"] == ["MAS_EXT_Courses->MAS_EXT_Packages"]
    assert f["seed_failed"] == [["s9", "Invalid column name 'x'.", "INSERT INTO [T]"]]
    assert gates.record_facts({}) == {}


def test_a_failed_identity_insert_turns_identity_insert_off_again():
    cols, pks, fks = _schema()
    p = seed.plan("sqlserver", cols, pks, fks, single_tenant=True,
                  gates={"grants": {"names": ["Admin"], "level": 6}})
    mods = [s for s in p["statements"] if "INSERT INTO [MAS_DEF_Modules]" in s]
    assert mods and mods[0].startswith("SET IDENTITY_INSERT [MAS_DEF_Modules] ON; BEGIN TRY INSERT INTO")
    assert "BEGIN CATCH SET IDENTITY_INSERT [MAS_DEF_Modules] OFF; THROW; END CATCH" in mods[0]
    assert mods[0].endswith("SET IDENTITY_INSERT [MAS_DEF_Modules] OFF")


# ── cycle 3: AspNetUsers.userId is an IDENTITY column; join / grant rows need explicit keys ──
def test_an_identity_user_id_the_token_carries_is_inserted_explicitly():
    cols, pks, fks = _schema()
    cols = [dict(c, i=1) if (c["t"], c["c"]) == ("AspNetUsers", "userId") else c for c in cols]
    g = {"tenant_cols": True, "owner_values": {"groupId": 4}, "grants": {"names": ["Admin"], "level": 6}}
    p = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}},
                  single_tenant=True, gates=g)
    sd = p["seed"]
    assert sd["owner_row"]["userId"] == 11 and sd["member"]["row"]["userId"] == 12
    users = [s for s in p["statements"] if "INSERT INTO [AspNetUsers]" in s]
    assert len(users) == 2 and all(s.startswith("SET IDENTITY_INSERT [AspNetUsers] ON; BEGIN TRY") for s in users)
    pairs = gates.ordered_claims([{"name": "name", "field": "Email"}, {"name": "iden", "field": "userId"}],
                                 sd["member"]["row"])
    assert pairs[1] == ("iden", "12")
    # every identity-keyed grant / join row carries its key (IDENTITY_INSERT needs it)
    for s in p["statements"]:
        if "IDENTITY_INSERT [MAS_DEF_Permissions] ON" in s or "IDENTITY_INSERT [MAS_EXT_Courses] ON" in s:
            assert "([Id]," in s
    # without gates the database still numbers it (as before)
    a = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}}, single_tenant=True)
    assert not any("IDENTITY_INSERT [AspNetUsers]" in s for s in a["statements"])


def test_the_derivation_is_told_which_gates_the_owner_passes():
    cols, pks, fks = _schema()
    g = {"tenant_cols": True, "grants": {"names": ["Admin"], "level": 6}, "allow_lists": ["Advisor:AllowedCompanyIds"]}
    p = seed.plan("sqlserver", cols, pks, fks, actors={"owner": {}, "member": {"name": "member"}},
                  single_tenant=True, gates=g)
    line = gates.owner_access(p["seed"])
    assert "IS in the allow-list(s) Advisor:AllowedCompanyIds" in line and "the member holds none" in line
    meta = {"secret": "x" * 32, "auth": {"claims": []}, "api_url": "http://127.0.0.1:47001"}
    _ctx, summary = jr.ctx_for({"seed": p["seed"], "roles": {}}, meta, None)
    assert summary["owner_access"] == line
    from v2.journey import spec
    assert '"owner_access"' in spec.SYSTEM
    assert gates.owner_access({}) == ""
