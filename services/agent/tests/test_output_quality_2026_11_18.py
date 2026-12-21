"""Squad output quality — 2026-11-18 owner report (a 3-repo request: Angular front,
.NET back end, stateless Python agent). Anonymized synthetic fixtures; no network, no DB.

1. contract field reads are attributed PER CALL (call_fields), unknown ≠ violation;
2. an unresolved-base call whose tail a producer serves is UNKNOWN, never route_not_served,
   and a contract-less "? ↔ ?" row never reaches the card;
3. a project's blocker (needs_migration) holds only that project's PR; EF ops on tables
   the change never mentions are trimmed so an additive migration is generated;
4. owner cards carry a plain cause, never a shell command; "0 Error(s)" is not a failure;
   the language layer never translates a shell line;
5. one card: top 3 contract problems + "N more in the PR", one-language honest notes.
"""
import json

import pytest

from v2 import migration_autogen as ma
from v2.contracts import call_fields as cf
from v2.contracts import drift_explain as dx
from v2.contracts import dto_guard as dg
from v2.contracts import finalize_gate as fg
from v2.contracts import route_existence as rx
from v2.contracts import typescript as ts
from v2.orchestration import pr_ready_gate as prg

FLAGS = ()


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)


SVC = """import { Injectable } from '@angular/core';
export interface ChatReply { sessionId: number; reply: string; draft?: any; title: string; }
export interface ChatSession { id: number; title: string; updatedAt: string; draftStatus: string; }
export interface ChatState { assigned?: number[]; planId?: number; draftStatus?: string; id?: number;
  title?: string; sessionId?: number; reply?: string; draft?: any; updatedAt?: string; edited?: boolean; }
@Injectable({ providedIn: 'root' })
export class HelperService {
  private baseUrl = `${environment.apiUrl}api/helper`;
  constructor(private http: HttpClient) {}
  sendMessage(body: any): Observable<ChatReply> {
    return this.http.post<ChatReply>(`${this.baseUrl}/messages`, body);
  }
  listSessions(): Observable<ChatSession[]> {
    return this.http.get<ChatSession[]>(`${this.baseUrl}/sessions`);
  }
  getSession(id: number): Observable<ChatState> {
    return this.http.get<ChatState>(`${this.baseUrl}/sessions/${id}`);
  }
  rename(id: number, title: string) {
    return this.http.put<ChatState>(`${this.baseUrl}/sessions/${id}/title`, { title });
  }
  approve(id: number, draft: any): Observable<ChatState> {
    return this.http.post<ChatState>(`${this.baseUrl}/sessions/${id}/approve`, draft);
  }
}"""

CMP = """export class HelperComponent {
  send() {
    this.helper.sendMessage({ message: this.text, sessionId: this.sessionId }).subscribe({
      next: (res) => { this.sessionId = res.sessionId; this.messages.push({ content: res.reply }); },
      error: () => {}
    });
  }
  load(id: number) {
    this.helper.getSession(id).subscribe(s => { this.session = s; this.edited = s.edited; });
  }
  rename(s: any) { this.helper.rename(s.id, s.title).subscribe(() => this.reload()); }
  async approve() {
    const r = await firstValueFrom(this.helper.approve(this.sessionId, this.draft));
    this.planId = r.planId;
    this.assigned = r.assigned;
  }
}"""


def _diff(text):
    return "--- /dev/null\n+++ b/x\n@@ -0,0 +1,99 @@\n" + "\n".join("+" + ln for ln in text.split("\n"))


DIFF = {"src/app/services/helper.service.ts": _diff(SVC),
        "src/app/components/helper/helper.component.ts": _diff(CMP)}


# ── 1. per-call field attribution ──────────────────────────────────────────
def test_each_call_reads_only_its_own_fields():
    msg = cf.fields_for_call(DIFF, "POST", "/api/helper/messages")
    assert msg["fields"] == {"sessionId", "reply"} and msg["source"] == "reads"
    appr = cf.fields_for_call(DIFF, "POST", "/api/helper/sessions/{sessionId}/approve")
    assert appr["fields"] == {"planId", "assigned"}       # never the messages call's fields
    one = cf.fields_for_call(DIFF, "GET", "/api/helper/sessions/{sessionId}")
    assert one["fields"] == {"edited"}


