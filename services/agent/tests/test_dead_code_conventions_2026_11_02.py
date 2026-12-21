"""Dead code vs framework conventions + the goal card's dead-file list (2026-11-02).

Owner (Alex), Acme goal 1, decision 417: "⚠️ this goal isn't clean yet — 158 dead
lines (> 150)". The two files: a MediatR handler (IRequestHandler<…Query> — the query is
sent from a controller, MediatR registered by assembly scan: USED) and a static helper
referenced only by its own unit tests (really dead, 97 lines < 150). The card now lists
the files (path · lines · why + link) with 🗑️ احذفهم (خطوة تنظيف) / 📌 مش ميت، خلّيه.
Fixtures are synthetic (shape of the case, not the customer's code)."""
import asyncio

from chat import actions, cards
from initiatives import dead_review, done_refresh
from initiatives import step_bounds as sb


def _lines(n):
    return "\n".join("    // x" for _ in range(n))


HANDLER = ("using MediatR;\nnamespace Api.Features.Funnels.Handlers;\n"
           "public class GetFunnelsWithGraphIssuesHandler : IRequestHandler<"
           "GetFunnelsWithGraphIssuesQuery, List<FunnelGraphIssuesFunnelDto>>\n{\n"
           + _lines(55) + "\n}\n")
QUERY = ("public class GetFunnelsWithGraphIssuesQuery : IRequest<List<FunnelGraphIssuesFunnelDto>>\n"
         "{ }\npublic class FunnelGraphIssuesFunnelDto { }\n")
CONTROLLER = ("[ApiController]\n[Route(\"api/[controller]\")]\npublic class FunnelsController : "
              "ControllerBase\n{\n  public async Task<IActionResult> GetFunnelsWithGraphIssues() =>"
              " Ok(await _m.Send(new GetFunnelsWithGraphIssuesQuery(1, 2)));\n}\n")
PROGRAM = ("builder.Services.AddMediatR(cfg => cfg.RegisterServicesFromAssemblies("
           "Assembly.GetExecutingAssembly()));\n")
VALIDATOR = ("namespace Services;\npublic class FunnelLoopIssue { }\npublic static class "
             "FunnelLoopValidator\n{\n  public static List<FunnelLoopIssue> FindLoops() => new();\n"
             + _lines(90) + "\n}\n")
CASE = {
    "Api/Features/Funnels/Handlers/GetFunnelsWithGraphIssuesHandler.cs": HANDLER,
    "Api/Features/Funnels/Queries/GetFunnelsWithGraphIssuesQuery.cs": QUERY,
    "Api/Controllers/FunnelsController.cs": CONTROLLER,
    "Api/Program.cs": PROGRAM,
    "Services/Services/FunnelLoopValidator.cs": VALIDATOR,
    "Services.Tests/FunnelLoopValidatorTests.cs": "var r = FunnelLoopValidator.FindLoops();\n",
}
ADDED = ["Api/Features/Funnels/Handlers/GetFunnelsWithGraphIssuesHandler.cs",
         "Services/Services/FunnelLoopValidator.cs"]
REPO = "acme/acmev1"


def _dead(files, added=None, keep=()):
    return {d["file"]: d for d in sb.dead_code(files, added or list(files), keep)}


def test_regression_decision_417_handler_is_used_static_helper_is_dead():
    dead = _dead(CASE, ADDED)
    assert list(dead) == ["Services/Services/FunnelLoopValidator.cs"]
    assert dead["Services/Services/FunnelLoopValidator.cs"]["why"].startswith(
        "nothing references FunnelLoopIssue, FunnelLoopValidator")     # tests don't count
    rep = sb.hygiene_report([], [], {}, {REPO: CASE}, {REPO: ADDED}, {})
    v = sb.hygiene_verdict(rep, max_dead=150)
    assert v["ok"] and v["dead_lines"] < 150


def test_handler_whose_request_nobody_sends_is_dead():
    files = {k: v for k, v in CASE.items() if k != "Api/Controllers/FunnelsController.cs"}
    assert ADDED[0] in _dead(files, ADDED)


def test_controller_and_razor_page_are_routed():
    files = {"Api/Controllers/ReportsController.cs": "[ApiController]\npublic class "
             "ReportsController : ControllerBase { }\n",
             "Web/Pages/Index.cshtml.cs": "public class IndexModel : PageModel { }\n"}
    assert _dead(files) == {}


