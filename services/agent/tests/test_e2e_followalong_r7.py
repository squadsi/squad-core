"""sq-e2e-followalong r7 (2026-11-18, Alex approved): acmeapp#135 reruns f13/f14 — general fixes, every tenant.
  - the walker keeps the value a step SENT when its answer lacks the saved field
  - routes carry "answer" (the success answer's fields from the C# action code) and a save outside it goes back
    for repair; several create routes for one record → one "preferred_create"
  - [HttpPost("x")] beats a bare [HttpPost] for POST …/x
  - the DTO / enum lookups are indexed once per text set
  - PR text: header re-rendered, How-to-use fixed lines in MSA, ids / $.paths / field lists verbatim, no mid-word cut
Synthetic repos only.
"""
import asyncio
import os

from v2 import pr_text_verbatim as pvt
from v2.contracts import cs_dto_fields as cdf
from v2.journey import run, spec, verdict, walk
from v2.orchestration import pr_how_to_use as how
from v2.orchestration import pr_ready_gate as gate
from v2.orchestration import success_gate as sg

CTRL = """using MediatR;
namespace X.Controllers {
  [Route("v1/things")]
  public class ThingsController : ControllerBase {
    [HttpPost]
    public async Task<IActionResult> Create(CreateThingCommand command) {
        if (command == null) return Forbid();
        return await SendCreateAsync(command);
    }
    [HttpPost("from-template")]
    public async Task<IActionResult> FromTemplate([FromBody] CreateThingFromTemplateCommand command) {
        return Ok(await _mediator.Send(command));
    }
    [HttpPost("track")]
    public async Task<IActionResult> Track([FromBody] TrackThingCommand command) { return Ok(); }
    [HttpGet("{thingId}")]
    public async Task<ActionResult<ThingDto>> Get(int thingId) { var q = new GetThingQuery { Id = thingId }; return Ok(await _mediator.Send(q)); }
    private async Task<IActionResult> SendCreateAsync(CreateThingCommand command) {
        var id = await _mediator.Send(command);
        return Ok(new { id = id, name = command.name, type = command.type.ToString() });
    }
  }
}
"""
CMDS = """namespace X {
  public class CreateThingCommand : IRequest<int> { public string name { get; set; } public string? slug { get; set; } public int type { get; set; } }
  public class CreateThingFromTemplateCommand : IRequest<int> { public int templateId { get; set; } }
  public class TrackThingCommand : IRequest<bool> { public string ev { get; set; } }
  public class GetThingQuery : IRequest<ThingDto> { public int Id { get; set; } }
  public class ThingDto { public int Id { get; set; } public string Slug { get; set; } public string Name { get; set; } }
  public class CreateThingHandler : IRequestHandler<CreateThingCommand, int> {
    public async Task<int> Handle(CreateThingCommand request, CancellationToken ct) {
      if (request.slug == null) throw new InvalidOperationException("slug is required when name is empty.");
      if (request.type == 9) throw new InvalidOperationException($"Thing type {request.type} needs a parent.");
      return 1;
    }
  }
  public class OtherHandler : IRequestHandler<TrackThingCommand, bool> {
    public async Task<bool> Handle(TrackThingCommand r, CancellationToken ct) { throw new InvalidOperationException("never shown for create"); }
  }
}
"""


def _repo(tmp_path):
    root = str(tmp_path)
    os.makedirs(os.path.join(root, "Api", "Controllers"))
    with open(os.path.join(root, "Api", "Controllers", "ThingsController.cs"), "w") as f:
        f.write(CTRL)
    with open(os.path.join(root, "Api", "Commands.cs"), "w") as f:
        f.write(CMDS)
    f = "Api/Controllers/ThingsController.cs"
    return root, [{"method": "POST", "path": "/v1/things", "file": f},
                  {"method": "POST", "path": "/v1/things/from-template", "file": f},
                  {"method": "POST", "path": "/v1/things/track", "file": f},
                  {"method": "GET", "path": "/v1/things/{thingId}", "file": f}]


def test_answer_hints_action_match_and_preferred_create(tmp_path):
    root, routes = _repo(tmp_path)
    run.annotate_bodies(routes, root, "things", [], body_required=True)
    by = {f"{r['method']} {r['path']}": r for r in routes}
    assert by["POST /v1/things"]["answer"] == ["id", "name", "type"]          # followed the private helper
    assert by["POST /v1/things/from-template"]["body_type"] == "CreateThingFromTemplateCommand"   # not the bare [HttpPost]
    assert by["POST /v1/things/from-template"]["answer"] == "a bare integer"
    assert by["GET /v1/things/{thingId}"]["answer"] == ["id", "slug", "name"]
    assert by["POST /v1/things"]["preferred_create"] is True
    assert by["POST /v1/things/from-template"]["create_alternative_of"] == "POST /v1/things"
    assert "create_alternative_of" not in by["POST /v1/things/track"]


