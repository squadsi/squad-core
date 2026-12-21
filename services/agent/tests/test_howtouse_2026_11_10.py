"""howtouse 2026-11-10 (owner 10:42; Example v1API PR #429 / spec_89b5eb58857242d9):
every PR says how to use what it built, and the PR body tells the truth about the whole PR.

Synthetic records of the same shape as PR #429 (3 steps on one branch; a state class, a
BackgroundService, management endpoints on a controller, a StatePath-like setting, a
permission check). Before: no instructions at all, «Files changed (1)», step headings cut at
256 chars mid-word, and «[ ] … no work item was planned for this» for every criterion.
"""
import asyncio
import json

import pytest

from flags.registry import FLAGS as REGISTRY
from pr_lifecycle.pr import render_pr_body
from v2 import card_sentences as cs
from v2.orchestration import coverage_honesty as ch
from v2.orchestration import criteria_match as cm
from v2.orchestration import pr_body_truth as pbt
from v2.orchestration import pr_how_to_use as hu

FLAGS = ()

CTRL_PATCH = """@@ -40,6 +40,40 @@ namespace Acme.Api.Controllers
     }
\x20
+        [HttpGet("widget-batch/status")]
+        public IActionResult BatchStatus()
+        {
+            if (!HasPermission("Admin/Widgets", "WidgetManagement")) return BadRequest("No Permissions");
+            return Ok(_state.Snapshot());
+        }
+
+        [HttpPost("widget-batch/start")]
+        public IActionResult BatchStart() { _state.Start(); return Ok(_state.Snapshot()); }
+
+        [HttpPut("widget-batch/range")]
+        public IActionResult BatchRange([FromBody] BatchRangeRequest req)
+        {
+            if (req.From <= 0 || req.To < req.From) return BadRequest("invalid range");
+            return Ok(_state.SetRange(req.From, req.To));
+        }
"""
STATE_PATCH = """@@ -0,0 +1,20 @@
+public class WidgetBatchState
+{
+    public WidgetBatchState(IConfiguration cfg)
+    {
+        _path = cfg["WidgetBatch:StatePath"] ?? "App_Data/widget-batch.json";
+    }
+    public object Snapshot() => new { from = _from, to = _to, running = _running, processed = _processed };
+}
"""
PROGRAM_PATCH = """@@ -80,3 +80,5 @@
 builder.Services.AddScoped<IWidgetService, WidgetService>();
+builder.Services.AddSingleton<WidgetBatchState>();
+builder.Services.AddHostedService<WidgetBatchWorker>();
"""
WORKER_PATCH = """@@ -0,0 +1,6 @@
+public class WidgetBatchWorker : BackgroundService
+{
+    protected override async Task ExecuteAsync(CancellationToken ct) { }
+}
"""
FILES = [
    {"filename": "Api/Controllers/WidgetController.cs", "status": "modified", "additions": 17, "deletions": 0,
     "patch": CTRL_PATCH},
    {"filename": "Api/Handlers/WidgetBatchWorker.cs", "status": "added", "additions": 4, "deletions": 0,
     "patch": WORKER_PATCH},
    {"filename": "Api/Program.cs", "status": "modified", "additions": 2, "deletions": 0, "patch": PROGRAM_PATCH},
    {"filename": "Services/WidgetBatchState.cs", "status": "added", "additions": 8, "deletions": 0,
     "patch": STATE_PATCH},
]
CTRL_HEAD = '[ApiController]\n[Route("api/widgets")]\npublic class WidgetController : ControllerBase\n{\n}\n'
PREFIXES = {"Api/Controllers/WidgetController.cs": hu.class_prefix(CTRL_HEAD)}
SPEC = {"id": "spec_x", "user_message": "I want a background service over a range of widgets with endpoints."}
STEPS = [{"title": "Add batch state", "acceptance": ["state is safe"]},
         {"title": "Add BackgroundService", "acceptance": ["walks the range"]},
         {"title": "Add management endpoints", "acceptance": ["GET status returns JSON"]}]
