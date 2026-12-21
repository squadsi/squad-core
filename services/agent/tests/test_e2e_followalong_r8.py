"""sq-e2e-followalong r8 (2026-11-19, Alex approved): acmeapp#135 rerun f17 — general fixes, every tenant.
  - a route whose handler calls an AI / outside service lists it and the body field that skips it; setup sends that
    field, and a 5xx from such a call is "not checkable on the local copy", never a product failure

  - the PR body's spec-time acceptance criteria / business-rule rows are re-rendered in MSA on every journey run,
    the owner's quoted request untouched
Synthetic repos only.
"""
import asyncio
import json

from v2.journey import discover, seed, spec, verdict, walk
from v2.journey import outbound as ob
from v2.orchestration import pr_criteria_msa as pcm

HANDLER = """using MediatR;
namespace X.Features {
    public class AddStepHandler : IRequestHandler<AddStepCommand, StepResult>
    {
        private readonly DataContext _db;
        private readonly IWebsites _websites;
        private readonly IStepPageSeeder _seeder;
        public async Task<StepResult> Handle(AddStepCommand request, CancellationToken ct)
        {
            int pageId;
            if (request.pageId.HasValue && request.pageId.Value > 0) { pageId = request.pageId.Value; }
            else
            {
                if (!request.siteId.HasValue) throw new InvalidOperationException("siteId is required when pageId is not provided.");
                var page = await _websites.createPage(request.siteId.Value);
                pageId = page.Id;
            }
            if (!request.pageId.HasValue || request.pageId.Value <= 0)
            {
                try { await _seeder.SeedAsync(pageId); }
                catch { throw; }
            }
            return new StepResult();
        }
    }
}
"""
SEEDER = """namespace X.Services {
    public class StepPageSeeder : IStepPageSeeder
    {
        private readonly DataContext _db;
        private readonly IBlockComposer _composer;
        public async Task SeedAsync(int pageId) { await _composer.Compose(pageId); }
    }
}
"""
FAKE = """namespace X.Tests {
    public class FakeSeeder : IStepPageSeeder { private readonly DataContext _db; public Task SeedAsync(int p) => Task.CompletedTask; }
}
"""
COMPOSER = """namespace X.Services {
    public class BlockComposer : IBlockComposer
    {
        private readonly IAcmeAiClient _ai;
        public async Task Compose(int pageId) { await _ai.Complete("x"); }
    }
}
"""
WEBSITES = """namespace X.Services {
    public class Websites : IWebsites { private readonly DataContext _db; public Task createPage(int s) => null; }
}
"""
TEXTS = {"Tests/FakeSeeder.cs": FAKE, "Features/AddStepHandler.cs": HANDLER, "Services/StepPageSeeder.cs": SEEDER,
         "Services/BlockComposer.cs": COMPOSER, "Services/Websites.cs": WEBSITES}
ROUTES = [
    {"method": "POST", "path": "/v1/funnels/{funnelId}/steps", "body_type": "AddStepCommand",
     "body": ["stepType", "pageId", "siteId"]},
    {"method": "POST", "path": "/websites/webpage", "body": ["siteId", "pageName"], "answer": ["id"]},
    {"method": "POST", "path": "/websites/generate-page"},
    {"method": "POST", "path": "/v1/funnels/pages/{pageId}/versions"},
    {"method": "POST", "path": "/v1/funnels", "answer": ["id", "name", "type"]},
]


def test_handler_outbound_finds_the_ai_chain_and_the_skip_field():
    o = ob.handler_outbound(TEXTS, "AddStepCommand")
    assert o["outbound"] == "IStepPageSeeder.SeedAsync → IBlockComposer → IAcmeAiClient"
    assert o["outbound_skip"] == "pageId"          # the real implementation, not the test project's fake
    assert ob.chain(TEXTS, "IWebsites") == []      # a plain service is not "outside"


def test_skip_field_reads_if_and_else_guards():
    assert ob.skip_field("!request.pageId.HasValue || request.pageId.Value <= 0", "request", True) == "pageId"
    assert ob.skip_field("request.pageId.HasValue", "request", False) == "pageId"
    assert ob.skip_field("string.IsNullOrWhiteSpace(cmd.html)", "cmd", True) == "html"
    assert ob.skip_field("request.generate", "request", True) == ""
    assert ob.words("IAcmeAiClient") >= {"ai", "client"} and not ob.is_outside("IWebsites")