def test_validator_and_notification_handler():
    files = {"A/CreateFunnelValidator.cs": "public class CreateFunnelValidator : "
             "AbstractValidator<CreateFunnelCommand> { }\n",
             "A/CreateFunnelCommand.cs": "public record CreateFunnelCommand(string Name);\n",
             "A/FunnelsController.cs": "x => _m.Send(new CreateFunnelCommand(n));\n",
             "A/OnCreated.cs": "public class OnCreated : INotificationHandler<FunnelCreated> { }\n",
             "A/FunnelCreated.cs": "public class FunnelCreated : INotification { }\n",
             "A/Svc.cs": "await _m.Publish(new FunnelCreated());\n"}
    assert set(_dead(files, ["A/CreateFunnelValidator.cs", "A/OnCreated.cs"])) == set()


def test_ef_configuration_needs_the_assembly_scan():
    cfg = {"Data/FunnelConfig.cs": "public class FunnelConfig : IEntityTypeConfiguration<Funnel> "
           "{ }\n"}
    assert "Data/FunnelConfig.cs" in _dead(cfg)
    scan = {**cfg, "Data/Db.cs": "mb.ApplyConfigurationsFromAssembly(typeof(Db).Assembly);\n"}
    assert "Data/FunnelConfig.cs" not in _dead(scan, ["Data/FunnelConfig.cs"])


def test_di_assembly_scan_registers_an_injected_interface():
    svc = {"S/FunnelGraph.cs": "public class FunnelGraph : IFunnelGraph, IDisposable { }\n",
           "S/IFunnelGraph.cs": "public interface IFunnelGraph { }\n",
           "S/Uses.cs": "public Uses(IFunnelGraph g) { }\n"}
    assert "S/FunnelGraph.cs" in _dead(svc, ["S/FunnelGraph.cs"])           # no scan: dead
    scan = {**svc, "S/Program.cs": "services.Scan(s => s.FromAssemblyOf<Program>().AddClasses()"
            ".AsImplementedInterfaces());\n"}
    assert _dead(scan, ["S/FunnelGraph.cs"]) == {}


def test_angular_component_selector_route_pipe_and_unused():
    comp = ("@Component({\n  selector: 'app-funnel-card',\n  templateUrl: './x.html'\n})\n"
            "export class FunnelCardComponent { }\n")
    files = {"src/app/funnel-card.component.ts": comp,
             "src/app/list.component.html": "<div><app-funnel-card [f]=\"f\"></app-funnel-card></div>",
             "src/app/graph.component.ts": "@Component({ selector: 'app-graph' })\nexport class "
             "GraphComponent { }\n",
             "src/app/app.routes.ts": "{ path: 'g', loadComponent: () => import('./graph.component')"
             ".then(m => m.GraphComponent) }\n",
             "src/app/ago.pipe.ts": "@Pipe({ name: 'ago', standalone: true })\nexport class AgoPipe { }\n",
             "src/app/row.component.html": "<span>{{ t | ago }}</span>",
             "src/app/orphan.component.ts": "@Component({ selector: 'app-orphan' })\nexport class "
             "OrphanComponent { }\n",
             "src/app/orphan.component.spec.ts": "TestBed.createComponent(OrphanComponent)\n"}
    added = ["src/app/funnel-card.component.ts", "src/app/graph.component.ts", "src/app/ago.pipe.ts",
             "src/app/orphan.component.ts"]
    assert set(_dead(files, added)) == {"src/app/orphan.component.ts"}


def test_dto_named_only_in_a_json_config_or_cshtml_is_used():
    files = {"A/WebhookDto.cs": "public class WebhookDto { }\n",
             "A/hooks.json": "{\"type\": \"WebhookDto\"}",
             "B/RowVm.cs": "public class RowVm { }\n", "B/Views/Row.cshtml": "@model RowVm\n"}
    assert _dead(files, ["A/WebhookDto.cs", "B/RowVm.cs"]) == {}


def test_tarball_keeps_templates():
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in (("r-abc/src/a.component.html", "<x>"), ("r-abc/img.png", "x")):
            data = body.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    assert sb.files_from_tarball(buf.getvalue()) == {"src/a.component.html": "<x>"}