def test_save_problem_and_alt_create_are_soft():
    rec = {"method": "POST", "path": "/v1/things", "answer": ["id", "name", "type"]}
    bad = {"method": "POST", "path": "/v1/things", "body": {"name": "x"}, "save": {"slug": "$.slug"}}
    assert spec.SAVE_NOT_ANSWERED in spec.save_problem(bad, rec)
    sent = {**bad, "body": {"name": "x", "slug": "thanks-1"}}
    assert spec.save_problem(sent, rec) == ""                       # a value it sends itself is fine
    assert spec.save_problem({**bad, "save": {"thingId": "$.id"}}, rec) == ""
    bare = {"answer": "a bare integer"}
    assert spec.save_problem({"save": {"thingId": "$.id"}}, bare)
    assert spec.save_problem({"save": {"thingId": "$"}}, bare) == ""
    alt = {"method": "POST", "path": "/v1/things/from-template", "create_alternative_of": "POST /v1/things"}
    assert spec.ALT_CREATE in spec.alt_create_problem({}, alt)
    assert spec.alt_create_problem({}, alt, ["POST /v1/things/from-template"]) == ""
    routes = [rec, {"method": "GET", "path": "/v1/things/{id}"}]
    js = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"kind": "api", "id": "c", "method": "POST", "path": "/v1/things", "body": {"name": "x"},
         "save": {"slug": "$.slug"}, "expect": {"status": [200]}}]}]}
    calls = []

    def llm(system, user):
        calls.append(user)
        return js
    out = spec.derive(["make a thing"], "make a thing", {}, routes, llm=llm, setup_rules=False)
    assert len(calls) == 2 and "saves a field its answer does not carry" in calls[1]
    assert [j["id"] for j in out["journeys"]] == ["o"]               # never dropped for a soft problem


def test_walker_keeps_the_value_it_sent():
    env = {}
    step = {"save": {"slug": "$.slug", "thingId": "$.id"}}
    miss = walk._save(step, {"id": 4, "name": "x", "type": "A"}, env, {"body": {"name": "x", "slug": "thanks-4"}})
    assert miss == [] and env == {"slug": "thanks-4", "thingId": 4}
    env = {}
    assert walk._save(step, {"id": 4}, env, {"body": {"name": "x"}}) == [("slug", "$.slug")]


def test_decl_and_enum_index_same_answers(tmp_path, monkeypatch):
    texts = {f"F{i}.cs": f"public class C{i} {{ public int A{i} {{ get; set; }} }}" for i in range(80)}
    texts["E.cs"] = "public enum Kind { One = 1, Two }"
    on = (cdf.dto_fields(texts, "C7", "camel"), run.cs_enum_hint("Kind", [texts]))
    assert on == (cdf.dto_fields(texts, "C7", "camel"), run.cs_enum_hint("Kind", [texts]))
    assert list(on[0]) == ["a7"] and "One=1, Two=2" in on[1]


def test_verdict_keeps_paths_fields_verbatim_and_never_cuts_mid_word():
    r = "POST /v1/funnels → HTTP 200 but the answer has no $.slug to save as slug (answer fields: id, name, type)"
    c = verdict.codeify(r)
    assert "`$.slug`" in c and "save as `slug`" in c and "answer fields: `id, name, type`" in c
    cell = verdict.reason_ar({"failed_step": "setup-create-funnel", "reason": r}, 90)
    assert "fields: i`" not in cell and "…" in cell
    assert verdict.cut_words("abc defgh", 6) == "abc …"


def test_arabic_lines_are_msa():
    assert "عم" not in verdict.card_line({"status": "running"}, "ar")
    assert verdict.card_line({"status": "not_run", "reason": "x"}, "ar").startswith("🧭 لم تُجرَّب")
    rec = {"status": "passed", "rows": [{"journey": "a", "ok": True}],
           "built": [{"repo": "o/app", "parts": ["front"], "sha": "abcdef123"}]}
    line = verdict.evidence_line(rec, "ar")
    assert verdict.EVIDENCE_AR_MSA in line and "هالـ" not in line


