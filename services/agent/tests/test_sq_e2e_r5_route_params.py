"""sq-e2e r5 (acmeapp#135 rerun f9): route-template params in journey steps become plain placeholders."""
from v2.journey import spec as js

F9 = {"journeys": [
    {"id": "owner", "actor": "owner", "for_each": {"from": "GET /v1/items/{kind:alpha}"}, "steps": [
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels/academy-scoped",
         "body": {"note": "{x:y} stays"}, "save": {"funnelId": "$.id", "slug": "$.slug"}},
        {"id": "structure", "kind": "api", "method": "GET", "path": "/v1/funnels/{funnelId:int}/structure"},
        {"id": "check", "kind": "api", "method": "GET", "path": "/v1/funnels/{funnelId}/publish-check",
         "ui": {"page": "/admin/funnels/{funnelId:int}/edit"}}]},
    {"id": "visitor", "actor": "visitor", "after": "owner", "steps": [
        {"id": "see", "kind": "ui", "page": "/f/{slug}/{order?}"},
        {"id": "walk", "kind": "walk", "start": "/f/{*slug}"}]}]}


def test_route_params_become_plain_placeholders():
    out = js.route_params(F9)
    o, v = out["journeys"]
    assert o["steps"][1]["path"] == "/v1/funnels/{funnelId}/structure"
    assert o["steps"][2]["ui"]["page"] == "/admin/funnels/{funnelId}/edit"
    assert o["for_each"]["from"] == "GET /v1/items/{kind}"
    assert v["steps"][0]["page"] == "/f/{slug}/{order}"
    assert v["steps"][1]["start"] == "/f/{slug}"
    assert o["steps"][0]["body"] == {"note": "{x:y} stays"}       # bodies untouched
    assert F9["journeys"][0]["steps"][1]["path"].endswith("{funnelId:int}/structure")   # pure


def test_route_params_then_interpolate_fills_saved_value():
    p = js.route_params(F9)["journeys"][0]["steps"][1]["path"]
    assert js.interpolate(p, {"funnelId": 42}) == "/v1/funnels/42/structure"


def test_route_params_keeps_dotted_and_plain_placeholders():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "a", "kind": "api", "method": "GET", "path": "/v1/p/{seed.product_ids.0}/{t.key}/{id}"}]}]}
    assert js.route_params(sp)["journeys"][0]["steps"][0]["path"] == "/v1/p/{seed.product_ids.0}/{t.key}/{id}"


def test_route_params_noop_on_bad_spec():
    assert js.route_params({}) == {}
    assert js.route_params({"journeys": None}) == {"journeys": None}


def test_unsaved_check_sees_constrained_param_after_normalising():
    bad = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "s", "kind": "api", "method": "GET", "path": "/v1/funnels/{funnelId:int}/structure"}]}]}
    assert any(js.UNSAVED in e for e in js.unsaved_problems(js.route_params(bad)))


def _derive(plain):
    calls = []

    def llm(system, user):
        calls.append(user)
        return {"journeys": [{"id": "o", "actor": "owner", "steps": [
            {"id": "c", "kind": "api", "method": "POST", "path": "/v1/funnels", "save": {"funnelId": "$.id"},
             "expect": {"status": [200]}},
            {"id": "s", "kind": "api", "method": "GET", "path": "/v1/funnels/{funnelId:int}/structure",
             "expect": {"status": [200]}}]}]}
    routes = [{"method": "POST", "path": "/v1/funnels"}, {"method": "GET", "path": "/v1/funnels/{funnelId:int}/structure"}]
    return js.derive(["see structure"], "funnel structure", {"front": {"routes": []}}, routes, llm=llm,
                     strict=False, setup_rules=False, plain_params=plain)


def test_derive_normalises_when_flag_on():
    out = _derive(True)
    assert out["journeys"] and out["journeys"][0]["steps"][1]["path"] == "/v1/funnels/{funnelId}/structure"


def test_derive_flag_off_keeps_old_behaviour():
    out = _derive(False)
    steps = (out["journeys"] or [{}])[0].get("steps") if out["journeys"] else []
    assert not steps or steps[1]["path"].endswith("{funnelId:int}/structure")
