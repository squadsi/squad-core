"""entry_trace: who reaches a localized fix site (route → clients → kind of user → fields sent).

Generic fixtures (not any tenant): a shared backend function guarded by an end-user rule is reached by an
admin screen and an end-user app; the admin request asks to change the admin action."""
from v2.agents.diagnosis import build_root_cause_hint
from v2.agents.diagnosis import entry_trace as E

BACKEND = {
    "Api/Controllers/OrdersController.cs": "\n".join([
        "namespace Shop.Controllers",
        "{",
        '    [Route("api/orders")]',
        "    public class OrdersController : ControllerBase",
        "    {",
        '        [HttpPost("refund")]',
        "        public async Task<IActionResult> Refund([FromBody] RefundInput input)",
        "        {",
        "            var r = await _orders.refundOrder(input);",
        "            return Ok(r);",
        "        }",
        '        [HttpPost("~/v1/my-refund")]',
        "        public async Task<IActionResult> MyRefund([FromBody] RefundInput input)",
        "        {",
        "            return Ok(await _orders.refundOrder(input));",
        "        }",
        "    }",
        "}",
    ]),
    "Services/OrderService.cs": "\n".join([
        "public class OrderService",
        "{",
        "    public async Task<string> refundOrder(RefundInput input)",
        "    {",
        "        return await issueRefund(input.orderId, input.amount);",
        "    }",
        "    private async Task<string> issueRefund(int orderId, double amount)",
        "    {",
        "        if (!await withinCustomerWindow(orderId))",
        '            throw new ArgumentException("Refund window has passed.");',
        '        return "ok";',
        "    }",
        "}",
    ]),
}
ADMIN_UI = {
    "src/app/core/services/orders.service.ts": "\n".join([
        "export class OrdersService {",
        "  refundManually(attrs: any) {",
        "    return this.http.post(this.apiUrl + '/api/orders/refund', attrs, this.jwt());",
        "  }",
        "}",
    ]),
    "src/app/views/orders/orders.component.ts": "\n".join([
        "export class OrdersComponent {",
        "  refund(row) {",
        "    var attrs = {",
        "      orderId: row.id,",
        "      amount: row.total,",
        "      issuedBy: this.profile.userId",
        "    }",
        "    this._orders.refundManually(attrs).subscribe(() => {});",
        "  }",
        "}",
    ]),
}
CUSTOMER_APP = {
    "src/app/orders/orders.api.ts": "\n".join([
        "export async function requestRefund(orderId) {",
        "  return http.post('/v1/my-refund', { orderId });",
        "}",
    ]),
}

RC = {"file": "Services/OrderService.cs", "line": 10, "symbol": "OrderService.issueRefund",
      "project_id": "p_api", "minimal_fix_target": "Remove the window check in issueRefund."}
ADMIN_REQUEST = "In the control panel, pressing refund shows 'Refund window has passed'; the admin must be able to refund anyway."


def _views():
    return [E.RepoView("p_api", "Backend API", files=BACKEND),
            E.RepoView("p_admin", "Admin Panel", files=ADMIN_UI),
            E.RepoView("p_app", "Customer mobile app", files=CUSTOMER_APP)]


def test_trace_climbs_to_routes_and_finds_each_client_with_its_kind_and_fields():
    et = E.trace(RC, _views()).to_dict()
    paths = {r["path"] for r in et["routes"]}
    assert paths == {"/api/orders/refund", "/v1/my-refund"}
    admin = [c for c in et["callers"] if c["project"] == "p_admin"]
    assert admin and admin[0]["actor"] == E.ADMIN
    assert admin[0]["sends"] == ["orderId", "amount", "issuedBy"]
    assert admin[0]["surface"]["file"] == "src/app/views/orders/orders.component.ts"
    app = [c for c in et["callers"] if c["project"] == "p_app"]
    assert app and app[0]["actor"] == E.END_USER
    assert et["actors"] == [E.ADMIN, E.END_USER]


def test_findings_name_the_requested_path_and_the_shared_target():
    et = E.trace(RC, _views()).to_dict()
    kinds = {f["kind"] for f in E.findings(et, ADMIN_REQUEST)}
    assert kinds == {"requested_surface_reaches", "shared_target"}


def test_request_about_a_surface_that_does_not_reach_the_code_is_flagged():
    et = E.trace(RC, [E.RepoView("p_api", "Backend API", files=BACKEND),
                      E.RepoView("p_app", "Customer mobile app", files=CUSTOMER_APP)]).to_dict()
    kinds = {f["kind"] for f in E.findings(et, ADMIN_REQUEST)}
    assert "requested_surface_not_traced" in kinds


def test_hint_carries_the_trace_and_the_rules():
    et = E.trace(RC, _views()).to_dict()
    rc = dict(RC, confidence=0.9, divergence="window rule blocks the admin refund", entry_trace=et,
              request_text=ADMIN_REQUEST)
    hint = build_root_cause_hint({"discovery_root_cause": rc})
    assert "WHO REACHES THIS CODE" in hint
    assert "POST /api/orders/refund" in hint
    assert "src/app/views/orders/orders.component.ts" in hint
    assert "shared by admin, end_user" in hint
    assert "IN THAT CALLER'S PROJECT" in hint


