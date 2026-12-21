"""sq-e2e-followalong r9 (acmeapp#135 rerun f20): the visitor opened an UNPUBLISHED funnel (the owner journey
never called its publish route) at a guessed step order; the hold wrapped «logged-out» and half a URL in code; the
visual check called a canonical /f/<slug>/0 → /f/<slug> redirect a refused login."""
from v2 import pr_text_verbatim as pvt
from v2.journey import publish as pub
from v2.journey import spec as js
from v2.journey import visual as vis

CTRL = '''
    [Route("v1/funnels")]
    public class FunnelsController : ControllerBase {
        [HttpPatch("{funnelId:int}/steps/{stepId:int}/items/{itemId:int}")]
        public async Task<IActionResult> UpdateItem(int funnelId, int stepId, int itemId, [FromBody] UpdateItem c) { }
        [HttpGet("{funnelId}/publish-check")]
        public async Task<IActionResult> PublishCheck(int funnelId) { }
        [HttpPatch("{funnelId}/status")]
        public async Task<IActionResult> PublishFunnel(int funnelId, [FromQuery] bool publish)
        {
            var command = new PublishFunnelCommand { funnelId = funnelId, publish = publish };
            return Ok(await _mediator.Send(command));
        }
        [HttpPost("{funnelId}/unpublish")]
        public async Task<IActionResult> UnpublishFunnel(int funnelId) { }
    }
'''
F = "ACA.API/Controllers/FunnelsController.cs"


def _routes():
    rr = [{"method": "POST", "path": "/v1/funnels", "file": F, "answer": ["id", "name", "type"]},
          {"method": "POST", "path": "/v1/funnels/{funnelId}/steps", "file": F, "body": ["stepType", "pageId", "order"],
           "answer": ["stepId", "funnelId", "pageId", "stepType", "order"]},
          {"method": "PATCH", "path": "/v1/funnels/{funnelId}/status", "file": F},
          {"method": "GET", "path": "/v1/funnels/{funnelId}/publish-check", "file": F},
          {"method": "POST", "path": "/v1/funnels/{funnelId}/unpublish", "file": F},
          {"method": "PATCH", "path": "/v1/funnels/{funnelId}/steps/{stepId}/items/{itemId}", "file": F}]
    pub.annotate(rr, {F: CTRL})
    return rr


def _spec(page="/f/{slug}/1", publish=False):
    owner = [{"kind": "api", "id": "create", "method": "POST", "path": "/v1/funnels", "body": {"slug": "s"},
              "save": {"funnelId": "$.id", "slug": "$.slug"}},
             {"kind": "api", "id": "add-step", "method": "POST", "path": "/v1/funnels/{funnelId}/steps",
              "body": {"stepType": 5, "pageId": 3}}]
    if publish:
        owner.append({"kind": "api", "id": "pub", "method": "PATCH", "path": "/v1/funnels/{funnelId}/status"})
    return {"journeys": [{"id": "owner-x", "actor": "owner", "steps": owner},
                         {"id": "visitor-x", "actor": "visitor", "after": "owner-x",
                          "steps": [{"kind": "ui", "id": "BR-1-x", "page": page, "fields": {"b": ["رجوع"]}}]}]}


FRONTS = ["f/:slug", "f/:slug/:order", "admin/funnels/new"]


def test_publish_route_found_from_code_with_its_query():
    rr = {f"{r['method']} {r['path']}": r for r in _routes()}
    assert rr["PATCH /v1/funnels/{funnelId}/status"]["publishes"] is True
    assert rr["PATCH /v1/funnels/{funnelId}/status"]["publish_query"] == "publish=true"
    assert not rr["POST /v1/funnels/{funnelId}/unpublish"].get("publishes")
    assert not rr["GET /v1/funnels/{funnelId}/publish-check"].get("publishes")
    assert not rr["PATCH /v1/funnels/{funnelId}/steps/{stepId}/items/{itemId}"].get("publishes")


def test_path_word_marks_node_publish_route():
    rr = [{"method": "POST", "path": "/api/pages/:id/publish", "file": "src/routes/pages.ts"},
          {"method": "POST", "path": "/api/pages/:id/unpublish", "file": "src/routes/pages.ts"}]
    assert pub.annotate(rr, {}) == 1 and rr[0]["publishes"] and not rr[1].get("publishes")


def test_visitor_page_without_owner_publish_goes_back_for_repair():
    p = pub.problems(_spec(), _routes())
    assert len(p) == 1 and pub.NOT_PUBLISHED in p[0] and p[0].startswith("owner-x/")
    assert "PATCH /v1/funnels/{funnelId}/status?publish=true" in p[0]


