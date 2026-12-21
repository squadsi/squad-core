"""sq-e2e-followalong (2026-11-18, owner approved 2026-11-18 03:54): two general gaps the
real-PR proof found in the journey derivation, fixed for every tenant:
  (a) run-to-run variance — validate() rejects an API step on a SERVICE route that changed_routes does
      not list for that service (setup reads / calls whose saved value a later step uses stay allowed);
      after the repair round such a step is dropped (the journey stays). An API step whose route's CODE
      answers the expected status for different outcomes must also check the answer ("$.<field>" or
      "!$.<field>").
  (b) body-field + expected-answer hints for Node (Express / Nest / Next, zod / class-validator) and
      Python (FastAPI / Pydantic, Flask, Django REST) routes, like C# has.
Synthetic repos only; no per-tenant code.
"""
import os

from v2.contracts import route_truth as rt
from v2.journey import hints, run, spec, walk


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


EXPRESS = """import { Router } from 'express';
import { z } from 'zod';
const LeadSchema = z.object({ email: z.string().email(), fullName: z.string(), funnelId: z.number() });
const router = Router();
router.post('/api/leads', async (req, res) => {
  const data = LeadSchema.parse(req.body);
  if (!data) return res.status(400).json({ message: 'email required' });
  if (await db.find(data.email)) return res.status(200).json({ message: 'Already subscribed' });
  res.status(200).json({ message: 'Subscribed' });
});
router.put('/api/leads/:id/status', async (req, res) => {
  const { status, note } = req.body;
  res.json({ ok: true });
});
export default router;
"""
NEST = """import { Controller, Post, Body } from '@nestjs/common';
@Controller('users')
export class UsersController {
  @Post('invite')
  invite(@Body() dto: InviteDto) {
    if (!dto.email) throw new BadRequestException('Email is required');
    throw new ConflictException('Already invited');
  }
}
"""
NEST_DTO = """export class InviteDto {
  @IsEmail()
  email!: string;
  @IsOptional() @IsString()
  academyId?: number;
}
"""
NEXT_APP = """import { NextResponse } from 'next/server';
export async function POST(req: Request) {
  const { funnelId, visitorId } = await req.json();
  if (!funnelId) return NextResponse.json({ error: 'funnel missing' }, { status: 400 });
  return NextResponse.json({ message: 'ok' });
}
"""
NEXT_PAGES = "export default function handler(req, res) { const plan = req.body.plan; res.status(201).json({ message: 'created' }); }\n"
FASTAPI = """from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
router = APIRouter()
class ItemIn(BaseModel):
    title: str
    price_cents: int = Field(alias="priceCents")
    tenant_id: int

@router.post('/items')
def create(item: ItemIn, db: Session = Depends(get_db)):
    if item.price_cents < 0:
        raise HTTPException(status_code=422, detail="price must be positive")
    raise HTTPException(404, "tenant not found")
"""
FLASK = """from flask import Blueprint, request, jsonify, abort
bp = Blueprint('x', __name__)
@bp.route('/login', methods=['POST'])
def login():
    data = request.get_json()
    email = data.get('email')
    pw = data['password']
    if not email:
        abort(400, 'email required')
    return jsonify(message='User Suspended'), 200

@bp.route('/logout', methods=['POST'])
def logout():
    return jsonify({"message": "bye"})
"""
DJ_URLS = "from django.urls import path\nfrom . import views\nurlpatterns = [path('orders/', views.OrderView.as_view())]\n"
DJ_VIEWS = """from rest_framework.views import APIView
class OrderView(APIView):
    def get(self, request):
        return Response({"detail": "list"})
    def post(self, request):
        s = OrderSerializer(data=request.data)
        if not s.is_valid():
            return Response({"detail": "invalid order"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "created"}, status=201)
"""
DJ_SER = """from rest_framework import serializers
class OrderSerializer(serializers.ModelSerializer):
    note = serializers.CharField(required=False)
    class Meta:
        model = Order
        fields = ["product", "quantity"]
"""


