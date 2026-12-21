"""sq-advisor-root r3 (2026-11-20): after review_repair pushed its fixes on the Advisor PRs
(superagent#57, v1API#452, Studyportal#256), two majors stayed although the code was fixed
or could not be fixed the way the finding asked:

  data_grounding   judged only on the plan text: the AI service now takes {courses,
                   employees, departments} into its prompt and v1 sends them, but the
                   finding stayed. Now a plan-level finding is cleared by the PRs' code.
  reuse_existing   v1 cannot call b2bService (no client for it) and re-did the
                   notification itself; the rule never looked at the new code's own
                   side effects and never said WHY a cross-service call is impossible.
  costs FK         review_repair's synthetic todo_id "review_repair" broke every cost
                   row (fk_costs_todo): the row is now kept without the todo link.
Fixtures are synthetic shapes (no customer code).
"""
from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

from v2 import review_repair as rp
from v2 import review_rules_run as rrr
from v2 import spec_review_rules as rr

B2B_VIEWS = '''def create_learning_path(request):
    cur.execute("INSERT INTO dbo.MAS_B2B_LearningPath (name, companyId) VALUES (%s, %s)", (n, c))
    notify_new_path_added(learners)
    return ok()
'''
V1_APPROVE_NOTIFIES = '''public class AdvisorController
{
    public async Task<IActionResult> Approve(int id)
    {
        var path = new MAS_B2B_LearningPath { Name = d.Name };
        _context.MAS_B2B_LearningPath.Add(path);
        await _context.SaveChangesAsync();
        await NotifyNewPathAddedAsync(d.Name, ids);
        return Ok();
    }

    private async Task NotifyNewPathAddedAsync(string name, int[] ids)
    {
        await _notification.SendNotification(new SYSNotifications { title = name }, ids);
    }
}
'''
V1_APPROVE_SILENT = V1_APPROVE_NOTIFIES.replace("        await NotifyNewPathAddedAsync(d.Name, ids);\n", "")


def _added(src: str) -> list:
    return [(i + 1, ln) for i, ln in enumerate(src.splitlines()) if "MAS_B2B_LearningPath" in ln]


def _run(src: str, reasons: bool, extra_v1: dict = None) -> list:
    v1 = {"Controllers/AdvisorController.cs": src, **(extra_v1 or {})}
    return rr.duplicate_creators({"org/v1API": {"Controllers/AdvisorController.cs": _added(src)}},
                                 {"org/v1API": v1, "org/b2bService": {"lp/views.py": B2B_VIEWS}}, reasons=reasons)


def test_cross_service_copy_that_notifies_itself_is_minor_with_a_reason():
    fs = _run(V1_APPROVE_NOTIFIES, reasons=True)
    assert len(fs) == 1 and fs[0]["severity"] == "minor", fs
    p = fs[0]["problem"]
    assert "no client" in p and "b2bService" in p and "NotifyNewPathAddedAsync" in p
    assert fs[0]["client"] is False and fs[0]["own_side"]
    assert rp.for_project("p", fs) == []            # minor: reported to the owner, not repaired


def test_cross_service_copy_without_side_effects_stays_major_and_says_why():
    fs = _run(V1_APPROVE_SILENT, reasons=True)
    assert len(fs) == 1 and fs[0]["severity"] == "major"
    assert "cannot call that flow" in fs[0]["problem"] and "people are not notified" in fs[0]["problem"]
    assert "no client" in fs[0]["fix"]


def test_copy_with_a_client_for_the_other_service_stays_major():
    cfg = {"Settings/B2bSettings.cs": 'public string B2bServiceBaseUrl { get; set; } = "";'}
    fs = _run(V1_APPROVE_NOTIFIES, reasons=True, extra_v1=cfg)
    assert len(fs) == 1 and fs[0]["severity"] == "major" and fs[0]["client"] is True


def test_reasons_flag_off_keeps_the_old_finding():
    fs = _run(V1_APPROVE_NOTIFIES, reasons=False)
    assert len(fs) == 1 and fs[0]["severity"] == "major" and "no client" not in fs[0]["problem"]


def test_has_client_ignores_a_same_named_local_class():
    assert rr.has_client({"a.cs": "public class B2BService : IB2B {}"}, "org/b2bService") is False
    assert rr.has_client({"a.py": 'URL = os.environ["B2B_SERVICE_URL"]'}, "org/b2bService") is True
    assert rr.has_client({"a.cs": "class SuperAgentClient { HttpClient _http; }"}, "org/superagent") is True