def test_publish_without_its_query_is_a_problem_and_owner_publish_passes():
    p = pub.problems(_spec(publish=True), _routes())
    assert len(p) == 1 and "without \"?publish=true\"" in p[0]
    s = _spec(publish=True)
    s["journeys"][0]["steps"][-1]["path"] += "?publish=true"
    assert pub.problems(s, _routes()) == []


def test_guessed_order_is_flagged_and_saved_value_is_not():
    g = pub.guessed(_spec(), FRONTS)
    assert len(g) == 1 and pub.GUESSED in g[0] and ":order" in g[0]
    assert pub.guessed(_spec(page="/f/{slug}/{order}"), FRONTS) == []
    assert pub.guessed(_spec(page="/f/{slug}"), FRONTS) == []
    assert pub.guessed(_spec(page="/f/demo/1"), FRONTS) == []       # no record value read: not this rule


def test_repair_saves_order_from_the_add_step_answer_and_appends_publish():
    s = pub.repair(_spec(), _routes(), FRONTS, js.route_record)
    owner, visitor = s["journeys"]
    assert owner["steps"][1]["save"] == {"order": "$.order"}
    assert visitor["steps"][0]["page"] == "/f/{slug}/{order}"
    last = owner["steps"][-1]
    assert (last["method"], last["path"]) == ("PATCH", "/v1/funnels/{funnelId}/status?publish=true")
    assert pub.problems(s, _routes()) == [] and pub.guessed(s, FRONTS) == []


def test_derive_repairs_and_keeps_both_journeys():
    calls = []

    def llm(system, user):
        calls.append(user)
        return _spec()
    out = js.derive(["thank-you button"], "add a back button on the funnel thank-you page", {"front": {"routes": FRONTS}},
                    _routes(), llm=llm, publish_rule=True)
    assert len(calls) == 2 and "never publishes" in calls[1] and "fixed value" in calls[1]
    ids = [j["id"] for j in out["journeys"]]
    assert ids == ["owner-x", "visitor-x"]
    assert out["journeys"][0]["steps"][-1]["path"].endswith("/status?publish=true")
    assert out["journeys"][1]["steps"][0]["page"] == "/f/{slug}/{order}"


def test_derive_rule_off_leaves_spec_alone():
    out = js.derive(["g"], "r", {"front": {"routes": FRONTS}}, _routes(), llm=lambda s, u: _spec(), publish_rule=False)
    assert out["journeys"][1]["steps"][0]["page"] == "/f/{slug}/1"
    assert len(out["journeys"][0]["steps"]) == 2


def test_system_prompt_names_publish_and_saved_order():
    assert "\"publishes\"" in js.SYSTEM and "NEVER guessed" in js.SYSTEM


def test_hold_keeps_urls_whole_and_english_compounds_as_prose():
    out = pvt.protect_detail("BR-1-thank-you: page /f/a-b/0 could not be checked: the page redirected a logged-out "
                             "visitor to http://127.0.0.1:47766/f/academy-thanks-test")
    assert "`http://127.0.0.1:47766/f/academy-thanks-test`" in out
    assert "a logged-out visitor" in out and "`logged-out`" not in out
    assert "`BR-1-thank-you`" in out
    assert "`owner-setup-funnel`" in pvt.protect_detail("owner-setup-funnel failed")


def test_msa_fixups_ui_ci_repository():
    out = pvt._fix_line("لا يوجد عنصر تحكم UI لـ زر، ولا يحتوي هذا الـ repository على فحوصات (فحص CI يعمل)")
    assert "UI" not in out and "repository" not in out and " CI" not in out
    assert "عنصر تحكم في الواجهة" in out and "المستودع" in out and "فحص التكامل المستمر" in out


def test_visual_canonical_redirect_is_reviewed_not_called_a_refused_login():
    shot = {"path": "/f/t/0", "viewport": "desktop", "side": "after", "redirected": "http://127.0.0.1:1/f/t",
            "png_b64": "aGk="}
    seen = {}

    def call(model, prompt, imgs):
        seen["prompt"] = prompt
        return '{"verdict": "pass", "summary": "ok", "findings": [], "does_what_asked": "yes"}', 1, 1
    rec = {"routes": [{"path": "/f/t/0"}], "shots": [shot, {**shot, "side": "before"}]}
    vis.review(rec, request_text="r", goals=[], call=call)
    assert "prompt" in seen and "own shorter address" in seen["prompt"]
    assert "local login" not in seen["prompt"]