def _hint(files, method, path):
    r = next(x for x in rt.extract_facts(files)["routes"] if x["method"] == method and x["path"] == path)
    return hints.for_route(files, r)


# ── (b) Node ────────────────────────────────────────────────────────────────
def test_express_zod_body_and_same_status_answers():
    h = _hint({"src/routes/leads.ts": EXPRESS}, "POST", "/api/leads")
    assert h["body"] == ["email", "fullName", "funnelId"]
    assert {"status": 200, "says": "Already subscribed", "field": "message"} in h["responses"]
    assert {"status": 400, "says": "email required", "field": "message"} in h["responses"]
    assert _hint({"src/routes/leads.ts": EXPRESS}, "PUT", "/api/leads/{id}/status")["body"] == ["status", "note"]


def test_nest_body_dto_class_validator_and_exceptions():
    h = _hint({"src/users/users.controller.ts": NEST, "src/users/invite.dto.ts": NEST_DTO}, "POST", "/users/invite")
    assert h["body"] == ["email", "academyId"]
    assert {"status": 409, "says": "Already invited", "field": "message"} in h["responses"]


def test_next_app_router_and_pages_api():
    h = _hint({"app/api/thanks/route.ts": NEXT_APP}, "POST", "/api/thanks")
    assert h["body"] == ["funnelId", "visitorId"]
    assert {"status": 400, "says": "funnel missing", "field": "error"} in h["responses"]
    p = hints.for_route({"pages/api/sub.ts": NEXT_PAGES}, {"method": "POST", "path": "/api/sub", "file": "pages/api/sub.ts"})
    assert p["body"] == ["plan"] and p["responses"] == [{"status": 201, "says": "created", "field": "message"}]


# ── (b) Python ──────────────────────────────────────────────────────────────
def test_fastapi_pydantic_alias_and_http_exceptions():
    h = _hint({"app/main.py": FASTAPI}, "POST", "/items")
    assert h["body"] == ["title", "priceCents", "tenant_id"]
    assert {"status": 404, "says": "tenant not found", "field": "detail"} in h["responses"]


def test_flask_get_json_keys_and_jsonify_abort():
    h = _hint({"web/views.py": FLASK}, "POST", "/login")
    assert h["body"] == ["email", "password"]
    assert h["responses"] == [{"status": 400, "says": "email required", "field": "message"},
                              {"status": 200, "says": "User Suspended", "field": "message"}]


def test_django_rest_serializer_fields_per_verb():
    files = {"shop/urls.py": DJ_URLS, "shop/views.py": DJ_VIEWS, "shop/serializers.py": DJ_SER}
    h = hints.for_route(files, {"method": "POST", "path": "/orders/", "file": "shop/urls.py"})
    assert h["body"] == ["note", "product", "quantity"]
    assert {"status": 400, "says": "invalid order", "field": "detail"} in h["responses"]
    g = hints.for_route(files, {"method": "GET", "path": "/orders/", "file": "shop/urls.py"})
    assert "body" not in g and g["responses"] == [{"status": 200, "says": "list", "field": "detail"}]


def test_unknown_is_never_a_guess():
    assert hints.for_route({"a.ts": "export const x = 1;\n"}, {"method": "POST", "path": "/x", "file": "a.ts"}) == {}
    assert hints.for_route({}, {"method": "POST", "path": "/x", "file": "a.py"}) == {}