SA_ADDED = {
    "app/schemas/advisor.py": [(0, "    company_id: int"),
                               (1, "class AdvisorContext(BaseModel):"),
                               (2, "    courses: list[AdvisorCourse] = Field(default_factory=list)"),
                               (3, "    employees: list[AdvisorEmployee] = Field(default_factory=list)"),
                               (4, "    context: AdvisorContext | None = None")],
    "app/agent/advisor.py": [(9, "    return prompt + ADVISOR_CONTEXT_PROMPT + json.dumps(context.model_dump())")],
}
V1_ADDED = {"Controllers/AdvisorController.cs": [
    (1, "        var options = await LoadOptionsAsync(companyId, ct);"),
    (2, '                ["context"] = options'),
    (3, "        return new AdvisorOptionsDto { Courses = courses, Employees = employees };")]}
FINDING = {"rule": "data_grounding", "severity": "major", "entities": ["course", "employee"], "route": "POST /x"}


def test_grounding_is_cleared_when_both_prs_feed_the_records():
    ev = rr.grounding_in_code(FINDING, SA_ADDED, {"org/v1API": V1_ADDED})
    assert ev and ev["key"] == "context" and ev["caller"] == "org/v1API", ev


def test_grounding_stays_when_the_caller_does_not_send_them():
    no_send = {"Controllers/AdvisorController.cs": [(1, "        var courses = 1; var employees = 2;"),
                                                    (2, '                ["company_id"] = companyId')]}
    assert rr.grounding_in_code(FINDING, SA_ADDED, {"org/v1API": no_send}) == {}
    assert rr.grounding_in_code(FINDING, {"a.py": [(1, "    courses: list[int] = []")]},
                                {"org/v1API": V1_ADDED}) == {}       # not put into the prompt, no employees


def test_grounding_needs_the_container_field_not_a_dto_of_the_same_names():
    dto_only = {"Controllers/AdvisorController.cs": [
        (1, '    [JsonPropertyName("courses")] public List<Opt> Courses { get; init; } = new();'),
        (2, '    [JsonPropertyName("employees")] public List<Opt> Employees { get; init; } = new();'),
        (3, '                ["company_id"] = companyId')]}
    assert rr.grounding_in_code(FINDING, SA_ADDED, {"org/v1API": dto_only}) == {}


def test_code_checked_plan_finding_gets_another_pass(monkeypatch):
    import asyncio
    import sys
    import types
    fake = types.ModuleType("db")
    fake.fetch_one = lambda *_a, **_k: {"id": "s", "tenant_id": "t", "session_id": "sess"}
    monkeypatch.setitem(sys.modules, "db", fake)
    from v2 import thread_followup
    monkeypatch.setattr(thread_followup, "parent_prs", lambda _p, **_k: [
        {"project_id": "p_v1", "pr_url": "u/452", "branch": "b_v1"}])
    g = {"rule": "data_grounding", "severity": "major", "contract": "c1", "producer": "p_sa", "consumers": ["p_v1"],
         "entities": ["course"], "route": "POST /x", "problem": "g", "fix": "f", "code_checked": True}

    async def fake_eval(_s, write=False):
        return {"findings": [g], "by_project": {"p_v1": [g]}, "heads": {}, "errors": []}
    monkeypatch.setattr(rrr, "evaluate_spec", fake_eval)
    calls = []

    async def fake_one(spec_id, tenant, pid, branch, task, dry):
        calls.append(pid)
        return {"project_id": pid, "ok": True, "pushed": True, "files": ["f"]}
    monkeypatch.setattr(rp, "_one", fake_one)
    from v2 import spec as spec_mod
    monkeypatch.setattr(spec_mod, "update_spec", lambda *_a, **_k: None)
    from security import audit
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)
    out = asyncio.run(rp.run("s", dry=False, max_cycles=2))
    assert calls == ["p_v1", "p_v1"] and out["notify"] is False


def test_cost_row_survives_a_todo_id_that_is_not_a_todo():
    from cost import meter

    class _FK(Exception):
        pgcode = "23503"

    rows = []
    n = {"i": 0}

    @contextmanager
    def _cur():
        cur = mock.MagicMock()
        cur.rowcount = 1
        n["i"] += 1
        first = n["i"] == 1

        def _exec(sql, params=None):
            if params and "INSERT INTO costs" in sql:
                if first:
                    raise _FK('insert or update on table "costs" violates foreign key constraint "fk_costs_todo"')
                rows.append(params)
        cur.execute.side_effect = _exec
        yield cur

    with mock.patch("cost.meter.db.get_cursor", _cur):
        meter.charge(spec_id="spec_x", todo_id="review_repair", project_id="p", tenant_id="t", kind="tokens",
                     model="m", amount_cents=1, input_tokens=10, output_tokens=5)
    assert rows and rows[-1][2] is None and '"todo_ref": "review_repair"' in rows[-1][13]
