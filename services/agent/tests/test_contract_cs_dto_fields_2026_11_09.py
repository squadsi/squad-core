"""S-AKXQ8J 2026-11-09 (spec_464cbc589aa74331, acmev1#119) — contract-cs-dto-fields.

The contract funnel_structure_get is snake_case ({funnel_id, stages[{key, hint?, order,
status, step_ids, suggested_step_types[{type, supported}]}]}). The V1 producer returns a
C# DTO declared OUTSIDE the route hunk; ASP.NET Core (System.Text.Json) serializes it
camelCase by default (funnelId, stepIds ...). No response-field facts were extracted, so
field_drift could not fire. Now the DTO is resolved from the party's FULL files and its
wire names (naming policy + [JsonPropertyName]/[JsonProperty]) are compared with the
contract: funnelId vs funnel_id is a PROVEN field_drift; an attribute or a snake_case
policy makes it hold; anything unresolved is UNKNOWN (no row).
"""
import os

import pytest

from v2.contracts import contract_registry as cr
from v2.contracts import cs_dto_fields as m
from v2.contracts import verdict
from v2.contracts.full_files import read_party_full_files
from v2.contracts.schema import Contract

T_PROD, T_CONS = "todo_8b3dfb06", "todo_88a4e183"
ROUTE = ("GET", "/v1/funnels/{funnel_id}/structure")
CTL_PATH = "ACA.API/Controllers/FunnelsController.cs"
DTO_PATH = "ACA.API/Models/FunnelStructureDto.cs"

CTL = '''using Microsoft.AspNetCore.Mvc;
namespace ACA.API.Controllers;

[ApiController]
[Route("v1/funnels")]
public class FunnelsController : ControllerBase
{
    private readonly IFunnelService _svc;
    public FunnelsController(IFunnelService svc) { _svc = svc; }

    [HttpGet("{funnelId}/structure")]
    public async Task<ActionResult<FunnelStructureDto>> GetStructure(Guid funnelId)
    {
        var dto = await _svc.GetStructureAsync(funnelId);
        if (dto == null) return NotFound();
        return Ok(dto);
    }
}
'''

SVC = '''namespace ACA.API.Services;
public interface IFunnelService
{
    Task<FunnelStructureDto?> GetStructureAsync(Guid funnelId);
}
'''

DTO_CAMEL = '''namespace ACA.API.Models;

public record FunnelStructureDto
{
    public Guid FunnelId { get; init; }
    public List<StageDto> Stages { get; init; } = new();
}

public class StageDto
{
    public string Key { get; set; } = "";
    public string? Hint { get; set; }
    public int Order { get; set; }
    public string Status { get; set; } = "";
    public List<Guid> StepIds { get; set; } = new();
    public List<SuggestedStepTypeDto> SuggestedStepTypes { get; set; } = new();
}

public record SuggestedStepTypeDto(string Type, bool Supported);
'''

DTO_ATTR = '''using System.Text.Json.Serialization;
namespace ACA.API.Models;

public record FunnelStructureDto
{
    [JsonPropertyName("funnel_id")]
    public Guid FunnelId { get; init; }
    [JsonPropertyName("stages")]
    public List<StageDto> Stages { get; init; } = new();
}

public class StageDto
{
    [JsonPropertyName("key")] public string Key { get; set; } = "";
    [JsonPropertyName("hint")] public string? Hint { get; set; }
    [JsonPropertyName("order")] public int Order { get; set; }
    [JsonPropertyName("status")] public string Status { get; set; } = "";
    [JsonPropertyName("step_ids")] public List<Guid> StepIds { get; set; } = new();
    [JsonPropertyName("suggested_step_types")]
    public List<SuggestedStepTypeDto> SuggestedStepTypes { get; set; } = new();
}

public record SuggestedStepTypeDto([property: JsonPropertyName("type")] string Type,
                                   [property: JsonPropertyName("supported")] bool Supported);
'''