def test_annotate_adds_outbound_skip_and_plain_via_routes():
    routes = [dict(r) for r in ROUTES]
    assert ob.annotate(routes, TEXTS) == 1
    r = routes[0]
    assert r["outbound_skip"] == "pageId"
    assert r["outbound_via"] == ["POST /websites/webpage"]     # never generate-page, never …/{pageId}/versions


def test_spec_repairs_a_step_without_the_skip_field_softly_and_marks_it():
    routes = [dict(r) for r in ROUTES]
    ob.annotate(routes, TEXTS)
    rec = routes[0]
    bad = {"kind": "api", "id": "add", "method": "POST", "path": "/v1/funnels/{funnelId}/steps",
           "body": {"stepType": 6, "siteId": "{seed.site_id}"}}
    msg = spec.outbound_problem(bad, rec)
    assert spec.OUTBOUND_UNSKIPPED in msg and "pageId" in msg and "POST /websites/webpage" in msg
    assert spec.OUTBOUND_UNSKIPPED in spec.SOFT
    good = dict(bad, body={"stepType": 6, "pageId": "{pageId}"})
    assert spec.outbound_problem(good, rec) == ""
    doc = spec.mark_outbound({"journeys": [{"id": "o", "steps": [dict(bad), dict(good)]}]}, routes)
    s1, s2 = doc["journeys"][0]["steps"]
    assert s1["outbound"].startswith("IStepPageSeeder.SeedAsync") and s1["outbound_skip"] == "pageId"
    assert "outbound" not in s2
    view = spec.with_via([{"method": "POST", "path": "/v1/funnels/{funnelId}/steps", "outbound_via": ["POST /websites/webpage"]}],
                         routes)
    assert [v["path"] for v in view] == ["/v1/funnels/{funnelId}/steps", "/websites/webpage"]
    assert "outbound" in spec.SYSTEM and "outbound_skip" in spec.SYSTEM


def _ctx(answers):
    calls = []

    def http(m, p, b=None, auth=True):
        calls.append((m, p, b))
        for (mm, pp), v in answers.items():
            if mm == m and p.endswith(pp):
                return v
        return 200, {}
    c = walk.Ctx(api_url="http://x", http=http)
    return c, calls


def test_walk_marks_an_ai_5xx_unreachable_and_goes_on():
    c, calls = _ctx({("POST", "/v1/funnels"): (200, {"id": 1, "name": "f", "type": 1}),
                     ("POST", "/steps"): (500, {"error": "Magic Block generation failed for the ThankYou step after 2 attempts."}),
                     ("GET", "/publish-check"): (200, {"ok": True})})
    j = {"id": "owner", "actor": "owner", "steps": [
        {"kind": "api", "id": "create", "method": "POST", "path": "/v1/funnels", "body": {"name": "f"},
         "save": {"funnelId": "$.id"}, "expect": {"status": [200]}},
        {"kind": "api", "id": "add-step", "method": "POST", "path": "/v1/funnels/{funnelId}/steps",
         "body": {"stepType": 6}, "save": {"order": "$.order"}, "expect": {"status": [200]}},
        {"kind": "api", "id": "check", "method": "GET", "path": "/v1/funnels/{funnelId}/publish-check",
         "expect": {"status": [200]}},
        {"kind": "api", "id": "open", "method": "GET", "path": "/v1/funnels/{funnelId}/steps/{order}",
         "expect": {"status": [200]}}]}
    row = walk.run_row(j, None, c)
    assert row["ok"] is True
    ids = [u["id"] for u in row["unreachable"]]
    assert ids == ["add-step", "open"]
    assert "not checkable on the local copy" in row["steps"][1]["detail"]
    assert "needs order, which add-step could not create" in row["steps"][3]["detail"]
    assert [x[1] for x in calls] == ["/v1/funnels", "/v1/funnels/1/steps", "/v1/funnels/1/publish-check"]
    cell = verdict.table([row])
    assert "✅" in cell and "not checkable on the local copy" in cell and "\x60add-step\x60" in cell
    assert "لا يمكن التحقق منها على النسخة المحلية" in verdict.table_ar([row], {})