def test_unattributable_call_is_unknown_not_a_violation():
    # rename: the answer is never read and ChatState has no required member → unknown
    assert cf.fields_for_call(DIFF, "PUT", "/api/helper/sessions/{sessionId}/title") is None
    # a list endpoint is unknown too (no object treaty to compare)
    assert cf.fields_for_call(DIFF, "GET", "/api/helper/sessions") is None
    assert dg.consumer_fields_for(DIFF, "PUT", "/api/helper/sessions/{sessionId}/title") == set()
    tv = dg.detect_treaty_violation({"id", "title"}, set(),
                                    dg.consumer_fields_for(DIFF, "PUT", "/api/helper/sessions/{sessionId}/title"))
    assert tv["violation"] is False


def test_real_mismatch_is_still_caught():
    # the back end answers approve with {planId} only → "assigned" is a real missing field
    tv = dg.detect_treaty_violation({"planId", "draftStatus"}, set(),
                                    dg.consumer_fields_for(DIFF, "POST", "/api/helper/sessions/{sessionId}/approve"))
    assert tv["violation"] is True and tv["consumer_undeclared"] == ["assigned"]


def test_shared_interface_compares_required_members_only():
    svc = SVC.replace("sendMessage(body: any)", "sendMessage(body: any)")
    cmp = "export class X { go() { this.helper.sendMessage({}).subscribe(r => this.last = r); } }"
    d = {"a.service.ts": _diff(svc), "b.component.ts": _diff(cmp)}
    got = cf.fields_for_call(d, "POST", "/api/helper/messages")
    assert got["source"] == "interface" and got["fields"] == {"sessionId", "reply", "title"}


def test_url_tail_and_suffix_match():
    assert cf.url_tail("`${this.base}/sessions/${id}/title`") == ("/sessions/{p}/title", True)
    assert cf.url_tail("'/api/x'") == ("/api/x", False)
    assert cf.url_tail("this.base + '/x/' + id") == ("/x/{p}", True)
    assert cf.path_matches("/sessions/{p}", True, "/api/helper/sessions/{id}") > 0
    assert cf.path_matches("/sessions/{p}", False, "/api/helper/sessions/{id}") == 0



CS = """[ApiController]
[Route("api/helper")]
public class HelperController : ControllerBase
{
    [HttpPost("messages")]
    public async Task<IActionResult> Send([FromBody] SendDto dto)
    {
        return Ok(new { sessionId = s.Id, reply = r.Reply, draft = r.Draft, title = s.Title });
    }

    [HttpPost("sessions/{sessionId:int}/approve")]
    public async Task<IActionResult> Approve(int sessionId)
    {
        return Ok(new { learningPathId = lp.Id, draftStatus = "approved" });
    }
}"""


def test_producer_fields_are_per_action():
    d = {"Api/Controllers/HelperController.cs": _diff(CS)}
    appr = cf.producer_fields_for(d, "POST", "/api/helper/sessions/{sessionId}/approve")
    assert appr["fields"] == {"learningPathId", "draftStatus"}           # not the messages action's fields
    msg = cf.producer_fields_for(d, "POST", "/api/helper/messages")
    assert msg["fields"] == {"sessionId", "reply", "draft", "title"}
    assert cf.producer_fields_for(d, "DELETE", "/api/helper/sessions/{sessionId}") is None
    tv = dg.detect_treaty_violation({"assignedEmployees", "draftStatus", "learningPathId"},
                                    dg.producer_fields_for(d, "POST", "/api/helper/sessions/{sessionId}/approve"), set())
    assert tv["producer_missing"] == ["assignedEmployees"]                # a real gap stays visible


# ── 2. unresolved routes are info, never blockers ──────────────────────────
POOL = [{"path": "api/helper/sessions"}, {"path": "api/helper/sessions/{sessionId}"},
        {"path": "api/helper/messages"}, {"path": "api/helper/sessions/{sessionId}/title"}]


def test_prettier_wrapped_call_reads_the_call_itself():
    svc = ("export class S {\n  list() {\n    return this.http.get<Row[]>(\n      \x60\x24{this.base}/sessions\x60,\n"
           "      this.auth.headers()\n    );\n  }\n}")
    d = {"s.service.ts": _diff(svc)}
    f = next(x for x in ts.extract_consumer_facts(d) if x.url == "/sessions")
    out = {}
    assert rx.unresolved_call(f, f.url, POOL, "GET /sessions", out, d) is True
    assert out["unresolved"] == ["GET /sessions"]
    lit = {"s.service.ts": _diff("x = this.http.get<Row[]>(\n  '/sessions'\n);")}
    assert cf.call_base_unknown(lit, "GET", "/sessions") is False


