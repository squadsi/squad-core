"""sq-e2e r6 (acmeapp#135 rerun f11): a write step that sends no body to a route whose code reads one goes
back for repair; an unreadable vision answer is repaired / retried once, then not_run with the reason; the How-to-use
section is rebuilt on a journey re-run; journey table titles / ❌ cells in the reader's language, never cut
mid-sentence."""
import asyncio
import json

from v2.journey import run, walk
from v2.journey import spec as js
from v2.journey import verdict as vd
from v2.journey import visual as vis
from v2.orchestration import pr_how_to_use as hwu

ROUTES = [{"method": "POST", "path": "/v1/funnels/academy-scoped", "body": ["name", "productId"]},
          {"method": "POST", "path": "/v1/funnels/{funnelId}/steps", "body_required": True, "body_type": "AddStepCommand"},
          {"method": "POST", "path": "/v1/funnels/{funnelId}/publish", "file": "x.cs"},
          {"method": "GET", "path": "/v1/funnels/{funnelId}/publish-check"}]


def _spec(step_body=None):
    s = {"id": "add-step", "kind": "api", "method": "POST", "path": "/v1/funnels/{funnelId}/steps",
         "expect": {"status": [200]}}
    if step_body is not None:
        s["body"] = step_body
    return {"journeys": [{"id": "owner", "actor": "owner", "steps": [
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels/academy-scoped",
         "body": {"name": "x", "productId": 501}, "save": {"funnelId": "$.id"}, "expect": {"status": [200]}}, s,
        {"id": "pub", "kind": "api", "method": "POST", "path": "/v1/funnels/{funnelId}/publish",
         "expect": {"status": [200]}}]}]}


def test_write_step_without_body_on_body_route_is_a_problem():
    errs = js.validate(_spec(), routes=ROUTES, strict=True)
    assert any(js.NO_BODY in e and "owner/add-step" in e and "AddStepCommand" in e for e in errs), errs
    # a route with no body evidence (publish) is not flagged; a body sent clears it; the flag off → no check
    assert not any("owner/pub" in e for e in errs)
    assert not any(js.NO_BODY in e for e in js.validate(_spec({"type": 3, "order": 2}), routes=ROUTES))
    assert not any(js.NO_BODY in e for e in js.validate(_spec(), routes=ROUTES, body_rule=False))
    assert any(js.NO_BODY in e for e in js.validate(_spec({}), routes=ROUTES))


def test_body_problem_lists_fields():
    r = js.body_problem({"method": "PUT", "path": "/a"}, {"body": ["title", "order"]})
    assert js.NO_BODY in r and "title, order" in r
    assert js.body_problem({"method": "GET", "path": "/a"}, {"body": ["x"]}) == ""
    assert js.body_problem({"method": "POST", "body": {"x": 1}}, {"body": ["x"]}) == ""


def test_derive_repairs_missing_body():
    calls = []

    def llm(system, user):
        calls.append(user)
        return _spec({"type": 3}) if len(calls) > 1 else _spec()
    out = js.derive(["g"], "add a thank-you step", {"front": {"routes": []}}, ROUTES, llm=llm, strict=True,
                    setup_rules=False)
    assert len(calls) == 2 and js.NO_BODY in calls[1]
    assert out["problems"] == [] and out["journeys"][0]["steps"][1]["body"] == {"type": 3}


def test_body_fields_records_required_body(tmp_path):
    d = tmp_path / "Api"
    d.mkdir()
    (d / "FunnelsController.cs").write_text(
        '[Route("v1/funnels")]\npublic class FunnelsController : ControllerBase {\n'
        '  [HttpPost("{funnelId:int}/steps")]\n'
        '  public async Task<IActionResult> AddStep(int funnelId, [FromBody] AddStepCommand command, CancellationToken ct) { return Ok(); }\n'
        '  [HttpPost("{funnelId:int}/notes")]\n'
        '  public async Task<IActionResult> Note(int funnelId, [FromBody] NoteDto? note) { return Ok(); }\n}\n')
    routes = [{"method": "POST", "path": "/v1/funnels/{funnelId:int}/steps", "file": "Api/FunnelsController.cs"},
              {"method": "POST", "path": "/v1/funnels/{funnelId:int}/notes", "file": "Api/FunnelsController.cs"}]
    req: dict = {}
    run.body_fields(str(tmp_path), routes, required_out=req)
    assert req == {"POST /v1/funnels/{funnelId:int}/steps": "AddStepCommand"}


def test_visual_parse_tolerates_fences_prose_and_cut_answers():
    assert vis._parse_json('Here you go:\n```json\n{"summary": "ok", "findings": []}\n```') == {"summary": "ok", "findings": []}
    cut = '{"summary": "the button shows", "does_what_asked": "yes", "findings": [{"severity": "low", "what": "spac'
    d = vis._parse_json(cut)
    assert d.get("does_what_asked") == "yes" and d["findings"][0]["severity"] == "low"
    assert vis._parse_json("no json here") == {}


