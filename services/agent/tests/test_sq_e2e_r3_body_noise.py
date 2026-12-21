"""sq-e2e-followalong r3: two PR-body/status noise fixes seen on acmeapp#135."""
from v2.orchestration import pr_contract_gate as g
from v2.orchestration import pr_how_to_use as h


def _fx():
    return {"corpus": "buildAcademySitePath HostResolverService", "routes": []}


def test_command_span_is_not_flagged():
    st = {"unverified": []}
    out = h.mark("Rebuild with `ng build` and run `npm run test:funnels` then `dotnet ef database update`.", _fx(), [], st)
    assert "not in the diff" not in out
    assert st["unverified"] == []


def test_unknown_name_still_flagged():
    st = {"unverified": []}
    out = h.mark("Call `missingThing()` and `buildAcademySitePath`.", _fx(), [], st)
    assert out.count("not in the diff") == 1
    assert st["unverified"] == ["missingThing()"]


def test_phrase_with_space_not_a_command_still_exact():
    st = {"unverified": []}
    h.mark("Open `thank you pane`.", _fx(), [], st)
    assert st["unverified"] == ["thank you pane"]


def test_not_verified_prefix_once():
    s = "Not verified: no calls to the project's other services found. Not a pass; check manually."
    assert g._not_verified(s) == s
    assert g._not_verified("1 call not tied") == "Not verified: 1 call not tied"
    assert g._not_verified("") == "Not verified: no call could be checked"
    assert len(g._not_verified("x" * 300)) == 140


# ── journey setup rules ───────────────────────────────
from v2.journey import spec as js  # noqa: E402

CHANGED = ["/f/:slug", "/f/:slug/:order"]
F7 = {"journeys": [
    {"id": "owner", "actor": "owner", "steps": [
        {"id": "owner-create-funnel", "kind": "ui", "page": "/admin/funnels/new",
         "fields": {"product": ["لأي منتج", "product"]}},
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels", "body": {"productId": "{seed.product_ids.0}"},
         "ui": {"page": "/admin/funnels/new", "fields": {"productId": ["product"]}}, "save": {"id": "$"}},
        {"id": "read", "kind": "api", "method": "GET", "path": "/v1/funnels", "save": {"slug": "$[0].slug"}}]},
    {"id": "visitor", "actor": "visitor", "after": "owner", "steps": [
        {"id": "BR-1-see", "kind": "ui", "page": "/f/{slug}/{order}", "fields": {"back": ["رجوع للأكاديمية"]}},
        {"id": "home", "kind": "ui", "page": "/", "fields": {"academyHome": ["home"]}}]}]}


def test_setup_as_api_strips_untouched_ui_and_keeps_changed_page_checks():
    out = js.setup_as_api(F7, CHANGED)
    o, v = out["journeys"]
    assert [s["id"] for s in o["steps"]] == ["create", "read"]
    assert "ui" not in o["steps"][0]
    assert [s["id"] for s in v["steps"]] == ["BR-1-see"]


def test_setup_as_api_noop_without_changed_pages():
    assert js.setup_as_api(F7, []) is F7
    assert js.setup_as_api(F7, None) is F7


def test_setup_as_api_keeps_ui_on_changed_admin_page():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "c", "kind": "api", "method": "POST", "path": "/v1/x", "ui": {"page": "/admin/x/new", "fields": {"a": ["A"]}}}]}]}
    assert "ui" in js.setup_as_api(sp, ["/admin/x/new"])["journeys"][0]["steps"][0]


def test_unseeded_first_item_read_rejected_before_any_write():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "read", "kind": "api", "method": "GET", "path": "/v1/funnels", "save": {"slug": "$[0].slug"}}]}]}
    errs = js.setup_problems(sp)
    assert len(errs) == 1 and js.UNSEEDED in errs[0]


def test_first_item_read_ok_after_write_or_on_seeded_list():
    assert js.setup_problems(F7) == []
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "p", "kind": "api", "method": "GET", "path": "/v1/products", "save": {"pid": "$.items[0].id"}}]}]}
    assert js.setup_problems(sp) == []


def test_ai_generation_setup_rejected_unless_changed():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "gen", "kind": "api", "method": "POST", "path": "/v1/ai/funnel/generate", "body": {}},
        {"id": "wait", "kind": "poll", "method": "GET", "path": "/v1/funnels/{id}/generation-status"}]}]}
    errs = js.setup_problems(sp)
    assert len(errs) == 2 and all(js.AI_SETUP in e for e in errs)
    assert js.setup_problems(sp, ["POST /v1/ai/funnel/generate", "GET /v1/funnels/{id}/generation-status"]) == []