def test_concrete_short_path_stays_a_mismatch():
    assert rx.base_unresolved("/sessions", "this.http.get('/sessions')") is False
    # TICKET-404: the literal starts at the API root (/v1/…), so the shorter path IS the call
    assert rx.consumer_tail_of_served("/v1/tickets", [{"path": "api/settings/tickets"}]) is False


def test_contractless_unattributed_row_never_reaches_the_card():
    rows = [{"reason": "route_not_served", "endpoint": "GET /sessions"}]
    assert dx.drop_unattributed(rows, {}) == []
    items = dx.build(residual=[], catches=rows, contracts=[], project_names={}, todo_ids=[], todo_diffs={})
    assert items == []


# ── 3. per-PR blockers + additive migrations ───────────────────────────────
def _an():
    return {"success_gate": {"status": "blocked", "reasons": ["blocker:needs_migration"], "positive": False,
                             "prs": [{"url": "https://github.com/o/front/pull/1", "project_id": "proj_front"},
                                     {"url": "https://github.com/o/back/pull/2", "project_id": "proj_back"},
                                     {"url": "https://github.com/o/agent/pull/3", "project_id": "proj_agent"}]},
            "sg_blocker:needs_migration:proj_back": {"kind": "needs_migration", "ref": "proj_back",
                                                     "detail": "Data/Context.cs"}}


def test_migration_blocker_holds_only_its_own_pr():
    kinds = lambda u: [r["kind"] for r in prg.reasons(_an(), pr_url=u)]  # noqa: E731
    assert "needs_migration" in kinds("https://github.com/o/back/pull/2")
    for u in ("https://github.com/o/front/pull/1", "https://github.com/o/agent/pull/3"):
        assert "needs_migration" not in kinds(u) and "blocked" not in kinds(u)


EF = """public partial class AddHelperChat : Migration
{
    protected override void Up(MigrationBuilder migrationBuilder)
    {
        migrationBuilder.AlterColumn<string>(
            name: "Notes",
            table: "LegacyOrders",
            type: "nvarchar(max)",
            nullable: true,
            oldClrType: typeof(string));

        migrationBuilder.CreateTable(
            name: "HELPER_Sessions",
            columns: table => new
            {
                Id = table.Column<int>(type: "int", nullable: false),
                Title = table.Column<string>(type: "nvarchar(max)", nullable: true)
            },
            constraints: table =>
            {
                table.PrimaryKey("PK_HELPER_Sessions", x => x.Id);
            });
    }

    protected override void Down(MigrationBuilder migrationBuilder)
    {
        migrationBuilder.DropTable(
            name: "HELPER_Sessions");

        migrationBuilder.AlterColumn<string>(
            name: "Notes",
            table: "LegacyOrders",
            type: "nvarchar(500)",
            nullable: true);
    }
}"""


def test_additive_new_table_is_generated_despite_unrelated_drift():
    assert ma.classify_migration(EF, "ef") == "destructive"            # the old refusal
    mentioned = ma.mentioned_names({"Data/Context.cs": "+ public DbSet<Session> HELPER_Sessions { get; set; }"}, [])
    new, trimmed = ma.trim_out_of_scope(EF, mentioned)
    assert trimmed == [{"op": "AlterColumn", "table": "LegacyOrders"}]
    assert "LegacyOrders" not in new and "CreateTable" in new and "DropTable" in new
    assert ma.classify_migration(new, "ef") == "additive"


def test_destructive_op_on_a_table_the_change_mentions_still_refuses():
    mentioned = ma.mentioned_names({"Models/Order.cs": "+ // LegacyOrders.Notes shortened"}, [])
    new, trimmed = ma.trim_out_of_scope(EF, mentioned)
    assert trimmed == [] and ma.classify_migration(new, "ef") == "destructive"


# ── 4. no raw commands, no false failures ──────────────────────────────────
def _row(cmd, out):
    return {"decision": {"tool": "bash", "args": {"command": cmd}}, "response_raw": out, "created_at": "x"}


def test_successful_build_and_css_are_not_failures():
    rows = [_row("cd /w && dotnet build", "Build succeeded.\n    0 Warning(s)\n    0 Error(s)"),
            _row("cd /; git log --oneline -1; git diff HEAD~2..HEAD -- a.scss | tail -100",
                 "+  color: var(--mdc-theme-error, #f44336);")]
    assert prg.failed_from_rows(rows) is None