def test_kept_files_never_count_again():
    rep = sb.hygiene_report([], [], {}, {REPO: CASE}, {REPO: ADDED}, {},
                            kept=[f"{REPO}:Services/Services/FunnelLoopValidator.cs".upper()])
    assert rep["dead"] == []


def _rep(n_lines=200):
    return {"zombies": [], "duplicates": [], "unverified_deletes": [],
            "dead": [{"repo": REPO, "file": "Services/Services/FunnelLoopValidator.cs",
                      "lines": n_lines, "why": "nothing references FunnelLoopValidator"}]}


def test_card_lists_dead_files_with_link_and_buttons():
    ar = sb.hygiene_lines(_rep(200), "ar")
    assert "الهدف مش خالص" in ar and sb.DEAD_MARK in ar
    assert "acmev1/Services/Services/FunnelLoopValidator.cs · 200 سطر" in ar
    assert "https://github.com/acme/acmev1/blob/HEAD/Services/Services/" \
           "FunnelLoopValidator.cs" in ar
    c = cards.build("milestone_done", "مشروع…\n" + ar + "\nخلص؟", iid="ini_x", did=417, lang="ar")
    labels = [b["label"] for b in c.options()]
    assert labels == ["✅ خلص", "✏️ في شي ناقص", "🗑️ احذفهم (خطوة تنظيف)", "📌 مش ميت، خلّيه"]
    en = sb.hygiene_lines(_rep(97), "en")          # under the limit: clean, still listed
    assert en.startswith("🧹 Hygiene: no stray PRs or duplicate clients; dead code is under")
    assert "FunnelLoopValidator.cs · 97 lines" in en
    plain = cards.build("milestone_done", "all merged. Is it done?", iid="i", did=1)
    assert [b["key"] for b in plain.options()] == ["approve", "change"]


def test_hygiene_body_keeps_the_list():
    hb = done_refresh.hygiene_body({"report": _rep(), "verdict": {"ok": False}})
    assert hb["dead_files"] == 1 and hb["dead"][0]["file"].endswith("FunnelLoopValidator.cs")


def test_cleanup_button_is_a_change_with_the_file_list():
    note = dead_review.cleanup_note(_rep()["dead"])
    assert note.startswith("Cleanup: delete the dead code") and "FunnelLoopValidator.cs" in note
    assert dead_review.cleanup_note([]) == ""
    assert actions.command_for("milestone_done", "dead_rm", "ini_x", 417, note) == (
        "change", f"ini_x {note}")
    assert "dead_rm" in cards.outcome_line("milestone_done", "dead_rm", "Alex", "", "", "ar") or \
        cards.outcome_line("milestone_done", "dead_rm", "Alex", "", "", "ar").startswith("🗑️")


def test_keep_button_records_and_refreshes_in_place(monkeypatch):
    from initiatives import store
    dec = {"id": 417, "decision_type": "milestone_done", "status": "proposed", "feature_id": 27,
           "body": {"hygiene": {"ok": False, "dead": _rep()["dead"]}}}
    monkeypatch.setattr(store, "get_decision", lambda t, d: dec)
    rec, refreshed = [], []
    monkeypatch.setattr(dead_review, "record_kept", lambda e, f, **k: rec.append((e, f, k)))

    async def refresh(t, d, **k):
        refreshed.append(d)
        return {"after": {"ok": True}}
    monkeypatch.setattr(done_refresh, "refresh", refresh)
    a = {"id": "a1", "decision_id": 417, "initiative_id": "ini_x", "kind": "milestone_done"}
    res = asyncio.run(dead_review.keep("t", a, {"id": "u1"}, "ar"))
    assert res.ok and res.state == "kept" and "خلّيناه" in res.reply and "✅ خلص" in res.reply
    assert rec == [(27, [f"{REPO}:Services/Services/FunnelLoopValidator.cs"],
                    {"user_id": "u1", "decision_id": 417})]
    assert refreshed == [417]
    dec["status"] = "active"                     # decided meanwhile → nothing recorded
    res2 = asyncio.run(dead_review.keep("t", a, {"id": "u1"}, "ar"))
    assert not res2.ok and len(rec) == 1