def test_annotate_bodies_gives_node_and_python_routes_body_tenant_and_answers(tmp_path):
    d = str(tmp_path / "api")
    _w(d, "src/users/users.controller.ts", NEST)
    _w(d, "src/users/invite.dto.ts", NEST_DTO)
    _w(d, "src/routes/leads.ts", EXPRESS)
    _w(d, "node_modules/x/index.js", "router.post('/api/leads', (req, res) => { const { junk } = req.body; });")
    routes = rt.extract_facts(rt.files_from_dir(d))["routes"]
    assert run.annotate_bodies(routes, d, "users invite leads") >= 2
    inv = next(r for r in routes if r["path"] == "/users/invite")
    assert inv["body"] == ["email", "academyId"] and inv["tenant_field"] == "academyId"
    assert any(x.get("says") == "Already invited" for x in inv["responses"])
    leads = next(r for r in routes if r["path"] == "/api/leads")
    assert "junk" not in leads["body"]
    py = str(tmp_path / "py")
    _w(py, "app/main.py", FASTAPI)
    proutes = rt.extract_facts(rt.files_from_dir(py))["routes"]
    run.annotate_bodies(proutes, py, "items")
    assert proutes[0]["body"] == ["title", "priceCents", "tenant_id"] and proutes[0]["tenant_field"] == "tenant_id"


def test_csharp_answers_now_name_their_field():
    t = '[HttpPost("loginv2")]\npublic IActionResult L([FromBody] UserDTO d) {\n if (x) return NotFound(new { message = "Not Found" });\n return Ok(new { Message = "User Suspended" });\n}\n'
    rs = run.action_responses(t, t.index("]") + 1)
    assert {"status": 404, "says": "Not Found", "field": "message"} in rs
    assert {"status": 200, "says": "User Suspended", "field": "message"} in rs


# ── (a) run-to-run variance ─────────────────────────────────────────────────
SSO = {"routes": [{"method": "POST", "path": "/Account/loginv2",
                   "responses": [{"status": 404, "says": "Not Found", "field": "message"},
                                 {"status": 200, "says": "User Suspended", "field": "message"}, {"status": 200}]},
                  {"method": "POST", "path": "/oauth/otp/request"}, {"method": "GET", "path": "/Account/reactivate"},
                  {"method": "POST", "path": "/oauth/session"}],
       "pages": []}
CH = ["sso POST /Account/loginv2"]


def _j(*steps, actor="visitor"):
    return {"journeys": [{"id": "j1", "actor": actor, "steps": list(steps)}]}


def test_a_neighbouring_flow_route_of_a_service_is_rejected():
    s = _j({"kind": "api", "id": "otp", "app": "sso", "method": "POST", "path": "/oauth/otp/request", "expect": {"status": [200]}})
    p = spec.validate(s, routes=[], services={"sso": SSO}, changed_routes=CH)
    assert len(p) == 1 and spec.OFF_CHANGE in p[0] and p[0].startswith("j1/otp:")
    # without changed_routes for that service: unchanged behaviour
    assert spec.validate(s, routes=[], services={"sso": SSO}, changed_routes=["POST /v1/x"]) == []


def test_setup_calls_on_other_service_routes_stay_allowed():
    get = {"kind": "api", "id": "re", "app": "sso", "method": "GET", "path": "/Account/reactivate"}
    sess = {"kind": "api", "id": "sess", "app": "sso", "method": "POST", "path": "/oauth/session", "save": {"sid": "$.id"}}
    use = {"kind": "api", "id": "login", "app": "sso", "method": "POST", "path": "/Account/loginv2",
           "body": {"session": "{sid}"}, "expect": {"status": [404], "$.message": ["Not Found"]}}
    assert spec.validate(_j(get, sess, use), routes=[], services={"sso": SSO}, changed_routes=CH) == []
    unused = {**sess, "save": {"nobody": "$.id"}}
    assert any(spec.OFF_CHANGE in x for x in spec.validate(_j(unused, use), routes=[], services={"sso": SSO}, changed_routes=CH))