def test_walk_keeps_a_real_5xx_a_failure_and_an_all_unreachable_row_not_passed():
    c, _ = _ctx({("POST", "/x"): (500, {"error": "NullReferenceException"})})
    row = walk.run_row({"id": "o", "actor": "owner", "steps": [
        {"kind": "api", "id": "x", "method": "POST", "path": "/x", "body": {"a": 1}}]}, None, c)
    assert row["ok"] is False and row["failed_step"] == "x"
    c, _ = _ctx({("POST", "/x"): (500, {"error": "boom"})})
    row = walk.run_row({"id": "o", "actor": "owner", "steps": [
        {"kind": "api", "id": "x", "method": "POST", "path": "/x", "body": {"a": 1}, "outbound": "IAi.Run"}]}, None, c)
    assert row["ok"] is False and "not checkable on the local copy" in row["reason"]
    assert ob.unreachable_reason({}, 400, "openai") == ""          # a 4xx is the product's own answer


BODY = """> **⚠️ Draft — build not verified yet (مسودة — لم يُتحقَّق من البناء بعد)** · opened by SquadCode

> **Spec:** SQ-6ba35135 — _بصفحة الشكر بالفانل، زيد زر "رجوع للأكاديمية"_

## Original request

> بصفحة الشكر بالفانل، زيد زر "رجوع للأكاديمية" بيودّي عالصفحة الرئيسية

### Step 1 — إضافة زر

**Acceptance criteria**

- BR-1: the funnel thank-you page always shows a 'رجوع للأكاديمية' button, regardless of redirectUrl / hasNextStep
- Label comes from i18n key FUNNEL_RUNNER.BACK_TO_ACADEMY in both ar.json and en.json

**Risk:** LOW

## Acceptance criteria — delivery status

- [x] تظهر في صفحة الشكر بالفانل زر «رجوع للأكاديمية» بشكل ثابت.

---
**Acceptance criteria** (status \x60UNVERIFIED\x60 — listed for reviewer verification):

| # | Criterion | Status |
|---|---|---|
| 1 | الضغط على «رجوع للأكاديمية» لا يوجّه إلى النطاق الثابت القديم. | UNVERIFIED |

**Files changed:** see the tab."""


def test_criteria_lines_cover_the_three_lists_and_never_the_request():
    items = pcm.criteria_lines(BODY)
    texts = [t for _i, _p, t, _s in items]
    assert len(texts) == 4
    assert texts[0].startswith("BR-1:") and texts[2].startswith("تظهر") and texts[3].startswith("الضغط")
    assert not any("زيد" in t for t in texts)


def test_render_rewrites_in_msa_keeps_verbatim_and_is_idempotent():
    seen = []

    def llm(system, user):
        seen.append(user)
        return json.dumps({"lines": [
            "BR-1: تعرض صفحة الشكر في القمع دائمًا زرّ «رجوع للأكاديمية»، بصرف النظر عن redirectUrl / hasNextStep",
            "يأتي النص من المفتاح FUNNEL_RUNNER.BACK_TO_ACADEMY",          # drops ar.json / en.json → kept as is
            "يظهر في صفحة الشكر في القمع زرّ «رجوع للأكاديمية» بشكل ثابت.",
            "لا يوجّه الضغط على «رجوع للأكاديمية» إلى النطاق الثابت القديم."]}, ensure_ascii=False)
    new, st = pcm.render(BODY, "ar", llm=llm)
    assert "BR-1: تعرض صفحة الشكر في القمع" in new and "- [x] يظهر في صفحة الشكر في القمع زرّ" in new
    assert "| 1 | لا يوجّه الضغط على «رجوع للأكاديمية» إلى النطاق الثابت القديم. | UNVERIFIED |" in new
    assert "- Label comes from i18n key FUNNEL_RUNNER.BACK_TO_ACADEMY in both ar.json and en.json" in new
    assert "> بصفحة الشكر بالفانل، زيد زر" in new and "_بصفحة الشكر بالفانل، زيد زر" in new   # owner's words verbatim
    assert st["rewritten"] == 3 and st["kept"] == 1
    again, st2 = pcm.render(new, "ar", llm=llm)
    assert again == new and st2["skipped"] == "unchanged" and len(seen) == 1
    assert pcm.render(BODY, "en", llm=llm)[0] == BODY