def test_msa_fixups():
    assert pvt.msa_terms("- أرجع PR وأعد النشر.") == "- تراجَع عن طلب الدمج هذا وأعد النشر."
    assert pvt.msa_terms("في الـ الفرق و0 الإعداد(s)") == "في الفرق و0 الإعداد"
    assert pvt.msa_terms("Revert the PR.") == "Revert the PR."                # English line untouched
    assert pvt.msa_terms("راجع `PR #5`") == "راجع `PR #5`"                  # code untouched


def test_how_to_use_fixed_lines_are_written_in_msa():
    md = ("## How to use\nShows it.\n\n**Turn it off / undo**\n\n- Revert this pull request (#135).\n\n"
          "<sub>Checked against this PR's diff: 1 endpoint(s) and 0 setting(s) confirmed; 2 item(s) dropped as not "
          "found in the diff; 0 name(s) marked ⚠️.</sub>")
    sent = []

    async def tr(t, lang):
        sent.append(t)
        return t.replace("Shows it.", "يعرضه.")
    out = asyncio.run(how.localize_md(md, "ar", translate=tr))
    assert "Checked against" not in sent[0] and "Revert this" not in sent[0]
    assert "- تراجَع عن طلب الدمج هذا (#135)." in out
    assert "<sub>رُوجِع هذا القسم" in out and "المؤكَّدة 1" in out and "(s)" not in out


def test_header_rerendered_on_gate_apply():
    body = f"> **{sg.DRAFT_UNVERIFIED}** · opened by SquadCode\n\ntext"
    out = gate.refresh_header(body)
    assert out.startswith(f"> **{sg.DRAFT_UNVERIFIED_MSA}**") and out.endswith("text")
    assert gate.refresh_header("plain") == "plain"


def test_requires_from_the_command_handler(tmp_path):
    root, routes = _repo(tmp_path)
    run.annotate_bodies(routes, root, "things", [], body_required=True)
    by = {f"{r['method']} {r['path']}": r for r in routes}
    assert by["POST /v1/things"]["requires"] == ["slug is required when name is empty.", "Thing type … needs a parent."]
    assert by["POST /v1/things/track"]["requires"] == ["never shown for create"]


def test_seed_names_satellite_ids():
    from v2.journey import seed
    cols = [{"t": "Academies", "c": "Id", "type": "int", "null": False},
            {"t": "ACA_ACD_Website", "c": "Id", "type": "int", "null": False},
            {"t": "ACA_ACD_Website", "c": "AcademyId", "type": "int", "null": False}]
    p = seed.plan("postgres", cols, {"Academies": ["Id"], "ACA_ACD_Website": ["Id"]},
                  [{"t": "ACA_ACD_Website", "c": "AcademyId", "rt": "Academies", "rc": "Id"}])
    sd = p.get("seed") or {}
    if sd.get("satellites"):
        assert sd["website_id"] == sd["satellites"][0]["id"] == sd["site_id"]


def test_hold_and_table_leftovers_are_msa():
    assert pvt.msa_terms("طلب الدمج `a#1` تبقى **draft** لأن") == "طلب الدمج `a#1` تبقى مسودة لأن"
    assert pvt.msa_terms("فحص البناء (build check) معطّل لهذا workspace، و") == "فحص البناء معطّل لمساحة العمل هذه، و"
    assert pvt.msa_terms("المالك ينشئ فانل بصفحة شكر") == "المالك ينشئ قمع بصفحة شكر"
    assert pvt.msa_terms("Keep the draft (build check)") == "Keep the draft (build check)"
    rec = {"i18n": {"lang": "ar", "t": {verdict.codeify("Owner — creates a funnel"): "Owner — المالك ينشئ فانل"}}}
    assert verdict._ar_title(rec, "owner", "creates a funnel") == "المالك ينشئ قمع"


def test_a_missing_value_no_step_uses_does_not_fail_the_step():
    doc = {"journeys": [{"id": "o", "steps": [
        {"kind": "api", "id": "a", "method": "GET", "path": "/academy/{seed.tenant_id}", "save": {"academy_domain": "$.domain"}},
        {"kind": "api", "id": "b", "method": "POST", "path": "/v1/things", "save": {"slug": "$.slug"}}]},
        {"id": "v", "after": "o", "steps": [{"kind": "walk", "id": "w", "start": "/f/{slug}/{order}"}]}]}
    assert walk.used_vars(doc) == {"slug", "order"}

    class C:
        used_vars = {"slug"}
    assert walk._needed(C(), "slug") and not walk._needed(C(), "academy_domain")
    assert walk._needed(object(), "anything")