def test_status_only_expect_is_rejected_when_the_code_answers_it_for_different_outcomes():
    weak = {"kind": "api", "id": "l", "app": "sso", "method": "POST", "path": "/Account/loginv2", "expect": {"status": [200]}}
    p = spec.validate(_j(weak), routes=[], services={"sso": SSO}, changed_routes=CH)
    assert len(p) == 1 and spec.WEAK_EXPECT in p[0] and '"$.message"' in p[0] and "User Suspended" in p[0]
    ok = {**weak, "expect": {"status": [200], "$.message": ["User Suspended"]}}
    neg = {**weak, "expect": {"status": [200], "!$.message": ["User Suspended"]}}
    one = {**weak, "expect": {"status": [404]}}      # 404 has one outcome: status is enough
    for s in (ok, neg, one):
        assert spec.validate(_j(s), routes=[], services={"sso": SSO}, changed_routes=CH) == [], s
    # back routes too
    back = [{"method": "POST", "path": "/api/leads", "responses": [{"status": 200, "says": "Already subscribed", "field": "message"},
                                                                   {"status": 200, "says": "Subscribed", "field": "message"}]}]
    b = _j({"kind": "api", "id": "lead", "method": "POST", "path": "/api/leads"})
    assert spec.WEAK_EXPECT in spec.validate(b, routes=back)[0]


def test_negative_expect_in_the_walk():
    assert walk._match({"message": "OTP sent"}, {"!$.message": ["User Suspended"]})
    assert not walk._match({"message": "user suspended"}, {"!$.message": ["User Suspended"]})
    assert walk._match({"message": "User Suspended"}, {"$.message": ["User Suspended"]})


def test_derive_drops_a_persistent_off_change_step_but_keeps_the_journey():
    calls = []

    def llm(system, user):
        calls.append(user)
        assert "never a route of a neighbouring flow" in system
        return _j({"kind": "api", "id": "login", "app": "sso", "method": "POST", "path": "/Account/loginv2",
                   "expect": {"status": [404], "$.message": ["Not Found"]}},
                  {"kind": "api", "id": "otp", "app": "sso", "method": "POST", "path": "/oauth/otp/request"})
    out = spec.derive(["unknown email rejected"], "login", {"front": {"routes": []}}, [], llm=llm,
                      services={"sso": SSO}, changed_routes=CH)
    assert len(calls) == 2 and "is not a route of this change" in calls[1]
    assert out["problems"] == [] and [s["id"] for s in out["journeys"][0]["steps"]] == ["login"]



# ── found by the follow-along (real request spec_750207b606b04b6a, acmeapp#135) ──────────
def test_csharp_body_types_give_enum_members_and_numbers(tmp_path):
    d = str(tmp_path / "api")
    _w(d, "Controllers/FunnelsController.cs", '''[ApiController][Route("v1/funnels")]
public class FunnelsController : ControllerBase {
    [HttpPost("academy-scoped")]
    public async Task<IActionResult> Create([FromBody] CreateFunnelCommand command) { return Ok(1); }
}''')
    _w(d, "Features/CreateFunnelCommand.cs", '''public class CreateFunnelCommand {
    public int? academyId { get; set; }
    public string name { get; set; } = "";
    public FunnelType type { get; set; } = FunnelType.CourseOffer;
    public int? productType { get; set; }
    public List<int> tags { get; set; }
}''')
    _w(d, "Models/Funnel.cs", "public enum FunnelType\n{\n    CourseOffer = 1, // first\n    LeadMagnet,\n    [Obsolete] Webinar = 5\n}\n")
    routes = rt.extract_facts(rt.files_from_dir(d))["routes"]
    run.annotate_bodies(routes, d, "funnels academy scoped")
    bt = routes[0]["body_types"]
    assert bt["type"] == "enum FunnelType — send the number: CourseOffer=1, LeadMagnet=2, Webinar=5"
    assert bt["productType"] == "integer" and bt["academyId"] == "integer" and bt["tags"] == "array of integer"
    assert "name" not in bt                                   # plain strings need no hint
    assert spec.relevant_routes(routes, "funnels academy scoped")[0]["body_types"] == bt
    assert "body_types" in spec.SYSTEM and "never a made-up string" in spec.SYSTEM
    _w(d, "Program.cs", "builder.Services.AddControllers().AddJsonOptions(o => o.JsonSerializerOptions.Converters.Add(new JsonStringEnumConverter()));")
    routes = rt.extract_facts(rt.files_from_dir(d))["routes"]
    run.annotate_bodies(routes, d, "funnels academy scoped")
    assert routes[0]["body_types"]["type"].startswith("enum FunnelType — send the name:")