def _vrec(tmp_path):
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG fake")
    return {"routes": [{"path": "/f/1", "why": ["a.ts"]}],
            "shots": [{"path": "/f/1", "side": "after", "viewport": "desktop", "file": str(png)}]}


def test_visual_review_retries_strict_json_then_passes(tmp_path):
    seen = []

    def call(model, prompt, imgs):
        seen.append(prompt)
        return ("Sure! The page looks fine." if len(seen) == 1 else '{"summary": "fine", "does_what_asked": "yes", '
                '"findings": []}'), 10, 5
    v = vis.review(_vrec(tmp_path), request_text="r", goals=[], call=call)
    assert len(seen) == 2 and vis.STRICT_JSON in seen[1] and v["calls"] == 2 and v["status"] == vis.PASSED


def test_visual_review_twice_unreadable_is_not_run_with_reason(tmp_path):
    v = vis.review(_vrec(tmp_path), request_text="r", goals=[], call=lambda m, p, i: ("nope", 1, 1))
    assert v["status"] == vis.NOT_RUN and v["calls"] == 2 and "twice without valid JSON" in v["reason"]
    v1 = vis.review(_vrec(tmp_path), request_text="r", goals=[], call=lambda m, p, i: ("nope", 1, 1), retry_json=False)
    assert v1["calls"] == 1 and "no readable answer" in v1["reason"]


def test_clip_never_cuts_mid_sentence():
    s = "add-step: POST /v1/funnels/1/steps → HTTP 400: A non-empty request body is required.; command: The command field is required."
    c = vd.clip(s, 90)
    assert c.endswith("required. …") and "is required." in c
    assert vd.clip("short.", 90) == "short."
    r = {"failed_step": "add-step", "reason": "POST /v1/funnels/1/steps → HTTP 400: A non-empty request body is required.; x"}
    assert "body is required." in vd.short_reason(r, 90)


def test_codeify_keeps_calls_ids_and_server_words():
    c = vd.codeify("setup-add-step: POST /v1/funnels/1/steps → HTTP 400: A non-empty request body is required.; command",
                   ["setup-add-step"])
    # a hyphenated word that is no id of the record stays prose; a clipped server message keeps "…" outside the code
    assert vd.codeify("Owner builds a thank-you page", ["owner-setup"]) == "Owner builds a thank-you page"
    assert vd.codeify("POST /a → HTTP 400: Funnel needs a product. …").endswith("`Funnel needs a product.` …")
    assert "`setup-add-step`" in c and "`POST /v1/funnels/1/steps`" in c
    assert "HTTP 400: `A non-empty request body is required.`" in c


def _rec():
    return {"status": "failed", "rows": [
        {"journey": "owner-setup", "actor": "owner", "title": "Owner builds a funnel", "key": "owner-setup", "ok": False,
         "failed_step": "add-step", "reason": "POST /v1/funnels/1/steps → HTTP 400: A non-empty request body is required."},
        {"journey": "visitor-back", "actor": "visitor", "title": "Visitor goes back", "key": "visitor-back", "ok": False,
         "reason": "not walked: the owner journey failed at add-step"}]}


def test_localize_translates_titles_and_cells(monkeypatch):
    monkeypatch.setattr(run, "_flag_on", lambda f, t="": True)

    async def tr(s, lang):
        return "AR[" + s + "]"
    rec = asyncio.run(run.localize(_rec(), "ar", translate=tr))
    sec = vd.section(rec)
    assert "AR[Owner — Owner builds a funnel]" in sec and "AR[Visitor — Visitor goes back]" in sec
    assert "AR[`add-step`: `POST /v1/funnels/1/steps` → HTTP 400: `A non-empty request body is required.`]" in sec
    assert "request body is |" not in sec


def test_localize_keeps_english_when_code_lost(monkeypatch):
    monkeypatch.setattr(run, "_flag_on", lambda f, t="": True)

    async def bad(s, lang):
        return "ترجمة بلا رموز"
    rec = asyncio.run(run.localize(_rec(), "ar", translate=bad))
    sec = vd.section(rec)
    # titles have no code → translated; the ❌ cells lost their code spans → kept English (verbatim calls)
    assert "| ترجمة بلا رموز |" in sec and "❌ `add-step`: `POST /v1/funnels/1/steps` → HTTP 400" in sec


def test_replace_how_to_use_section():
    body = "> hdr\n\n## How to use\nold <اشتراك>x</sub>\n\n**Setup**\n\n1. a\n\n## Original request\n\n> r\n"
    new = hwu.replace_section(body, "## How to use\nnew text")
    assert "old" not in new and "new text\n\n## Original request" in new and new.startswith("> hdr")
    assert hwu.replace_section("no section", "## How to use\nx") == "no section"
    assert hwu.replace_section(body, "") == body