PROGRAM_SNAKE = '''var builder = WebApplication.CreateBuilder(args);
builder.Services.AddControllers()
    .AddJsonOptions(o => o.JsonSerializerOptions.PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower);
var app = builder.Build();
app.MapControllers();
app.Run();
'''

CONTRACT = {
    "id": "funnel_structure_get", "type": "http_api", "status": "locked", "transport": "http",
    "endpoint": {"method": ROUTE[0], "path": ROUTE[1]},
    "producer": {"project_id": "v1", "todo_idx": 0, "todo_id": T_PROD},
    "consumers": [{"project_id": "app", "todo_idx": 6, "todo_id": T_CONS}],
    "response_body": {"type": "object", "required": ["funnel_id", "stages"], "properties": {
        "funnel_id": {"type": "string"},
        "stages": {"type": "array", "items": {
            "type": "object", "required": ["key", "order", "status", "step_ids", "suggested_step_types"],
            "properties": {"key": {"type": "string"}, "hint": {"type": "string"}, "order": {"type": "integer"},
                           "status": {"type": "string"}, "step_ids": {"type": "array", "items": {"type": "string"}},
                           "suggested_step_types": {"type": "array", "items": {
                               "type": "object", "required": ["type", "supported"],
                               "properties": {"type": {"type": "string"}, "supported": {"type": "boolean"}}}}}}}}},
}


def _hunk(path, lines, start):
    body = "".join("+" + ln + "\n" for ln in lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{start},0 +{start},{len(lines)} @@\n" + body


def _texts(dto=DTO_CAMEL, extra=None):
    t = {CTL_PATH: CTL, "ACA.API/Services/IFunnelService.cs": SVC, DTO_PATH: dto}
    t.update(extra or {})
    return t


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    pass


def _contract():
    return Contract.from_dict(CONTRACT)


# ── pure: naming ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("prop,policy,wire", [
    ("FunnelId", "camel", "funnelId"), ("URLValue", "camel", "urlValue"), ("ID", "camel", "id"),
    ("FunnelId", "snake_lower", "funnel_id"), ("SuggestedStepTypes", "snake_lower", "suggested_step_types"),
    ("StepIds", "snake_upper", "STEP_IDS"), ("StepIds", "kebab_lower", "step-ids"),
    ("FunnelId", "pascal", "FunnelId"), ("URLValue", "snake_lower", "url_value"),
])
def test_wire_name(prop, policy, wire):
    assert m.wire_name(prop, policy) == wire


def test_naming_policy_detection():
    assert m.naming_policy({}) == ("camel", "default")
    assert m.naming_policy({"Program.cs": PROGRAM_SNAKE}) == ("snake_lower", "Program.cs:3")
    nul = PROGRAM_SNAKE.replace("JsonNamingPolicy.SnakeCaseLower", "null")
    assert m.naming_policy({"Program.cs": nul})[0] == "pascal"
    custom = PROGRAM_SNAKE.replace("JsonNamingPolicy.SnakeCaseLower", "new MyPolicy()")
    assert m.naming_policy({"Program.cs": custom})[0] is None
    newton = ("builder.Services.AddControllers().AddNewtonsoftJson(o => o.SerializerSettings.ContractResolver = "
              "new DefaultContractResolver { NamingStrategy = new SnakeCaseNamingStrategy() });")
    assert m.naming_policy({"Startup.cs": newton})[0] == "snake_lower"
    commented = "builder.Services.AddControllers();\n// o.PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower;\n"
    assert m.naming_policy({"Program.cs": commented}) == ("camel", "default")
    # a local serializer for an outbound client is not the API's policy
    client = "var opts = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };"
    assert m.naming_policy({"Clients/OpenAi.cs": client}) == ("camel", "default")


# ── pure: the case ───────────────────────────────────────────────────────────