MODEL = {
    "user_facing": True,
    "summary": "You can run a batch over a range of widgets and control it with the endpoints below.",
    "endpoints": [
        {"method": "GET", "path": "api/widgets/widget-batch/status", "purpose": "Read the job status",
         "auth": "Logged-in user with \x60WidgetManagement\x60", "request_body": None,
         "response_example": {"from": 1, "to": 50, "running": False, "processed": 0}},
        {"method": "POST", "path": "/api/widgets/widget-batch/start", "purpose": "Start the job", "auth": "same"},
        {"method": "PUT", "path": "api/widgets/widget-batch/range", "purpose": "Change the range", "auth": "same",
         "request_body": {"from": 1, "to": 50}, "response_example": {"from": 1, "to": 50}},
        {"method": "POST", "path": "api/widgets/widget-batch/stop", "purpose": "Stop the job (invented)"},
        {"method": "DELETE", "path": "api/widgets/widget-batch/status", "purpose": "wrong verb"},
    ],
    "config": [{"key": "WidgetBatch:StatePath", "where": "appsettings.json", "default": "App_Data/widget-batch.json",
                "required": False, "purpose": "Where the job state is saved"},
               {"key": "WidgetBatch:MaxParallel", "default": "4", "purpose": "invented"}],
    "setup": ["No migration — restart the API so \x60WidgetBatchWorker\x60 starts."],
    "background_jobs": [{"name": "WidgetBatchWorker", "start": "POST \x60/api/widgets/widget-batch/start\x60",
                         "status": "GET \x60/api/widgets/widget-batch/status\x60"}],
    "ui": [],
    "verify": ["Call status, then start, then status again and see \x60processed\x60 grow.",
               "Check \x60WidgetBatchMetrics\x60 in the logs."],
    "rollback": ["Stop the job, then remove the \x60AddHostedService<WidgetBatchWorker>\x60 line."],
    "short": ["Batch job for widgets: start/status endpoints under \x60/api/widgets/widget-batch\x60.",
              "Uses \x60WidgetBatchMetrics\x60 for progress."],
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    hu._CACHE.clear()
    cs._CACHE.clear()


def _llm(payload):
    async def _c(system, user):
        assert "DIFF:" in user and "widget-batch/status" in user and "FACTS" in user
        return payload
    return _c


def build(payload=MODEL):
    return asyncio.run(hu.build(spec=SPEC, steps=STEPS, files=FILES, prefixes=PREFIXES, call_llm=_llm(payload),
                                pr_no="#429"))


# ── facts ────────────────────────────────────────────────────────────────

def test_facts_from_added_lines():
    assert PREFIXES["Api/Controllers/WidgetController.cs"] == "api/widgets"
    fx = hu.facts(FILES, PREFIXES)
    assert {(r["method"], r["path"]) for r in fx["routes"]} == {
        ("GET", "api/widgets/widget-batch/status"), ("POST", "api/widgets/widget-batch/start"),
        ("PUT", "api/widgets/widget-batch/range")}
    assert fx["config"] == ["WidgetBatch:StatePath"]
    assert fx["hosted"] == ["WidgetBatchWorker"] and fx["bg_classes"] == ["WidgetBatchWorker"]
    assert "WidgetManagement" in fx["permissions"]
    assert set(fx["new_files"]) == {"Api/Handlers/WidgetBatchWorker.cs", "Services/WidgetBatchState.cs"}
    assert hu.route_files(FILES) == ["Api/Controllers/WidgetController.cs"]


def test_class_prefix_controller_token():
    assert hu.class_prefix('[Route("api/[controller]")]\npublic class OrdersController : C {}') == "api/Orders"
    assert hu.class_prefix("public class X {}") == ""


# ── grounding ────────────────────────────────────────────────────────────

def test_grounding_drops_invented_and_marks_unknown_names():
    md, short, st = build()
    assert st["endpoints"] == 3 and st["config"] == 1
    assert "POST api/widgets/widget-batch/stop" in st["dropped"]          # not in the diff → dropped
    assert "DELETE api/widgets/widget-batch/status" in st["dropped"]      # wrong verb → dropped
    assert "WidgetBatch:MaxParallel" in st["dropped"]
    assert "widget-batch/stop" not in md and "MaxParallel" not in md
    assert "\x60WidgetBatchMetrics\x60 ⚠️ _(not in the diff)_" in md        # unknown name marked
    assert "\x60WidgetBatchWorker\x60" in md and "\x60WidgetBatchWorker\x60 ⚠️" not in md
    assert all("WidgetBatchMetrics" not in x for x in short)               # card never shows an unverified name


def test_rendered_section_shape():
    md, _, _ = build()
    assert md.startswith(hu.HEADING + "\n")
    assert "| GET | \x60/api/widgets/widget-batch/status\x60 |" in md
    assert 'curl -s -X PUT "$BASE_URL/api/widgets/widget-batch/range"' in md
    assert "-d '{\"from\": 1, \"to\": 50}'" in md
    assert '"running": false' in md                                         # example response
    assert "**Settings**" in md and "\x60WidgetBatch:StatePath\x60" in md and "App_Data/widget-batch.json" in md
    assert "**Background job**" in md and "**Check it works**" in md
    assert "Revert this pull request (#429)." in md
    assert "3 endpoint(s) and 1 setting(s) confirmed" in md


def test_model_failure_gives_facts_only_section():
    async def boom(system, user):
        raise RuntimeError("down")
    md, short, st = asyncio.run(hu.build(spec=SPEC, steps=STEPS, files=FILES, prefixes=PREFIXES, call_llm=boom))
    assert st.get("facts_only") and st["endpoints"] == 3
    assert "\x60/api/widgets/widget-batch/status\x60" in md and "\x60WidgetBatch:StatePath\x60" in md
    assert any("3 new endpoint(s)" in x for x in short)


def test_nothing_user_facing_is_one_line():
    files = [{"filename": "src/util.ts", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+const b = 1;\n"}]
    md, short, _ = asyncio.run(hu.build(spec=SPEC, steps=STEPS, files=files,
                                        call_llm=_llm_any({"user_facing": False})))
    assert md.splitlines()[-1].startswith("Nothing to set up or call") and len(md.splitlines()) == 3
    assert short and short[0].startswith("Nothing to set up")


def _llm_any(payload):
    async def _c(system, user):
        return payload
    return _c


def test_model_cannot_claim_nothing_when_the_diff_has_routes():
    md, _, _ = build({"user_facing": False})
    assert "/api/widgets/widget-batch/status" in md


# ── placement + card ─────────────────────────────────────────────────────

def test_pr_body_places_how_to_use_near_the_top():
    md, _, _ = build()
    body = render_pr_body(spec_title="t", spec_id="spec_x", change_summary="**Files changed (4)**",
                          requested_by_name="Alex", original_task="do it", final=True, how_to_use=md)
    assert body.index("**Requested by:**") < body.index("## How to use") < body.index("## Original request") \
        < body.index("## What changed")
    assert "## How to use" not in render_pr_body(spec_title="t", spec_id="s", change_summary="x")


def test_localize_md_keeps_heading_and_code(monkeypatch):
    seen = []

    async def tr(text, lang):
        seen.append((lang, text))
        return "ترجمة " + text
    md, _, _ = build()
    out = asyncio.run(hu.localize_md(md, "ar", translate=tr))
    assert out.startswith(hu.HEADING + "\n") and seen and seen[0][0] == "ar" and "ترجمة" in out
    assert asyncio.run(hu.localize_md(md, "en", translate=tr)) == md


def test_technical_brief_uses_step_headings(monkeypatch):
    from v2.orchestration import spec_pipeline as sp
    plan = json.dumps({"machine_plan": {"files_to_modify": [{"path": "a.cs", "change_intent": "add x"}],
                                        "acceptance_criteria": ["works"], "risk_level": "LOW"}})
    mss = {f"ms_{i}": {"id": f"ms_{i}", "todo_id": f"todo_{i}", "title": "x" * 256, "plan": plan} for i in (1, 2, 3)}
    monkeypatch.setattr("v2.spec.get_milestone", lambda mid: mss.get(mid))
    import sys  # noqa: PLC0415 — import-order safe: patch the module object the lazy import resolves

    import v2.spec  # noqa: PLC0415, F401
    monkeypatch.setattr(sys.modules["v2.spec"], "get_milestone", lambda mid: mss.get(mid))
    monkeypatch.setattr(pbt, "_todo_title", lambda tid: f"Short title {tid[-1]}")
    out = sp._milestone_technical_brief(["ms_1", "ms_2", "ms_3"], actual_files_changed=["a.cs", "b.cs", "c.cs", "d.cs"])
    assert "**Files changed (4)**" in out
    assert "### Step 1 — Short title 1" in out and "### Step 3 — Short title 3" in out and "x" * 50 not in out


def test_v2_finalize_passes_the_whole_pr_files():
    import inspect

    from v2.orchestration import spec_pipeline as sp
    from v2.orchestration import spec_pipeline_v2 as v2p
    assert '"files_changed": _pbt_union(milestones_per_project.get(pid, [last_ms]), last_ms)' in inspect.getsource(v2p)
    src = inspect.getsource(sp._open_pr_after_final_approval)
    assert "_pbt.pr_files(files_changed, _cmp)" in src and "how_to_use=await _hwu.section_for_pr(" in src


# ── acceptance criteria → steps ──────────────────────────────────────────

CRIT = ["The owner can get the batch job status: range, running or stopped, current course, and counts",
        "One failing course does not stop the rest of the range",
        "The invoice PDF shows the VAT number"]
TODOS = [("Add batch draft job state", "Shared state: range from/to, running or stopped, current course id, counts."),
         ("Add BackgroundService for the range", "Walks the range; a failing course is recorded and the worker "
          "does not stop, it continues with the rest of the range."),
         ("Add management endpoints", "Endpoints so the owner can get the status: range, running or stopped, "
          "current course and counts; run and stop the batch job.")]
STATES = {t.lower(): "completed" for t, _ in TODOS}


def test_criteria_without_mapping_are_matched_by_wording():
    rep = ch.classify(CRIT, [{"criterion": c, "covered_by_todo_titles": []} for c in CRIT], CRIT, STATES, TODOS)
    v = {r["idx"]: r for r in rep}
    assert v[1]["verdict"] == ch.DELIVERED and v[1]["detail"] == "delivered by step 3"
    assert v[2]["verdict"] == ch.DELIVERED and "Add BackgroundService for the range" in v[2]["todos"]
    assert v[2]["detail"] == "delivered by step 2"
    assert v[3]["verdict"] == ch.UNVERIFIED          # no mapping at all and no wording match → unknown, not "not planned"
    sec = ch.render_pr_section(rep)
    assert "- [x] The owner can get the batch job status" in sec and "no work item was planned" not in sec


def test_matcher_needs_real_overlap():
    assert cm.match("The invoice PDF shows the VAT number", TODOS) == []
    assert cm.match("", TODOS) == []


def test_prose_names_and_routes_are_grounded_too():
    fx = hu.facts(FILES, PREFIXES)
    eps = [{"path": "/" + r["path"]} for r in fx["routes"]]
    st = {"unverified": []}
    out = hu.mark("Call POST api/widgets/widget-batch/start, then POST api/widgets/widget-batch/stop. Needs "
                  "Admin/Widgets and the WidgetBatchState.Snapshot() call; see WidgetBatchMetrics and e.g. "
                  "appsettings.json or https://example.com/a/b.", fx, eps, st)
    assert "POST \x60/api/widgets/widget-batch/start\x60," in out                     # verified route → code
    assert "\x60/api/widgets/widget-batch/stop\x60 ⚠️" in out                          # not in the diff
    assert "\x60WidgetBatchState.Snapshot()\x60" in out and "\x60WidgetBatchState.Snapshot()\x60 ⚠️" not in out
    assert "\x60WidgetBatchMetrics\x60 ⚠️" in out and "https://example.com/a/b" in out
    assert "appsettings.json ⚠️" not in out and "e.g. ⚠️" not in out
    assert "Admin/Widgets" in out    # literal "Admin/Widgets" is in the diff
    assert set(st["unverified"]) == {"/api/widgets/widget-batch/stop", "WidgetBatchMetrics"}


def test_method_and_path_inside_a_span_stay_one_span():
    fx = hu.facts(FILES, PREFIXES)
    eps = [{"path": "/" + r["path"]} for r in fx["routes"]]
    st = {"unverified": []}
    out = hu.mark("Call \x60GET api/widgets/widget-batch/status\x60 a few times, then \x60PUT /api/widgets/nope\x60.",
                  fx, eps, st)
    assert out.startswith("Call \x60GET api/widgets/widget-batch/status\x60 a few times")
    assert out.count("\x60") == 4 and st["unverified"] == ["PUT /api/widgets/nope"]


def test_by_steps_wording():
    steps = [("A", ""), ("B", ""), ("C", "")]
    assert cm.by_steps(["C", "A"], steps) == "delivered by steps 1 and 3"
    assert cm.by_steps(["B"], steps) == "delivered by step 2"


def test_default_with_backticks_is_not_double_wrapped():
    line = hu._cfg_md({"key": "K:P", "default": "\x60a/b.json\x60 under the cwd", "default_ok": True, "purpose": "p"})
    assert "\x60\x60" not in line and "default \x60a/b.json\x60 under the cwd" in line