class _Resp:
    def __init__(self, d):
        self._d = d

    def json(self):
        return self._d


def test_refresh_for_prs_rebuilds_and_patches(monkeypatch):
    state = {"body": "> h\n\n## How to use\nstale\n\n## Original request\n> r\n", "patched": None}

    class Http:
        def get(self, u, headers=None, timeout=None):
            return _Resp({"state": "open", "body": state["body"], "base": {"ref": "review"}, "head": {"ref": "sq/b"}})

        def patch(self, u, headers=None, json=None, timeout=None):
            state["patched"] = json["body"]
    from v2.orchestration import pr_body_truth as pbt

    async def compare(repo, base, head, token):
        return [{"filename": "src/a.ts", "status": "modified", "patch": "+x"}]

    async def head_text(repo, path, ref, token):
        return "x"

    async def build(**kw):
        assert kw["pr_no"] == "#135"
        return "## How to use\nfresh", ["s"], {"endpoints": 0}
    monkeypatch.setattr(pbt, "compare", compare)
    monkeypatch.setattr(hwu, "_head_text", head_text)
    monkeypatch.setattr(hwu, "build", build)
    monkeypatch.setattr(hwu, "remember", lambda *a, **k: None)
    monkeypatch.setattr(hwu, "plan_steps", lambda ids: [])
    monkeypatch.setattr(hwu, "enabled", lambda: True)
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"id": sid})
    monkeypatch.setattr(vspec, "list_milestones_for_spec", lambda sid: [])
    n = asyncio.run(hwu.refresh_for_prs("spec_x", [{"url": "https://github.com/A/app/pull/135"}], "en", http=Http(),
                                        hdr_for=lambda repo: {"Authorization": "token T"}))
    assert n == 1 and "fresh" in state["patched"] and "stale" not in state["patched"]
    assert "## Original request" in state["patched"]


def test_problem_details_field_error_reads_as_sentence():
    errs = walk.rule_errors({"errors": {"": ["A non-empty request body is required."],
                                        "command": ["The command field is required."]}})
    assert {"field": "command", "rule": "", "message": "The command field is required."} in errs
    assert json.dumps(errs)

def test_colon_page_param_is_a_placeholder_and_unsaved_ui_page_goes_plain_api():
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "create", "kind": "api", "method": "POST", "path": "/v1/funnels",
         "ui": {"page": "/f/:slug", "fields": {"productId": ["product"]}}, "body": {"productId": 501},
         "save": {"slug": "$.slug"}, "expect": {"status": [200]}}]}]}
    n = js.route_params(sp)
    assert n["journeys"][0]["steps"][0]["ui"]["page"] == "/f/{slug}"
    assert js.route_params({"journeys": [{"id": "x", "steps": [{"kind": "api", "path": "/a/:b"}]}]}
                           )["journeys"][0]["steps"][0]["path"] == "/a/:b"
    assert any(js.UNSAVED in p for p in js.unsaved_problems(n))
    routes = [{"method": "POST", "path": "/v1/funnels", "body": ["productId"]}]
    out = js.derive(["g"], "r", {"front": {"routes": ["f/:slug"]}}, routes, llm=lambda s, u: sp, strict=True)
    st = out["journeys"][0]["steps"][0]
    assert out["problems"] == [] and "ui" not in st and st["body"] == {"productId": 501}


def test_annotate_covers_write_routes_outside_the_window(tmp_path):
    d = tmp_path / "Api"
    d.mkdir()
    (d / "C.cs").write_text('[Route("v1/zz")]\npublic class C : ControllerBase {\n  [HttpPost("{id}/steps")]\n'
                            '  public async Task<IActionResult> Add(int id, [FromBody] AddCmd command) { return Ok(); }\n}\n'
                            'public class AddCmd { public int order { get; set; } }\n')
    routes = [{"method": "POST", "path": "/v1/zz/{id}/steps", "file": "Api/C.cs"}]
    run.annotate_bodies(routes, str(tmp_path), "unrelated words only", [], body_required=True)
    assert routes[0].get("body_required") is True and routes[0].get("body") == ["order"]

def test_save_fallback_and_missing_save_is_a_clear_failure(monkeypatch):
    monkeypatch.setattr(walk, "save_check_on", lambda: True)
    env: dict = {}
    assert walk._save({"save": {"funnelId": "$.id"}}, {"funnelId": 7, "slug": "x"}, env) == [] and env["funnelId"] == 7
    env = {}
    assert walk._save({"save": {"funnelId": "$.id"}}, {"funnel": {"id": 9}}, env) == [] and env["funnelId"] == 9
    env = {}
    assert walk._save({"save": {"funnelId": "$.id"}}, {"ok": True}, env) == [("funnelId", "$.id")]
    assert js.jpath({"steps": [{"order": 1}, {"order": 2}, {"order": 3}]}, "$.steps[2].order") == 3