def test_case_default_camel_is_proven_field_drift():
    row = m.field_drift_row(_contract(), _contract().producer, _texts(), *ROUTE)
    assert row and row["reason"] == "field_drift" and row["side"] == "producer"
    assert row["producer_missing"] == ["funnel_id", "stages[].step_ids", "stages[].suggested_step_types"]
    assert row["party_key"] == T_PROD and row["naming_policy"] == "camel"
    assert row["dto"] == "FunnelStructureDto" and row["dto_where"] == f"{DTO_PATH}:3"
    assert row["action"] == f"{CTL_PATH}:11"
    assert f"FunnelId is serialized as 'funnelId' ({DTO_PATH}:5)" in row["evidence"][0]
    assert "[JsonPropertyName" in row["directive"]
    assert verdict.classify_reason(row["reason"]) == verdict.Verdict.PROVEN_DRIFT
    assert verdict.repairable(row)


def test_json_property_name_attributes_hold():
    assert m.field_drift_row(_contract(), _contract().producer, _texts(DTO_ATTR), *ROUTE) is None
    wf = m.producer_wire_fields(_texts(DTO_ATTR), *ROUTE)
    assert sorted(wf["fields"]) == ["funnel_id", "stages"]


def test_snake_case_lower_policy_holds():
    t = _texts(extra={"ACA.API/Program.cs": PROGRAM_SNAKE})
    assert m.field_drift_row(_contract(), _contract().producer, t, *ROUTE) is None
    assert m.producer_wire_fields(t, *ROUTE)["policy_where"] == "ACA.API/Program.cs:3"


def test_newtonsoft_json_property_overrides():
    dto = DTO_ATTR.replace('[JsonPropertyName("funnel_id")]', '[JsonProperty("funnel_id")]')
    assert m.field_drift_row(_contract(), _contract().producer, _texts(dto), *ROUTE) is None


def test_case_sensitive_compare():
    dto = DTO_ATTR.replace('[JsonPropertyName("funnel_id")]', '[JsonPropertyName("Funnel_Id")]')
    row = m.field_drift_row(_contract(), _contract().producer, _texts(dto), *ROUTE)
    assert row and row["producer_missing"] == ["funnel_id"]


def test_json_ignore_drops_the_property():
    dto = DTO_ATTR.replace('[JsonPropertyName("funnel_id")]', '[JsonIgnore]')
    row = m.field_drift_row(_contract(), _contract().producer, _texts(dto), *ROUTE)
    assert row and row["producer_missing"] == ["funnel_id"]
    assert "no property serializes" in row["evidence"][0]


@pytest.mark.parametrize("texts", [
    {CTL_PATH: CTL, "ACA.API/Services/IFunnelService.cs": SVC},                  # DTO not visible
    {CTL_PATH: CTL.replace("ActionResult<FunnelStructureDto>", "IActionResult"),   # IActionResult and the
     DTO_PATH: DTO_CAMEL},                                                        # service signature not visible
    {CTL_PATH: CTL.replace("ActionResult<FunnelStructureDto>", "ActionResult<OtherDto>"),  # sig vs body conflict
     "ACA.API/Services/IFunnelService.cs": SVC, DTO_PATH: DTO_CAMEL},
    _texts(DTO_CAMEL.replace("public record FunnelStructureDto", "public record FunnelStructureDto : BaseDto")),
    _texts(extra={"Program.cs": PROGRAM_SNAKE.replace("JsonNamingPolicy.SnakeCaseLower", "new MyPolicy()")}),
    _texts(DTO_CAMEL.replace("FunnelId", "Id").replace("Stages", "Columns")),     # no shared field
])
def test_unresolved_is_unknown_no_row(texts):
    assert m.field_drift_row(_contract(), _contract().producer, texts, *ROUTE) is None


def test_signature_alone_resolves_without_service():
    row = m.field_drift_row(_contract(), _contract().producer, {CTL_PATH: CTL, DTO_PATH: DTO_CAMEL}, *ROUTE)
    assert row and row["producer_missing"][0] == "funnel_id"