def test_render_falls_back_to_fixups_when_the_model_fails():
    new, st = pcm.render(BODY, "ar", llm=lambda s, u: "not json")
    assert "- [x] تظهر في صفحة الشكر في القمع زر" in new and st["kept"] == 4


def test_refresh_patches_open_prs_only_for_arabic():
    class H:
        def __init__(self):
            self.patched = []

        def get(self, u, headers=None, timeout=0):
            return type("R", (), {"json": lambda s: {"state": "open", "body": BODY}})()

        def patch(self, u, headers=None, json=None, timeout=0):
            self.patched.append(json["body"])
    h = H()
    llm = lambda s, u: json.dumps({"lines": ["x"] * 4})     # noqa: E731 — fails the check → fix-ups only
    n = asyncio.run(pcm.refresh_for_prs("s", [{"url": "https://github.com/o/r/pull/1"}], "ar", llm=llm, http=h,
                                        hdr_for=lambda r: {"Authorization": "token t"}))
    assert n == 1 and "في القمع" in h.patched[0]
    assert asyncio.run(pcm.refresh_for_prs("s", [{"url": "https://github.com/o/r/pull/1"}], "en", llm=llm, http=h,
                                           hdr_for=lambda r: {})) == 0


def test_plan_claim_is_minted_from_the_code_plan_enum(tmp_path):
    (tmp_path / "Models").mkdir()
    (tmp_path / "Models" / "Subs.cs").write_text("namespace X { public enum SubscriptionPackage { TrainerMonthly = 1, "
                                                 "// legacy\n SchoolAnnually = 4, BusinessSubscription = 7 } "
                                                 "public enum Color { Red, Blue } }")
    vals = discover.plan_claim_values(str(tmp_path), ["user_id", "academy_id", "subscription"])
    assert vals == {"subscription": "BusinessSubscription"}
    assert discover.plan_claim_values(str(tmp_path), ["user_id", "email"]) == {}
    c = seed.claims_for(["user_id", "academy_id", "subscription"], {"tenant_id": 7, "user_id": 11}, "academ", values=vals)
    assert c == {"user_id": "11", "academy_id": "7", "subscription": "BusinessSubscription"}
    assert "subscription" not in seed.claims_for(["subscription"], {}, "academ")


def test_canonical_redirect_of_a_public_record_page_is_not_a_login_wall():
    assert walk.canonical_redirect("/f/academy-thanks-test/0", "http://127.0.0.1:47766/f/academy-thanks-test") == \
        "/f/academy-thanks-test"
    assert walk.canonical_redirect("/f/x/2", "http://h/login") == ""
    assert walk.canonical_redirect("/f/x", "http://h/f/x/0") == ""                 # deeper: not canonical
    assert walk.canonical_redirect("/account/orders/3", "http://h/account") == ""   # auth-ish segment

    calls = []

    def browser(req):
        calls.append(req)
        return {"found": {"backToAcademy": {"ok": True, "how": "button"}}, "redirected": "http://h/f/s",
                "error": "the owner page redirected to /f/s (local login not accepted)"}
    c = walk.Ctx(api_url="http://x", front_url="http://h", browser=browser)
    res = c.controls("/f/s/0", {"backToAcademy": ["رجوع للأكاديمية"]}, logged_in=False)
    assert res["backToAcademy"]["ok"] and "_error" not in res and "/f/s" in res["_note"]
    row = walk.run_row({"id": "v", "actor": "visitor", "steps": [
        {"kind": "ui", "id": "BR-1", "page": "/f/s/0", "fields": {"backToAcademy": ["رجوع للأكاديمية"]}}]}, None, c)
    assert row["ok"] and "opened as /f/s" in row["steps"][0]["detail"]