def test_derive_repairs_setup_and_flag_off_keeps_old_behaviour():
    calls = []
    good = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels", "body": {}, "save": {"slug": "$.slug"}}]}]}
    bad = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "read", "kind": "api", "method": "GET", "path": "/v1/funnels", "save": {"slug": "$[0].slug"}}]}]}

    def llm(system, user):
        calls.append(user)
        return bad if len(calls) == 1 else good
    routes = [{"method": "GET", "path": "/v1/funnels"}, {"method": "POST", "path": "/v1/funnels"}]
    out = js.derive(["g"], "req", {"front": {"routes": []}}, routes, llm=llm, changed_pages=CHANGED)
    assert len(calls) == 2 and js.UNSEEDED in calls[1]
    assert out["problems"] == [] and out["journeys"][0]["steps"][0]["id"] == "create"
    calls.clear()
    out = js.derive(["g"], "req", {"front": {"routes": []}}, routes, llm=llm, changed_pages=CHANGED, setup_rules=False)
    assert len(calls) == 1 and out["journeys"][0]["steps"][0]["id"] == "read"


def test_tag_shield_survives_the_language_layer_own_tokens():
    """The language layer masks code spans as ⟦n⟧ and unmasks every ⟦n⟧ it sees — #135's <sub> footer came
    back as `app.acme.test`…`ng build`. The shield token is now a code span itself."""
    import asyncio
    import re

    async def fake_translate(text, lang):
        spans = []

        def _m(m):
            spans.append(m.group(0))
            return f"⟦{len(spans) - 1}⟧"
        masked = re.sub(r"`[^`\n]+`", _m, text)
        return re.sub(r"⟦(\d+)⟧", lambda m: spans[int(m.group(1))], masked.replace("Checked", "تم التحقق"))
    md = "## How to use\nRebuild with `ng build`, not `app.acme.test`.\n\n<sub>Checked against the diff.</sub>"
    out = asyncio.run(h.localize_md(md, "ar", translate=fake_translate))
    assert "<sub>تم التحقق against the diff.</sub>" in out
    assert out.count("`ng build`") == 1 and out.count("`app.acme.test`") == 1
    assert "⟦" not in out


F8 = {"journeys": [
    {"id": "owner", "actor": "owner", "steps": [
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels/academy-scoped", "body": {"productId": "{seed.product_ids.0}"},
         "save": {"funnelId": "$.id"}},
        {"id": "structure", "kind": "api", "method": "GET", "path": "/v1/funnels/{funnelId}/structure"}]},
    {"id": "visitor", "actor": "visitor", "after": "owner", "steps": [
        {"id": "see", "kind": "ui", "page": "/f/{funnelSlug}/{thankYouOrder}", "fields": {"b": ["x"]}}]}]}


def test_unsaved_placeholder_is_a_problem():
    errs = js.unsaved_problems(F8)
    assert len(errs) == 2 and all(js.UNSAVED in e for e in errs)
    assert errs[0].startswith("visitor/see: {funnelSlug}")


def test_saved_in_after_journey_and_seed_and_for_each_ok():
    ok = {"journeys": [
        {"id": "owner", "actor": "owner", "for_each": {"from": "GET /x"}, "steps": [
            {"id": "c", "kind": "api", "method": "POST", "path": "/v1/x/{t.key}", "body": {"p": "{seed.product_ids.0}"},
             "save": {"slug": "$.slug", "fs": "$.steps"}},
            {"id": "r", "kind": "api", "method": "GET", "path": "/v1/x/{slug}/{fs.0.order}"}]},
        {"id": "visitor", "actor": "visitor", "after": "owner", "steps": [
            {"id": "see", "kind": "ui", "page": "/f/{slug}/{fs.1.order}"}]},
        {"id": "other", "actor": "visitor", "steps": [{"id": "x", "kind": "walk", "start": "/f/{slug}"}]}]}
    errs = js.unsaved_problems(ok)
    assert errs == ["other/x: {slug} " + js.UNSAVED + errs[0].split(js.UNSAVED, 1)[1]]


def test_dot_index_first_item_read_also_unseeded():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "read", "kind": "api", "method": "GET", "path": "/v1/funnels", "save": {"slug": "$.0.slug"}}]}]}
    assert js.UNSEEDED in js.setup_problems(sp)[0]
    sp["journeys"][0]["steps"][0]["save"] = {"slug": "$.items.0.slug"}
    assert js.setup_problems(sp)
    sp["journeys"][0]["steps"][0]["save"] = {"slug": "$.slug"}
    assert js.setup_problems(sp) == []