def test_node_and_python_body_types():
    zod = EXPRESS.replace("funnelId: z.number() })", "funnelId: z.number(), stage: z.enum(['cold', 'warm']), vip: z.boolean() })")
    h = _hint({"src/routes/leads.ts": zod}, "POST", "/api/leads")
    assert h["body_types"] == {"funnelId": "number", "stage": "one of: cold, warm", "vip": "true/false"}
    dto = NEST_DTO + "export enum Tier { Free = 0, Pro }\nexport class X {}\n"
    dto = dto.replace("academyId?: number;", "academyId?: number;\n  tier!: Tier;")
    n = _hint({"src/users/users.controller.ts": NEST, "src/users/invite.dto.ts": dto}, "POST", "/users/invite")
    assert n["body_types"]["academyId"] == "number" and n["body_types"]["tier"] == "enum Tier — send one of: Free=0, Pro=1"
    fa = FASTAPI.replace("    tenant_id: int\n", "    tenant_id: int\n    kind: Literal['course', 'bundle']\n")
    p = _hint({"app/main.py": fa}, "POST", "/items")
    assert p["body_types"]["kind"] == "one of: course, bundle" and p["body_types"]["tenant_id"] == "integer"


def test_pr_body_translation_never_translates_html_tags():
    import asyncio

    from v2.orchestration import pr_how_to_use as h

    async def tr(text, lang):
        assert "<sub>" not in text and "`⟦T0⟧`" in text     # r3: a code-span token (the layer's own ⟦n⟧ collided)
        return text.replace("Checked against", "تم التحقق من")

    md = "## How to use\nSome prose.\n\n<sub>Checked against this PR's diff: 0 endpoint(s)</sub>"
    out = asyncio.run(h.localize_md(md, "ar", translate=tr))
    assert "<sub>تم التحقق من this PR's diff: 0 endpoint(s)</sub>" in out and out.startswith("## How to use\n")

    async def lossy(text, lang):
        return "<اشتراك>نص</sub>".replace("</sub>", "")      # the model dropped the placeholders
    out2 = asyncio.run(h.localize_md(md, "ar", translate=lossy))
    assert "<اشتراك>" not in out2 and "نص" in out2


def test_derivation_opens_a_post_payment_page_directly():
    assert "never by walking through the payment" in spec.SYSTEM and "/f/{slug}/{order}" in spec.SYSTEM



def test_journey_hold_never_quotes_an_unrelated_executor_command():
    from v2.orchestration import pr_ready_gate as g
    failed = {"cmd": "cd src && python3 - <<'E'", "lines": ["error TS2688: Cannot find type definition file for 'node'"]}
    s = g.sentences("https://github.com/o/app/pull/135", [{"kind": "journey_failed"}], failed)
    assert not any("What failed" in x for x in s)
    s2 = g.sentences("https://github.com/o/app/pull/135", [{"kind": "build_failed"}], failed)
    assert any("What failed" in x for x in s2)


def test_how_to_use_grounds_names_against_the_changed_files_head_text():
    import asyncio

    from v2.orchestration import pr_how_to_use as h

    async def llm(system, user):
        return {"summary": "Adds a button.", "verify": ["Open a funnel without \u0060redirectUrl\u0060 and check \u0060goNext()\u0060."]}
    files = [{"filename": "src/a.component.ts", "status": "modified", "patch": "+  backToAcademy() {}"}]
    md, _short, stats = asyncio.run(h.build(spec={}, steps=[], files=files, call_llm=llm))
    assert "redirectUrl" in " ".join(stats.get("unverified") or []) or "⚠️" in md
    md2, _s2, st2 = asyncio.run(h.build(spec={}, steps=[], files=files, call_llm=llm,
                                        head_text="if (redirectUrl) {} this.goNext();"))
    assert not (st2.get("unverified") or []) and "⚠️" not in md2


