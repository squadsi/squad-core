"""sq-advisor-migration 2026-11-18: the C# producer side answers with what the action RETURNS.
GET /…/sessions was reported "missing draftStatus" because the only anonymous object in the
action was an EF projection; the real answer was Ok(result) of a named DTO that has it.
Synthetic fixtures only (made-up controller, entities and DTOs)."""
from __future__ import annotations

from v2.contracts import call_fields as cf
from v2.contracts import dto_guard as dg


def _diff(text: str) -> str:
    return "--- /dev/null\n+++ b/x\n@@ -0,0 +1,99 @@\n" + "\n".join("+" + ln for ln in text.splitlines())


CS = """using System.Text.Json.Serialization;
[ApiController]
[Route("api/helper")]
public class HelperController : ControllerBase
{
    [HttpGet("sessions")]
    public async Task<IActionResult> List(CancellationToken ct)
    {
        if (access == null) return StatusCode(403, new { code = "FORBIDDEN" });
        var rows = await _db.Chats.Where(s => s.ownerId == me)
            .Select(s => new { s.Id, s.title, s.updatedAt })
            .ToListAsync(ct);
        var byChat = drafts.ToDictionary(g => g.Key, g => g.First().status);
        var result = rows.Select(s => new ListChatsDto
        {
            Id = s.Id,
            Title = s.title,
            UpdatedAt = s.updatedAt.ToString("o"),
            DraftState = byChat.TryGetValue(s.Id, out var st) ? st : null
        }).ToList();
        return Ok(result);
    }

    [HttpPost("sessions/{sessionId:int}/approve")]
    public async Task<IActionResult> Approve(int sessionId)
    {
        var lp = new HelperPath { name = d.name, companyId = c };
        _db.Add(lp);
        return Ok(new ApproveDto { DraftStatus = "approved", LearningPathId = lp.Id, AssignedEmployees = n });
    }

    [HttpPost("messages")]
    public async Task<IActionResult> Send([FromBody] SendDto dto)
    {
        var row = new HelperChat { title = t, ownerId = me, createdAt = now, secret = x };
        return Ok(new { sessionId = row.Id, reply = r.Reply });
    }
}

public sealed class ListChatsDto
{
    [JsonPropertyName("id")]
    [Newtonsoft.Json.JsonProperty("id")]
    public int Id { get; init; }

    [JsonPropertyName("title")]
    public string Title { get; init; } = string.Empty;

    public string UpdatedAt { get; init; } = string.Empty;

    [JsonPropertyName("draftStatus")]
    [Newtonsoft.Json.JsonProperty("draftStatus")]
    public string? DraftState { get; init; }
}

public sealed class ApproveDto
{
    public string DraftStatus { get; init; } = string.Empty;
    public int LearningPathId { get; init; }
    public int AssignedEmployees { get; init; }
}

public class HelperChat
{
    public int Id { get; set; }
    public string title { get; set; }
    public string ownerId { get; set; }
    public string secret { get; set; }
}
"""
D = {"Api/Controllers/HelperController.cs": _diff(CS)}
AGREED_LIST = {"id", "title", "updatedAt", "draftStatus"}


def test_named_dto_answer_beats_ef_projection():
    got = cf.producer_fields_for(D, "GET", "/api/helper/sessions")
    assert got["fields"] == {"id", "title", "updatedAt", "draftStatus"}   # JsonPropertyName + camelCase
    tv = dg.detect_treaty_violation(AGREED_LIST, dg.producer_fields_for(D, "GET", "/api/helper/sessions"), set())
    assert not (tv or {}).get("producer_missing")


def test_approve_dto_is_known_not_unknown():
    got = cf.producer_fields_for(D, "POST", "/api/helper/sessions/{sessionId}/approve")
    assert got["fields"] == {"draftStatus", "learningPathId", "assignedEmployees"}   # entity HelperPath not counted


def test_entity_built_for_the_db_is_not_the_answer_and_real_gap_stays():
    got = cf.producer_fields_for(D, "POST", "/api/helper/messages")
    assert got["fields"] == {"sessionId", "reply"}                     # HelperChat (DB row) is not the answer
    tv = dg.detect_treaty_violation({"sessionId", "reply", "draft"},
                                    dg.producer_fields_for(D, "POST", "/api/helper/messages"), set())
    assert tv["producer_missing"] == ["draft"]


def test_cs_class_fields_unknown_class():
    assert cf.cs_class_fields({"x.cs": "public class A { public int B { get; set; } }"}, "Nope") is None
    assert cf.cs_class_fields({"x.cs": "public class A { public int B { get; set; } }"}, "A") == {"b"}