def test_no_trace_keeps_hint_unchanged():
    rc = dict(RC, confidence=0.9, divergence="x")
    assert "WHO REACHES" not in build_root_cause_hint({"discovery_root_cause": rc})


def test_backend_only_plan_reading_a_new_field_gets_a_todo_in_the_requested_caller():
    et = E.trace(RC, _views()).to_dict()
    spec = {"todos": [{"description": "Keep the check; skip it when the request body has a non-empty `overrideNote`.",
                       "project_ids": ["p_api"]}]}
    gaps = E.apply_caller_gaps(spec, et, ADMIN_REQUEST)
    assert [g["field"] for g in gaps] == ["overrideNote"]
    added = [t for t in spec["todos"] if t.get("added_by") == "caller_gap_guard"]
    assert [t["project_ids"] for t in added] == [["p_admin"]]   # only the surface the request is about
    assert "orders.component.ts" in added[0]["description"]


def test_no_gap_when_the_field_is_already_sent_or_a_caller_todo_exists():
    et = E.trace(RC, _views()).to_dict()
    sent = {"todos": [{"description": "Read `amount` from the request body.", "project_ids": ["p_api"]}]}
    assert E.caller_gaps(sent, et) == []
    covered = {"todos": [{"description": "Read `overrideNote` from the request body.", "project_ids": ["p_api"]},
                         {"description": "Send it from the screen.", "project_ids": ["p_admin"]}]}
    assert E.caller_gaps(covered, et) == []


def test_identifiers_in_prose_without_request_context_are_not_gaps():
    et = E.trace(RC, _views()).to_dict()
    spec = {"todos": [{"description": "Rename `issueRefund` to make it clearer.", "project_ids": ["p_api"]}]}
    assert E.caller_gaps(spec, et) == []


def test_untraceable_root_cause_is_none_and_never_raises():
    assert E.trace({"file": "nope.cs", "symbol": "x"}, _views()) is None
    assert E.trace({}, []) is None
    assert E.findings(None, "x") == []
    assert E.render_block(None) == ""
    assert E.apply_caller_gaps({"todos": []}, None) == []


def test_actor_and_request_words_are_generic():
    assert E.actor_of("Admin Panel") == E.ADMIN
    assert E.actor_of("newpanel") == E.ADMIN
    assert E.actor_of("Student Portal") == E.END_USER
    assert E.actor_of("nightly sync worker") == E.SYSTEM
    assert E.requested_actors("في لوحة التحكم لما بنضغط الزر") == {E.ADMIN}
    assert E.requested_actors("the learner cannot open the page") == {E.END_USER}


def test_python_and_express_routes_are_traced():
    files = {
        "api/routes.py": "\n".join([
            "@router.post('/invoices/void')",
            "async def void_invoice(body):",
            "    return await do_void(body)",
            "",
            "async def do_void(body):",
            "    raise ValueError('locked')",
        ]),
    }
    ui = {"web/admin/invoices.js": "\n".join([
        "function voidIt(id) {",
        "  return fetch('/invoices/void', {method: 'POST'});",
        "}",
    ])}
    et = E.trace({"file": "api/routes.py", "line": 6, "symbol": "do_void", "project_id": "a"},
                 [E.RepoView("a", "service", files=files), E.RepoView("b", "admin web", files=ui)]).to_dict()
    assert et["routes"][0]["path"] == "/invoices/void"
    assert et["callers"][0]["actor"] == E.ADMIN


def test_controller_action_with_the_same_name_as_the_service_method_is_traced():
    files = {
        "C/ItemsController.cs": "\n".join([
            '    [HttpPost("bulkclose")]',
            "    public async Task<IActionResult> closeMany([FromBody] Input i)",
            "    {",
            "        return Ok(await _svc.closeMany(i));",
            "    }",
        ]),
        "S/ItemService.cs": "\n".join([
            "    public async Task<int> closeMany(Input i)",
            "    {",
            "        return await closeOne(i.id);",
            "    }",
            "    public async Task<int> closeOne(int id)",
            "    {",
            '        throw new ArgumentException("locked");',
            "    }",
        ]),
    }
    et = E.trace({"file": "S/ItemService.cs", "line": 7, "symbol": "closeOne", "project_id": "a"},
                 [E.RepoView("a", "api", files=files)]).to_dict()
    assert [r["path"] for r in et["routes"]] == ["/bulkclose"]


def test_spec_generator_hook_derives_coverage_then_adds_the_caller_todo():
    et = E.trace(RC, _views()).to_dict()
    et["request"] = ADMIN_REQUEST
    parsed = {"todos": [{"description": "Skip the check when the request body has `overrideNote`.",
                         "project_ids": ["p_api"]}]}
    called = []
    E.post_parse(parsed, {"discovery_root_cause": {"file": "x", "entry_trace": et}}, lambda p, d: called.append(1))
    assert called == [1]
    assert [t["project_ids"] for t in parsed["todos"] if t.get("added_by")] == [["p_admin"]]
    # no trace → only coverage derivation, plan untouched
    plain = {"todos": [{"description": "x", "project_ids": ["p_api"]}]}
    E.post_parse(plain, {}, lambda p, d: called.append(2))
    assert called == [1, 2] and len(plain["todos"]) == 1