# ── G6 (rerun f1 of the real request): an owner action modelled on a route no page sends ──────────────────────
def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _front_with_calls(tmp_path):
    f = str(tmp_path / "web")
    _w(f, "src/app/app.routes.ts", """
import { Routes } from '@angular/router';
export const routes: Routes = [
  { path: 'admin/funnels/new', loadComponent: () => import('./views/admin/funnel-new/funnel-new.component').then(m => m.FunnelNewComponent) },
  { path: 'admin/funnels/:id', loadComponent: () => import('./views/admin/funnel-edit/funnel-edit.component').then(m => m.FunnelEditComponent) },
  { path: 'f/:slug', loadComponent: () => import('./views/public/runner/runner.component').then(m => m.RunnerComponent) },
];
""")
    _w(f, "src/app/views/admin/funnel-new/funnel-new.component.ts",
       "@Component({selector: 'app-funnel-new', template: '<form></form>'})\nexport class FunnelNewComponent {\n"
       "  create(b: any) { return this.http.post(`${environment.API}/v1/funnels`, b); }\n}\n")
    _w(f, "src/app/views/admin/funnel-edit/funnel-edit.component.ts",
       "@Component({selector: 'app-funnel-edit', template: '<div></div>'})\nexport class FunnelEditComponent {\n"
       "  publish(id: number) { return this.http.patch(`${environment.API}/v1/funnels/${id}/status`, {}); }\n}\n")
    _w(f, "src/app/views/public/runner/runner.component.ts",
       "@Component({selector: 'app-runner', template: '<div></div>'})\nexport class RunnerComponent {}\n")
    return f


def test_write_routes_carry_the_front_pages_that_really_send_them(tmp_path):
    f = _front_with_calls(tmp_path)
    routes = [{"method": "POST", "path": "/v1/funnels"}, {"method": "POST", "path": "/v1/funnels/academy-scoped"},
              {"method": "PATCH", "path": "/v1/funnels/{id}/status"}, {"method": "GET", "path": "/v1/funnels"}]
    assert run.front_call_pages(f, routes) >= 1
    by = {(r["method"], r["path"]): r for r in routes}
    assert by[("POST", "/v1/funnels")]["ui_pages"] == ["/admin/funnels/new"]
    assert by[("POST", "/v1/funnels/academy-scoped")]["ui_pages"] == []          # no page sends it
    assert "ui_pages" not in by[("GET", "/v1/funnels")]                            # reads are not owner actions
    assert run.front_call_pages(str(tmp_path / "nothing"), [{"method": "POST", "path": "/x"}]) == 0


def _owner(page, path="/v1/funnels/academy-scoped"):
    return {"journeys": [{"id": "own", "actor": "owner", "steps": [
        {"kind": "api", "id": "create", "method": "POST", "path": path, "body": {"type": 1},
         "ui": {"page": page, "fields": {"productId": ["المنتج", "product"]}}, "expect": {"status": [200, 201]}}]}]}


ROUTES_G6 = [{"method": "POST", "path": "/v1/funnels", "ui_pages": ["/admin/funnels/new", "/admin/funnels/:id"]},
             {"method": "POST", "path": "/v1/funnels/academy-scoped", "ui_pages": []},
             {"method": "POST", "path": "/v1/other"}]


def test_an_owner_action_on_a_page_that_does_not_send_that_call_is_rejected():
    p = spec.validate(_owner("/admin/funnels/new"), routes=ROUTES_G6)
    assert len(p) == 1 and spec.UI_PAGE_MISMATCH in p[0] and "no page of the front sends it" in p[0]
    p = spec.validate(_owner("/admin/courses", "/v1/funnels"), routes=ROUTES_G6)
    assert len(p) == 1 and "/admin/funnels/new" in p[0]
    assert spec.validate(_owner("/admin/funnels/new", "/v1/funnels"), routes=ROUTES_G6) == []
    assert spec.validate(_owner("/admin/funnels/{funnel_id}", "/v1/funnels"), routes=ROUTES_G6) == []   # :id == {x}
    assert spec.validate(_owner("/admin/x", "/v1/other"), routes=ROUTES_G6) == []      # unknown pages: no check
    assert spec.validate(_owner("/admin/funnels/new"), routes=ROUTES_G6, strict=False) == []          # flag off