def test_signature_alone_resolves_when_body_returns_dto_var():
    # IActionResult + the service signature visible → still resolved from the body
    ctl = CTL.replace("ActionResult<FunnelStructureDto>", "IActionResult")
    row = m.field_drift_row(_contract(), _contract().producer, _texts(extra={CTL_PATH: ctl}), *ROUTE)
    assert row and row["producer_missing"][0] == "funnel_id"


def test_ok_new_dto_and_positional_record():
    ctl = CTL.replace("var dto = await _svc.GetStructureAsync(funnelId);",
                      "var stages = new List<StageDto>();").replace(
        "return Ok(dto);", "return Ok(new FunnelStructureDto(funnelId, stages));").replace(
        "if (dto == null) return NotFound();", "")
    dto = DTO_ATTR.replace('''public record FunnelStructureDto
{
    [JsonPropertyName("funnel_id")]
    public Guid FunnelId { get; init; }
    [JsonPropertyName("stages")]
    public List<StageDto> Stages { get; init; } = new();
}''', '''public record FunnelStructureDto([property: JsonPropertyName("funnel_id")] Guid FunnelId,
                                 List<StageDto> Stages);''')
    texts = {CTL_PATH: ctl, DTO_PATH: dto}
    assert m.field_drift_row(_contract(), _contract().producer, texts, *ROUTE) is None
    texts[DTO_PATH] = dto.replace('[property: JsonPropertyName("funnel_id")] ', "")
    row = m.field_drift_row(_contract(), _contract().producer, texts, *ROUTE)
    assert row and row["producer_missing"] == ["funnel_id"]


# ── STEP C treaty verify (DTO outside the route hunk, full files) ────────────

def _treaty(full, cons_ok=True):
    diffs = {T_PROD: {CTL_PATH: _hunk(CTL_PATH, CTL.splitlines()[10:17], 11)},
             T_CONS: {"src/app/funnel.service.ts": "+x"}}
    return cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[dict(CONTRACT)], todo_diffs=diffs,
        todo_projects={T_PROD: {"id": "v1"}, T_CONS: {"id": "app"}},
        producer_lookup=lambda *a, **k: [], party_full_files=full)


def _patch_cons(monkeypatch):
    class _F:
        method, url, file_path, line_no = "GET", "/v1/funnels/{p}/structure", "src/app/funnel.service.ts", 501
    monkeypatch.setattr(cr, "_cons_facts_from_diff", lambda d, p=None: [_F()])


def test_treaty_verify_emits_proven_field_drift_from_full_files(monkeypatch):
    _patch_cons(monkeypatch)
    res = _treaty({T_PROD: {CTL_PATH: CTL, "ACA.API/Services/IFunnelService.cs": SVC, DTO_PATH: DTO_CAMEL}})
    fd = [d for d in res["drift"] if d["reason"] == "field_drift"]
    assert len(fd) == 1 and fd[0]["check"] == "cs_dto_fields" and fd[0]["party_key"] == T_PROD
    assert "funnel_id" in fd[0]["producer_missing"]
    assert not [d for d in res["drift"] if d.get("unverifiable")]


def test_treaty_verify_holds_with_snake_policy_in_repo_evidence(monkeypatch):
    _patch_cons(monkeypatch)
    res = _treaty({T_PROD: {CTL_PATH: CTL, "ACA.API/Services/IFunnelService.cs": SVC, DTO_PATH: DTO_CAMEL,
                            "@repo/ACA.API/Program.cs": PROGRAM_SNAKE}})
    assert res["drift"] == []


def test_never_raises():
    out = {"drift": []}
    m.append_field_drift(out, object(), None, {"x.cs": "@@ garbage"}, {0: None}, "GET", "/x")
    assert out == {"drift": []}
    assert m.field_drift_row({}, None, {"a.cs": "class {"}, "GET", "/x") is None