def test_card_shows_a_plain_cause_never_the_command():
    failed = prg.failed_from_rows([_row("python3 - <<'E'\np='Api/Controllers/X.cs'\nE",
                                        "src/X.cs(12,5): error CS1002: ; expected\nBuild FAILED.")])
    assert failed is not None
    s = " ".join(prg.sentences("https://github.com/o/back/pull/2", [{"kind": prg.BUILD_RED}], failed))
    assert "python3" not in s and "<<" not in s and "X.cs" not in s
    assert "What failed: the build Squad ran for this repository reported errors." in s
    # a migration / unverified hold is never "explained" by an unrelated failed command
    s2 = " ".join(prg.sentences("https://github.com/o/back/pull/2", [{"kind": "needs_migration"}], failed))
    assert "What failed" not in s2


def test_language_layer_never_translates_a_shell_line():
    from v2.language_layer import _protect_code
    txt = "What failed: cd /; git log --oneline -1; git diff HEAD~2..HEAD -- a.scss | tail -100 — done."
    prot, rep = _protect_code(txt)
    assert "git log" not in prot and any("git log --oneline" in v for v in rep.values())
    prose, _ = _protect_code("Please head to the page and review the change.")
    assert "head to the page" in prose


# ── 5. one card ────────────────────────────────────────────────────────────
def _item(n, proven=True):
    return {"contract_id": f"c{n}", "label": f"Call {n}", "endpoint": f"GET /x{n}", "kind": "mismatch" if proven else "unconfirmed",
            "producer": {"name": "Back"}, "consumers": [{"name": "Front"}], "issues": [
                {"side": "consumer", "reason": "field_drift", "proven": proven, "tech": f"t{n}", "plain": f"p{n}",
                 "todo": f"do {n}", "fields": {}}], "fields": {}, "impact": "the page breaks",
            "blamed_todo_ids": [], "project_ids": [], "hold_project_ids": [], "shape": {"request": "", "response": ""}}


def test_card_lists_top_three_and_points_to_the_pr():
    lines = dx.summary_block({"explain": True, "items": [_item(i) for i in range(1, 6)], "level": "technical"})
    txt = "\n".join(lines)
    assert "Call 3" in txt and "Call 4" not in txt and "2 more in the pull request" in txt


def test_honest_notes_have_one_language():
    m = fg.honest_customer_message(["c1"], items=[{"contract_id": "c1", "endpoint": "GET /x"}])
    assert "\n" not in m and "الموعودة" not in m
    assert "الواجهة" not in fg.unserved_route_customer_message(["GET /x"])


def test_card_fixtures_are_anonymized():
    blob = json.dumps(DIFF) + EF
    for word in ("advisor", "example", "studyportal", "superagent", "v1api"):
        assert word not in blob.lower()


# ── 6. honest consequence: a field-only difference is not "fails to load" ─────
def test_missing_response_field_says_the_field_is_absent_not_that_loading_fails():
    iss = [{"fields": {"response_missing": ["draftStatus"]}}]
    names = dx.field_only_names({"response_missing": ["draftStatus"]}, iss)
    assert names == ["draftStatus"]
    txt = dx._impact("GET", "Helper list sessions", True, names)
    assert "fail to load" not in txt and "`draftStatus`" in txt and "still answers" in txt
    from v2.contracts import drift_i18n as di
    ar = di.impact("GET", "Helper list sessions", True, "ar", names)
    assert "يفشل" not in ar and "`draftStatus`" in ar


def test_route_or_request_problems_keep_the_failure_wording():
    iss = [{"fields": {"response_missing": ["a"]}}, {"fields": {}}]    # + an address / route issue
    assert dx.field_only_names({"response_missing": ["a"]}, iss) == []
    assert dx.field_only_names({"request_missing": ["a"]}, [{"fields": {"request_missing": ["a"]}}]) == []
    assert "fail to load" in dx._impact("GET", "X", True, [])


def test_field_only_item_renders_without_a_failure_claim():
    it = _item(1)
    it["issues"][0]["fields"] = {"response_extra": ["edited"]}
    it["fields"] = {"response_extra": ["edited"]}
    it["field_only"] = dx.field_only_names(it["fields"], it["issues"])
    it["impact"] = dx._impact("GET", it["label"], True, it["field_only"])
    from v2.contracts import drift_i18n as di
    txt = "\n".join(di.render_item(1, it, level="technical", pr_by_project={}, lang="ar"))
    assert "يفشل تحميل" not in txt and "`edited`" in txt