def test_derive_keeps_the_call_without_its_ui_when_the_repair_still_names_a_wrong_page():
    bad = _owner("/admin/funnels/new")
    seen = []

    def llm(system, u):
        seen.append(u)
        return bad
    out = spec.derive(["owner creates a funnel"], "funnel", {"front": {"routes": []}}, ROUTES_G6, llm=llm)
    assert len(seen) == 2 and spec.UI_PAGE_MISMATCH in seen[1]
    st = out["journeys"][0]["steps"][0]
    assert out["problems"] == [] and "ui" not in st and st["path"] == "/v1/funnels/academy-scoped"


def test_relevant_routes_pass_ui_pages_to_the_derivation():
    rr = spec.relevant_routes(ROUTES_G6, "funnels", None)
    assert any(r.get("ui_pages") == ["/admin/funnels/new", "/admin/funnels/:id"] for r in rr)
    assert "ui_pages" in spec.SYSTEM



def test_a_call_written_in_a_shared_service_belongs_to_the_pages_that_call_that_method(tmp_path):
    f = str(tmp_path / "web")
    _w(f, "src/app/app.routes.ts", """
import { Routes } from '@angular/router';
export const routes: Routes = [
  { path: 'admin/funnels/templates', loadComponent: () => import('./views/store/store.component').then(m => m.StoreComponent) },
  { path: 'admin/funnels/templates/:key', loadComponent: () => import('./views/details/details.component').then(m => m.DetailsComponent) },
];
""")
    _w(f, "src/app/services/funnel.service.ts", """import { HttpClient } from '@angular/common/http';
@Injectable({ providedIn: 'root' })
export class FunnelService {
  private base = `${environment.API}/v1/funnels`;
  constructor(private http: HttpClient) {}
  list() { return this.http.get(`${environment.API}/v1/funnels/templates`); }

  /** Create a funnel pre-seeded with template steps. */
  createFromTemplate(payload: any): Observable<number> {
    return this.http.post<number>(`${environment.API}/v1/funnels/from-template`, payload);
  }
}
""")
    _w(f, "src/app/views/store/store.component.ts",
       "import { FunnelService } from '../../services/funnel.service';\n"
       "@Component({selector: 'app-store', template: '<div></div>'})\nexport class StoreComponent {\n"
       "  constructor(private api: FunnelService) {}\n  load() { return this.api.list(); }\n}\n")
    _w(f, "src/app/views/details/details.component.ts",
       "import { FunnelService } from '../../services/funnel.service';\n"
       "@Component({selector: 'app-details', template: '<div></div>'})\nexport class DetailsComponent {\n"
       "  constructor(private api: FunnelService) {}\n  create() { this.api\n    .createFromTemplate({ templateKey: 'x' }).subscribe(); }\n}\n")
    _w(f, "src/app/views/details/details.component.spec.ts", "api.createFromTemplate.and.returnValue(of(1)); // FunnelService\n")
    routes = [{"method": "POST", "path": "/v1/funnels/from-template"}]
    assert run.front_call_pages(f, routes) == 1
    assert routes[0]["ui_pages"] == ["/admin/funnels/templates/:key"]       # not the list page that imports the service
    assert run._enclosing_method("class A {\n  createFromTemplate(p: X): Y {\n    if (x) {\n      return post();", 4) == "createFromTemplate"
    p = spec.validate(_owner("/admin/funnels/templates", "/v1/funnels/from-template"), routes=routes)
    assert len(p) == 1 and "/admin/funnels/templates/:key" in p[0]
    assert spec.validate(_owner("/admin/funnels/templates/{key}", "/v1/funnels/from-template"), routes=routes) == []