def test_visual_other_redirect_wording():
    shot = {"path": "/admin/x", "viewport": "desktop", "side": "after", "redirected": "http://h/home", "png_b64": "aGk="}
    rec = {"routes": [{"path": "/admin/x"}], "shots": [shot, {**shot, "side": "before"}]}
    vis.review(rec, request_text="r", goals=[], call=lambda *a: ("{}", 0, 0))
    assert "redirected to http://h/home" in rec["pages"][0]["summary"]
    assert "local login" not in rec["pages"][0]["summary"]
    shot2 = {**shot, "redirected": "http://h/login?next=/admin/x"}
    rec2 = {"routes": [{"path": "/admin/x"}], "shots": [shot2, {**shot2, "side": "before"}]}
    vis.review(rec2, request_text="r", goals=[], call=lambda *a: ("{}", 0, 0))
    assert "local login was not accepted" in rec2["pages"][0]["summary"]


VALIDATOR = '''
    public class PublishFunnelHandler : IRequestHandler<PublishFunnelCommand, PublishFunnelResult> {
        public async Task<PublishFunnelResult> Handle(PublishFunnelCommand request, CancellationToken ct) {
            var errors = FunnelPublishValidator.Validate(funnel, funnel.steps);
        }
    }
'''
RULES = '''
    public static class FunnelPublishValidator
    {
        public static List<FunnelPublishError> Validate(ACA_FUN_Funnel funnel, IEnumerable<ACA_FUN_Step> steps)
        {
            if (string.IsNullOrWhiteSpace(funnel.name))
                errors.Add(new FunnelPublishError { rule = "name_required", message = "Funnel needs a name." });
            switch (funnel.type)
            {
                case FunnelType.CourseOffer:
                case FunnelType.DigitalProduct:
                    RequireCheckout(stepList, errors);
                    break;
                case FunnelType.LeadMagnet:
                    RequireOptIn(stepList, errors);
                    errors.Add(new FunnelPublishError { message = "Set the file URL." });
                    break;
            }
            return errors;
        }
        private static void RequireCheckout(List<ACA_FUN_Step> steps, List<FunnelPublishError> errors)
        {
            errors.Add(new FunnelPublishError { message = "This funnel type needs a Checkout step." });
        }
        private static void RequireOptIn(List<ACA_FUN_Step> steps, List<FunnelPublishError> errors)
        {
            errors.Add(new FunnelPublishError { message = "This funnel type needs an Opt-In step." });
        }
    }
'''


def test_publish_rules_from_the_validators_its_handler_calls():
    texts = {F: CTRL, "H/PublishFunnelHandler.cs": VALIDATOR, "S/FunnelPublishValidator.cs": RULES}
    rr = [{"method": "PATCH", "path": "/v1/funnels/{funnelId}/status", "file": F}]
    pub.annotate(rr, texts)
    req = rr[0]["publish_requires"]
    assert req[0] == "name_required — Funnel needs a name."      # + the rule code
    assert "LeadMagnet: Set the file URL." in req
    assert "CourseOffer/DigitalProduct: This funnel type needs a Checkout step." in req
    assert "LeadMagnet: This funnel type needs an Opt-In step." in req
    s = _spec()
    p = pub.problems(s, rr + [{"method": "POST", "path": "/v1/funnels"}])
    assert p and "rules it checks first" in p[0] and "LeadMagnet: Set the file URL." in p[0]


def test_msa_fixups_hold_gender_and_ci():
    out = pvt._fix_line("طلب الدمج `acmeapp#135` تبقى مسودة؛ لأن فحص بناء معطّل (أما CI الخاص به فيعمل فقط مع main)")
    assert "يبقى مسودة" in out and "تبقى" not in out
    assert "فحص البناء معطّل" in out and "أما التكامل المستمر الخاص به" in out
    assert "`acmeapp#135`" in out


def test_echo_expectation_of_a_sent_value_is_dropped():
    s = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"kind": "api", "id": "c", "method": "POST", "path": "/v1/funnels", "body": {"type": 1, "name": "x"},
         "expect": {"status": [200], "$.type": [1], "$.id": [5]}},
        {"kind": "api", "id": "p", "method": "PATCH", "path": "/v1/funnels/{id}/status?publish=true",
         "expect": {"status": [200], "$.status": ["published"]}}]}]}
    out = js.drop_echo_expect(s)
    assert out["journeys"][0]["steps"][0]["expect"] == {"status": [200], "$.id": [5]}
    assert out["journeys"][0]["steps"][1]["expect"] == {"status": [200], "$.status": ["published"]}
    assert s["journeys"][0]["steps"][0]["expect"]["$.type"] == [1]        # pure


def test_derive_drops_echo_expectations():
    sp = _spec(page="/f/{slug}/{order}", publish=True)
    sp["journeys"][0]["steps"][0]["expect"] = {"status": [200], "$.slug": ["s"]}
    out = js.derive(["g"], "r", {"front": {"routes": FRONTS}}, _routes(), llm=lambda a, b: sp, publish_rule=False)
    assert out["journeys"][0]["steps"][0]["expect"] == {"status": [200]}
